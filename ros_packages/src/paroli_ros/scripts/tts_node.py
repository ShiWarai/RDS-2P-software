#!/usr/bin/env python3
"""TTS через paroli-cli (WAV stdout) → AudioStamped для audio_player.

Чанки идут потоком: дедлайн-пейсинг после publish, чтобы не опережать «часы» микшера.
"""

from __future__ import annotations

import array
import io
import json
import os
import re
import select
import shutil
import struct
import subprocess
import threading
import time
import wave
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np
import rclpy
from ament_index_python.packages import get_package_prefix, get_package_share_directory
from audio_common_msgs.msg import AudioStamped
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
from rds_2p_audio.msg import Stop
from rds_2p_audio.srv import Speak
from scipy import signal
from std_srvs.srv import Trigger

PA_INT16 = 8

_DEFAULT_VOICE_DIR = "ruslan"
_DEFAULT_CONFIG_FILE = "ru_RU-ruslan-medium.onnx.json"
_DEFAULT_MODEL_ROOT = os.environ.get("ROS_PAROLI_MODEL_PATH", "")


def _np_int16_to_ros_sequence(samples: np.ndarray) -> array.array:
    """Быстрее .tolist(): без списка Python на каждый сэмпл (меньше джиттера для audio_player)."""
    flat = np.asarray(samples, dtype=np.int16).reshape(-1)
    out = array.array("h")
    out.frombytes(flat.tobytes())
    return out


@dataclass(frozen=True)
class ModelPaths:
    encoder: str
    decoder: str
    config: str
    espeak_data: str


def default_model_paths(
        pkg_share: str, voice_dir: str = _DEFAULT_VOICE_DIR,
        model_root: str = _DEFAULT_MODEL_ROOT) -> ModelPaths:
    """model_root/<voice_dir>/…; путь задаётся ROS_PAROLI_MODEL_PATH (см. .env)."""
    root = (model_root or os.environ.get("ROS_PAROLI_MODEL_PATH", "")).strip()
    if not root:
        raise RuntimeError(
            "ROS_PAROLI_MODEL_PATH не задан — заполните .env или задайте model_root")
    voice = os.path.join(root, voice_dir)
    if not os.path.isfile(os.path.join(voice, _DEFAULT_CONFIG_FILE)):
        raise RuntimeError(
            f"нет конфига модели: {voice}/{_DEFAULT_CONFIG_FILE} "
            "(проверьте ROS_PAROLI_MODEL_PATH)")
    espeak = os.path.join(root, "espeak-ng-data")
    if not os.path.isdir(espeak):
        espeak = os.path.join(pkg_share, "models", "espeak-ng-data")
    return ModelPaths(
        encoder=os.path.join(voice, "encoder.onnx"),
        decoder=os.path.join(voice, "decoder.rknn"),
        config=os.path.join(voice, _DEFAULT_CONFIG_FILE),
        espeak_data=espeak,
    )


def _read_exact(stream, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            raise RuntimeError(f"неожиданный EOF при чтении WAV (нужно ещё {n - len(buf)} байт)")
        buf += chunk
    return buf


def _read_all_wav_segments_from_stream(stdout, extra_wait_after_wav_sec: float) -> List[bytes]:
    """Один или несколько RIFF/WAV подряд (paroli может выдавать отдельный WAV на каждое предложение).

    Сначала сливаем всё уже лежащее в буфере (select(..., 0)); при необходимости один раз подождать
    extra_wait_after_wav_sec — если второй WAV приходит чуть позже вторым write().
    """
    segments: List[bytes] = []
    while True:
        hdr8 = _read_exact(stdout, 8)
        if hdr8[:4] != b"RIFF":
            raise RuntimeError(f"ожидался RIFF, получено: {hdr8[:16]!r}")
        rest_size = struct.unpack("<I", hdr8[4:8])[0]
        tail = _read_exact(stdout, rest_size)
        segments.append(hdr8 + tail)

        r0, _, _ = select.select([stdout], [], [], 0)
        if not r0 and extra_wait_after_wav_sec > 0:
            r0, _, _ = select.select([stdout], [], [], float(extra_wait_after_wav_sec))
        if not r0:
            return segments


def _merge_wav_segments_to_mono(wavs: List[bytes]) -> Tuple[np.ndarray, int]:
    """Склеить несколько WAV (PCM16) в один моно int16 массив; разные Fs → ресемплим к первому."""
    if not wavs:
        raise ValueError("пустой список WAV")
    pcm0, sr0 = _wav_bytes_to_mono_int16(wavs[0])
    if len(wavs) == 1:
        return pcm0, sr0
    parts: List[np.ndarray] = [pcm0]
    for blob in wavs[1:]:
        pcm, sr = _wav_bytes_to_mono_int16(blob)
        if sr != sr0:
            pcm = _resample_mono_int16(pcm, sr, sr0)
        parts.append(pcm)
    merged = np.concatenate(parts)
    return merged, sr0


def _split_for_sentence_synthesis(text: str) -> List[str]:
    """Грубое разбиение по концу предложения (. ! ? … + пробел). Обход бага paroli/piper с перезаписью буфера."""
    t = text.strip()
    if not t:
        return []
    parts = re.split(r"(?<=[.!?…])\s+", t)
    return [p.strip() for p in parts if p.strip()]


def _wav_bytes_to_mono_int16(data: bytes) -> Tuple[np.ndarray, int]:
    with wave.open(io.BytesIO(data), "rb") as w:
        ch = w.getnchannels()
        sw = w.getsampwidth()
        sr = w.getframerate()
        nframes = w.getnframes()
        raw = w.readframes(nframes)
    if sw != 2:
        raise ValueError(f"ожидается PCM16 WAV, samplewidth={sw}")
    pcm = np.frombuffer(raw, dtype=np.int16)
    if ch > 1:
        pcm = pcm.reshape(-1, ch)[:, 0].copy()
    return pcm, int(sr)


def _resample_mono_int16(pcm: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    if sr_in == sr_out:
        return pcm
    g = np.gcd(sr_in, sr_out)
    up = sr_out // g
    down = sr_in // g
    xf = pcm.astype(np.float64) / 32768.0
    y = signal.resample_poly(xf, up, down)
    return (np.clip(y, -1.0, 1.0) * 32767.0).astype(np.int16)


def _apply_tts_volume_gain(mono_i16: np.ndarray, gain: float) -> np.ndarray:
    """Умножение амплитуды PCM16; gain 0…1 — тише, >1 — громче (с клипом)."""
    g = float(gain)
    if g == 1.0:
        return mono_i16
    if g <= 0.0:
        return np.zeros_like(mono_i16)
    y = mono_i16.astype(np.float64) * g
    return np.clip(y, -32768.0, 32767.0).astype(np.int16)


# --- Войсморфинг (пост-обработка синтеза, duration-preserving) ---------------
# Фазовый вокодер: тайм-стретч без изменения высоты, затем pitch/formant/tempo.
# Все параметры нейтральны по умолчанию → нулевой оверхед на обычном TTS.


def _pv_time_stretch(x: np.ndarray, stretch: float, n_fft: int = 2048, hop: int = 512) -> np.ndarray:
    """Тайм-стретч фазовым вокодером: длина ≈ len(x)*stretch, высота не меняется.

    stretch>1 → длиннее/медленнее, stretch<1 → короче/быстрее.
    """
    if x.size < n_fft:
        return signal.resample(x, max(1, int(round(x.size * stretch))))
    if abs(stretch - 1.0) < 1e-6:
        return x
    win = np.hanning(n_fft)
    pad = n_fft
    xp = np.pad(x, (pad, pad + hop), mode="reflect")
    n_frames = 1 + (xp.size - n_fft) // hop
    starts = np.arange(n_frames) * hop
    frames = np.stack([xp[s : s + n_fft] for s in starts]) * win
    spec = np.fft.rfft(frames, axis=1)
    mag = np.abs(spec)
    phase = np.angle(spec)
    k = np.arange(n_fft // 2 + 1)
    omega = 2.0 * np.pi * hop * k / n_fft
    hs = max(1, int(round(hop * stretch)))
    out_len = n_fft + (n_frames - 1) * hs
    y = np.zeros(out_len)
    wsum = np.zeros(out_len)
    acc = phase[0].copy()
    for i in range(n_frames):
        if i > 0:
            dphi = phase[i] - phase[i - 1] - omega
            dphi = (dphi + np.pi) % (2.0 * np.pi) - np.pi
            acc = acc + (omega + dphi) * (hs / hop)
        frame = np.fft.irfft(mag[i] * np.exp(1j * acc), n=n_fft)
        p = i * hs
        y[p : p + n_fft] += frame * win
        wsum[p : p + n_fft] += win * win
    y /= np.maximum(wsum, 1e-8)
    target = max(1, int(round(x.size * stretch)))
    y = y[pad : pad + target]
    if y.size < target:
        y = np.pad(y, (0, target - y.size))
    return y[:target]


def _pitch_shift(x: np.ndarray, sr: int, semitones: float) -> np.ndarray:
    """Сдвиг высоты в полутонах с сохранением длительности (растянуть → ресемпл обратно)."""
    if abs(semitones) < 1e-6:
        return x
    factor = 2.0 ** (semitones / 12.0)
    stretched = _pv_time_stretch(x, factor)
    return signal.resample(stretched, x.size)


def _time_stretch(x: np.ndarray, sr: int, factor: float) -> np.ndarray:
    """Темп: factor>1 быстрее/короче, factor<1 медленнее; высота не меняется."""
    if abs(factor - 1.0) < 1e-6:
        return x
    return _pv_time_stretch(x, 1.0 / factor)


def _formant_shift(x: np.ndarray, sr: int, semitones: float) -> np.ndarray:
    """Сдвиг формант (тембр/«размер голоса») без смены высоты и длительности.

    Ресемпл (двигает форманты+высоту) → обратный pitch-сдвиг (возвращает высоту)
    → темп-коррекция (возвращает длительность).
    """
    if abs(semitones) < 1e-6:
        return x
    f = 2.0 ** (semitones / 12.0)
    y = signal.resample(x, max(1, int(round(x.size / f))))
    y = _pitch_shift(y, sr, -semitones)
    y = _time_stretch(y, sr, 1.0 / f)
    return y


def _apply_voice_morph(
    mono_i16: np.ndarray, sr: int, pitch_st: float, formant_st: float, tempo: float
) -> np.ndarray:
    """Применить морфинг к PCM16; нейтральные параметры → без изменений."""
    pitch_st = float(np.clip(pitch_st, -12.0, 12.0))
    formant_st = float(np.clip(formant_st, -12.0, 12.0))
    tempo = float(np.clip(tempo, 0.5, 2.0))
    if abs(pitch_st) < 1e-6 and abs(formant_st) < 1e-6 and abs(tempo - 1.0) < 1e-6:
        return mono_i16
    x = mono_i16.astype(np.float64) / 32768.0
    if abs(formant_st) >= 1e-6:
        x = _formant_shift(x, sr, formant_st)
    if abs(pitch_st) >= 1e-6:
        x = _pitch_shift(x, sr, pitch_st)
    if abs(tempo - 1.0) >= 1e-6:
        x = _time_stretch(x, sr, tempo)
    return (np.clip(x, -1.0, 1.0) * 32767.0).astype(np.int16)


class TtsNode(Node):
    def __init__(self) -> None:
        super().__init__("paroli_ros")

        pkg = "paroli_ros"
        prefix = get_package_prefix(pkg)
        share = get_package_share_directory(pkg)
        self.declare_parameter("model_root", _DEFAULT_MODEL_ROOT)
        paths = default_model_paths(
            share, model_root=str(self.get_parameter("model_root").value))
        default_cli = os.path.join(prefix, "lib", pkg, "paroli-cli")
        default_vendor_lib = os.path.join(prefix, "lib", pkg, "vendor", "lib")

        self.declare_parameter("paroli_cli_path", default_cli)
        self.declare_parameter("paroli_ld_library_path", default_vendor_lib)
        self.declare_parameter("use_stdbuf", True)
        self.declare_parameter("encoder_path", paths.encoder)
        self.declare_parameter("decoder_path", paths.decoder)
        self.declare_parameter("model_config_path", paths.config)
        self.declare_parameter("espeak_data_path", paths.espeak_data)
        self.declare_parameter("accelerator", "")
        # Скорость/тембр Piper как у paroli-cli (<0 = не передавать флаг, взять из модели):
        # length_scale: <1 быстрее, >1 медленнее (умолч. в Piper обычно 1).
        self.declare_parameter("length_scale", -1.0)
        self.declare_parameter("noise_scale", -1.0)
        self.declare_parameter("noise_w", -1.0)
        # Пауза после каждого предложения (paroli-cli --sentence-silence,
        # дефолт Piper 0.2 с — не слышна). <0 — не передавать флаг.
        self.declare_parameter("sentence_silence_sec", 0.45)
        self.declare_parameter("output_topic", "/audio/output")
        self.declare_parameter("frame_id", "tts.paroli")
        self.declare_parameter("output_sample_rate", 44100)
        self.declare_parameter("chunk_frames", 4096)
        # Преролл: первые N секунд уходят burst'ом впереди realtime, дальше темп 1x.
        # Preread для DDS/audio_player: 0.2с давал partial-подрывы буфера,
        # 2.5с уводил липсинк вперёд. 0.5 — компромисс.
        self.declare_parameter("publish_lead_sec", 0.5)
        self.declare_parameter("force_stereo", False)
        self.declare_parameter("qos_depth", 50)
        self.declare_parameter("speaker_id", -1)
        # Если second (и следующие) WAV от paroli-cli приходят вторым syscall чуть позже — подождать до N с.
        # 0: только уже буферизованные байты (select 0).
        self.declare_parameter("wav_extra_wait_after_segment_sec", 0.0)
        # Обход бага piper (присваивание audioBuffer вместо insert): несколько JSON-строк по предложениям.
        # Собранный paroli-cli с патчем в piper.cpp — оставь false (одна строка на весь текст).
        self.declare_parameter("split_sentences_for_synthesis", False)
        self.declare_parameter("between_sentence_silence_sec", 0.12)
        # 1.0 = без изменений; 0…1 — ослабление; >1 — усиление (например 1.5), с клипом int16.
        self.declare_parameter("tts_volume", 1.0)
        self.declare_parameter("speak_service", "/audio/output/speak")
        self.declare_parameter("stop_speech_service", "/audio/output/stop_speech")
        # Прогрев paroli-cli/модели при старте, чтобы первый Speak не был холодным.
        self.declare_parameter("warmup_on_start", True)
        # Войсморфинг (пост-обработка синтеза, длительность сохраняется):
        # voice_pitch — высота в полутонах (−12…12): >0 выше/«детский», <0 ниже/«бас».
        # voice_formant — форманты в полутонах (−12…12): меняет тембр/«размер голоса»,
        #                 не трогая высоту (эффект «другой человек», а не просто питч).
        # voice_tempo — темп (0.5…2.0): >1 быстрее, <1 медленнее, высота не меняется.
        self.declare_parameter("voice_pitch", 0.0)
        self.declare_parameter("voice_formant", 0.0)
        self.declare_parameter("voice_tempo", 1.0)

        qos_depth = max(10, int(self.get_parameter("qos_depth").value))
        qos = QoSProfile(
            reliability=ReliabilityPolicy.BEST_EFFORT,
            durability=DurabilityPolicy.VOLATILE,
            history=HistoryPolicy.KEEP_LAST,
            depth=qos_depth,
        )
        self._pub = self.create_publisher(AudioStamped, self.get_parameter("output_topic").value, qos)

        self._srv = self.create_service(
            Speak,
            self.get_parameter("speak_service").value,
            self._on_speak)
        # Stop-механизмы в Reentrant-группе: глушить текущий Speak нужно WHILE
        # он держит исполнительный поток (иначе /stop стоит в очереди за
        # озвучкой, которую должен убить).
        self._reentrant = ReentrantCallbackGroup()
        self._srv_stop = self.create_service(
            Trigger,
            self.get_parameter("stop_speech_service").value,
            self._on_stop_speech,
            callback_group=self._reentrant)
        self.create_subscription(
            Stop, "/stop", self._on_bus_stop, 5,
            callback_group=self._reentrant)

        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._paroli_key: Optional[tuple] = None
        self._stop_seq = 0

        self.get_logger().info(
            f"paroli_ros: paroli-cli; конфиг: {self.get_parameter('model_config_path').value}"
        )
        if self.get_parameter("warmup_on_start").value:
            threading.Thread(
                target=self._warmup, daemon=True, name="paroli_warmup").start()

    def _warmup(self) -> None:
        """Запустить paroli-cli и синтезировать точку вхолостую (без публикации)."""
        try:
            self.get_logger().info("прогрев TTS...")
            with self._lock:
                self._synth_pcm_mono("да")
            self.get_logger().info("прогрев TTS готов")
        except Exception as e:  # noqa: BLE001
            self.get_logger().warn(f"прогрев TTS не удался: {e}")

    def destroy_node(self) -> bool:
        self._stop_paroli()
        return super().destroy_node()

    def _env(self) -> dict:
        env = os.environ.copy()
        extra = (
            self.get_parameter("paroli_ld_library_path").get_parameter_value().string_value or ""
        ).strip()
        if extra:
            old = env.get("LD_LIBRARY_PATH", "")
            env["LD_LIBRARY_PATH"] = f"{extra}:{old}" if old else extra
        return env

    def _paroli_restart_key(self) -> tuple:
        """Смена ключа → перезапуск paroli-cli (argv фиксируются при старте процесса)."""
        return (
            str(self.get_parameter("paroli_cli_path").value),
            str(self.get_parameter("encoder_path").value),
            str(self.get_parameter("decoder_path").value),
            str(self.get_parameter("model_config_path").value),
            str(self.get_parameter("espeak_data_path").value),
            (self.get_parameter("accelerator").get_parameter_value().string_value or "").strip(),
            float(self.get_parameter("length_scale").get_parameter_value().double_value),
            float(self.get_parameter("noise_scale").get_parameter_value().double_value),
            float(self.get_parameter("noise_w").get_parameter_value().double_value),
            float(self.get_parameter("sentence_silence_sec").get_parameter_value().double_value),
            bool(self.get_parameter("use_stdbuf").value),
        )

    def _paroli_argv(self) -> List[str]:
        cli = self.get_parameter("paroli_cli_path").value
        if not cli or not os.path.isfile(cli):
            raise FileNotFoundError(f"paroli-cli не найден: {cli!r}")
        enc = self.get_parameter("encoder_path").value
        dec = self.get_parameter("decoder_path").value
        cfg = self.get_parameter("model_config_path").value
        espeak = self.get_parameter("espeak_data_path").value
        if not enc or not dec or not cfg or not espeak:
            raise ValueError("encoder_path, decoder_path, model_config_path, espeak_data_path обязательны")
        argv = [
            cli,
            "--encoder",
            enc,
            "--decoder",
            dec,
            "-c",
            cfg,
            "--espeak-data",
            espeak,
            "--json-input",
            "-f",
            "-",
            "-q",
        ]
        acc = (self.get_parameter("accelerator").get_parameter_value().string_value or "").strip()
        if acc:
            argv.extend(["--accelerator", acc])

        ls = float(self.get_parameter("length_scale").get_parameter_value().double_value)
        if ls >= 0.0:
            argv.extend(["--length-scale", f"{ls:.6g}"])
        ns = float(self.get_parameter("noise_scale").get_parameter_value().double_value)
        if ns >= 0.0:
            argv.extend(["--noise-scale", f"{ns:.6g}"])
        nw = float(self.get_parameter("noise_w").get_parameter_value().double_value)
        if nw >= 0.0:
            argv.extend(["--noise-w", f"{nw:.6g}"])
        ss = float(self.get_parameter("sentence_silence_sec").get_parameter_value().double_value)
        if ss >= 0.0:
            argv.extend(["--sentence-silence", f"{ss:.6g}"])

        use_stdbuf = self.get_parameter("use_stdbuf").value
        if use_stdbuf and shutil.which("stdbuf"):
            argv = ["stdbuf", "-o0", "-i0"] + argv
        elif use_stdbuf:
            self.get_logger().warn("stdbuf не найден — возможны зависания буфера stdout paroli-cli")
        return argv

    def _ensure_paroli(self) -> None:
        key = self._paroli_restart_key()
        proc_ok = self._proc is not None and self._proc.poll() is None
        if proc_ok and self._paroli_key == key:
            return
        if proc_ok and self._paroli_key != key:
            self.get_logger().info(
                "paroli-cli: перезапуск (length_scale / noise_* / модель / accelerator / stdbuf)"
            )
        self._stop_paroli()
        self._paroli_key = key
        argv = self._paroli_argv()
        self._proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self._env(),
            bufsize=0,
        )
        self.get_logger().info(f"paroli-cli запущен: {' '.join(argv[:5])} …")

    def _stop_paroli(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
        except Exception:  # noqa: BLE001
            pass
        self._proc = None

    def _synth_pcm_mono_one_line(self, text: str) -> Tuple[np.ndarray, int]:
        """Одна строка JSON в stdin paroli → WAV(ы) в stdout → моно PCM."""
        if not (text and text.strip()):
            raise ValueError("пустой text")
        self._ensure_paroli()
        assert self._proc and self._proc.stdin and self._proc.stdout

        sid = int(self.get_parameter("speaker_id").value)
        payload: dict = {"text": text.strip()}
        if sid >= 0:
            payload["speaker_id"] = sid
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        extra_wait = float(
            self.get_parameter("wav_extra_wait_after_segment_sec")
            .get_parameter_value()
            .double_value
        )
        try:
            self._proc.stdin.write(line.encode("utf-8"))
            self._proc.stdin.flush()
            wavs = _read_all_wav_segments_from_stream(
                self._proc.stdout, extra_wait_after_wav_sec=extra_wait
            )
            if len(wavs) > 1:
                self.get_logger().info(
                    f"paroli: ответ из {len(wavs)} WAV сегментов (склеиваем в один поток)"
                )
            return _merge_wav_segments_to_mono(wavs)
        except Exception as exc:  # noqa: BLE001
            err = b""
            if self._proc.stderr:
                try:
                    err = self._proc.stderr.read(4096)
                except Exception:  # noqa: BLE001
                    pass
            self._stop_paroli()
            raise RuntimeError(f"paroli-cli: {exc}; stderr: {err[:500]!r}") from exc

    def _stopped(self, seq: Optional[int]) -> bool:
        return seq is not None and self._stop_seq != seq

    def _synth_pcm_mono(self, text: str, seq: Optional[int] = None) -> Tuple[np.ndarray, int]:
        """Синтез: при split — отдельная JSON-строка на предложение (тот же paroli-процесс)."""
        if not (text and text.strip()):
            raise ValueError("пустой text")
        split = bool(
            self.get_parameter("split_sentences_for_synthesis")
            .get_parameter_value()
            .bool_value
        )
        chunks = _split_for_sentence_synthesis(text) if split else [text.strip()]
        if not chunks:
            raise ValueError("пустой text")
        if len(chunks) == 1:
            return self._synth_pcm_mono_one_line(chunks[0])

        silence_sec = float(
            self.get_parameter("between_sentence_silence_sec")
            .get_parameter_value()
            .double_value
        )
        parts: List[np.ndarray] = []
        sr0: Optional[int] = None
        for i, ch in enumerate(chunks):
            if self._stopped(seq):
                raise RuntimeError("stopped")
            pcm, sr = self._synth_pcm_mono_one_line(ch)
            if sr0 is None:
                sr0 = sr
            elif sr != sr0:
                pcm = _resample_mono_int16(pcm, sr, sr0)
            parts.append(pcm)
            if i + 1 < len(chunks) and silence_sec > 0.0 and sr0 is not None:
                n_pad = int(round(silence_sec * sr0))
                if n_pad > 0:
                    parts.append(np.zeros(n_pad, dtype=np.int16))

        if sr0 is None:
            raise RuntimeError("синтез не дал сигнал")
        merged = np.concatenate(parts)
        self.get_logger().info(
            f"paroli: split_sentences — {len(chunks)} предложений → один поток"
        )
        return merged, sr0

    def _publish_segments(self, mono_i16: np.ndarray, sr_out: int,
                          seq: Optional[int] = None) -> None:
        chunk = max(64, int(self.get_parameter("chunk_frames").value))
        force_stereo = bool(self.get_parameter("force_stereo").value)
        frame_id = (self.get_parameter("frame_id").value or "tts.paroli").strip()
        ch_out = 2 if force_stereo else 1

        n = mono_i16.size
        i = 0
        lead = max(0.0, float(self.get_parameter("publish_lead_sec").value))
        t_next = time.monotonic() - lead  # первые `lead` секунд уходят сразу (preread)
        while i < n:
            if self._stopped(seq):
                return
            piece = mono_i16[i : i + chunk]
            if piece.size == 0:
                break
            n_frm = int(piece.size)
            if force_stereo:
                inter = np.empty(piece.size * 2, dtype=np.int16)
                inter[0::2] = piece
                inter[1::2] = piece
                payload = inter
            else:
                payload = piece
            msg = AudioStamped()
            msg.header.stamp = self.get_clock().now().to_msg()
            msg.header.frame_id = frame_id
            msg.audio.info.format = PA_INT16
            msg.audio.info.channels = ch_out
            msg.audio.info.rate = sr_out
            msg.audio.info.chunk = n_frm
            msg.audio.audio_data.int16_data = _np_int16_to_ros_sequence(payload)
            self._pub.publish(msg)
            i += chunk
            t_next += n_frm / float(sr_out)
            delay = t_next - time.monotonic()
            if delay > 0:
                time.sleep(delay)

    def _effective_tts_gain(self, service_volume: Optional[float]) -> float:
        """Поле volume запроса; volume<=0 — взять tts_volume ноды."""
        if service_volume is None or service_volume <= 0.0:
            return float(self.get_parameter("tts_volume").get_parameter_value().double_value)
        return float(service_volume)

    def _speak(self, text: str, service_volume: Optional[float] = None,
               seq: Optional[int] = None) -> Tuple[bool, str]:
        sr_target = int(self.get_parameter("output_sample_rate").value)
        try:
            pcm, sr_nat = self._synth_pcm_mono(text, seq)
            if self._stopped(seq):
                return False, "stopped"
            pcm_out = _resample_mono_int16(pcm, sr_nat, sr_target)
            pcm_out = _apply_voice_morph(
                pcm_out,
                sr_target,
                float(self.get_parameter("voice_pitch").get_parameter_value().double_value),
                float(self.get_parameter("voice_formant").get_parameter_value().double_value),
                float(self.get_parameter("voice_tempo").get_parameter_value().double_value),
            )
            vol = self._effective_tts_gain(service_volume)
            pcm_out = _apply_tts_volume_gain(pcm_out, vol)
            self._publish_segments(pcm_out, sr_target, seq)
            if self._stopped(seq):
                return False, "stopped"
            return True, "ok"
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    def _on_bus_stop(self, msg: Stop) -> None:
        # Единая шина: /stop с level >= SPEECH глушит синтез без клиента-инициатора.
        if msg.level >= Stop.LEVEL_SPEECH:
            self._on_stop_speech(Trigger.Request(), Trigger.Response())

    def _on_stop_speech(self, _request: Trigger.Request, response: Trigger.Response) -> Trigger.Response:
        """Прервать paroli-cli (и тем самым оборвать текущий синтез/выдачу в audio_player)."""
        self.get_logger().info("stop_speech: прерывание")
        # Счётчик: активный _speak бросает выдачу остатка (kill процесса его не
        # останавливает — PCM уже в памяти и льётся в плеер в реальном времени).
        self._stop_seq += 1
        acquired = self._lock.acquire(blocking=False)
        try:
            self._stop_paroli()
        finally:
            if acquired:
                self._lock.release()
        response.success = True
        response.message = "stopped"
        return response

    def _on_speak(self, request: Speak.Request, response: Speak.Response) -> Speak.Response:
        # Счётчик стопа захватывается ДО блокировки. Если пока запрос ждал лок
        # прилетел /stop (stop_seq вырос), запрос устарел и отвергается — это
        # causal-отсечение гонки инициатора (chunk, отправленный за мс до того,
        # как /stop дошёл до него). Без временного окна: любой запрос, пришедший
        # ПОСЛЕ обработки /stop, захватит актуальный seq и пройдёт сразу.
        seq = self._stop_seq
        with self._lock:
            if self._stopped(seq):
                response.success = False
                response.message = "stopped"
                return response
            ok, msg = self._speak(request.text, request.volume, seq)
        response.success = ok
        response.message = msg
        return response


def main(args: Optional[list[str]] = None) -> None:
    rclpy.init(args=args)
    node: Optional[TtsNode] = None
    try:
        node = TtsNode()
        # MultiThreaded: блокирующий _on_speak (синтез до конца фразы) не должен
        # занимать исполнительный поток — иначе /stop/stop_speech встают в
        # очередь ЗА озвучку, которую обязаны убить.
        executor = MultiThreadedExecutor()
        executor.add_node(node)
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        if node is not None:
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
