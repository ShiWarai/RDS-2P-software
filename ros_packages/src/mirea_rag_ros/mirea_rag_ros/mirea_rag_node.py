#!/usr/bin/env python3
"""ROS2-нода-мост: микрофонная транскрипция → RAG-ответ робота → TTS.

Цепочка (конвенции взяты из rds_2p_commands/llm_layer_node.py):
    /audio/input/transcription (rds_2p_audio/Transcription, поле .text)  — текст с микрофона
                     │  (наш узел)
                     ▼
    mirea_rag_ros.rag_client.ask_gated(..., on_token=…)  — та же ветка RAG + OSM-гат
                     │  (сырые токены по мере генерации)
                     ▼
    /audio/output/speak (rds_2p_audio/srv/Speak)  — request.text = «кусок», request.volume

Ответ произносится ПОТОКОВО: TtsChunker режет сырой текст на куски по знакам
препинания (первый кусок — первое предложение/запятая, не дожидаясь конца
генерации) и шлёт их в Speak последовательно. Сервис TTS блокирует вызов
до конца озвучки куска, поэтому куски звучат по порядку без наложений.
stream_tts:=false возвращает прежний режим «весь ответ одним вызовом».

Глушение собственного эха: эхо робота вычитается по источнику (audio_aec по
эталону /audio/played), поэтому микрофон остаётся живым. Здесь ``_busy``
держит лишь «думает/говорит» и отбрасывает транскрипции, пришедшие до конца
ответа. Прерывание единое: /stop (rds_2p_audio/Stop) с level >= SPEECH —
останавливает генерацию (cancel goal RKLLM); озвучку и хвост в плеере глушат
сами paroli_ros и audio_player (они тоже слушают /stop).
"""
import array
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np
import yaml

from .env import load_env

import rclpy
from audio_common_msgs.msg import AudioStamped
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
from rds_2p_audio.msg import Stop, Transcription
from rds_2p_audio.srv import Speak

PA_INT16 = 8


class _Interrupted(Exception):
    """Ответ/озвучка прерваны через /stop."""


def _package_dir() -> Path:
    try:
        from ament_index_python.packages import get_package_share_directory
        return Path(get_package_share_directory("mirea_rag_ros"))
    except Exception:
        return Path(__file__).resolve().parent.parent


_PACKAGE_DIR = _package_dir()


def _np_int16_to_ros_sequence(samples: np.ndarray) -> array.array:
    """Быстрее .tolist(): без списка Python на каждый сэмпл (меньше джиттера)."""
    flat = np.asarray(samples, dtype=np.int16).reshape(-1)
    out = array.array("h")
    out.frombytes(flat.tobytes())
    return out


def _load_wav_mono_i16(path: str) -> tuple[np.ndarray, int] | None:
    """WAV (PCM16, моно) → (samples, rate); None при любой ошибке/формате."""
    try:
        with wave.open(path, "rb") as w:
            if w.getnchannels() != 1 or w.getsampwidth() != 2:
                return None
            rate = int(w.getframerate())
            frames = w.readframes(w.getnframes())
    except (OSError, wave.Error):
        return None
    if rate <= 0 or not frames:
        return None
    return np.frombuffer(frames, dtype=np.int16).copy(), rate


def _find_env_file() -> Path | None:
    explicit = os.environ.get("MIREA_RAG_ENV", "").strip()
    candidates = [
        Path(explicit).expanduser() if explicit else None,
        Path.home() / ".config" / "mirea_rag" / "mirea_rag.env",
        _PACKAGE_DIR / "config" / "mirea_rag.env",
        _PACKAGE_DIR / "mirea_rag.env",
    ]
    for path in candidates:
        if not path:
            continue
        try:
            if path.is_file():
                return path
        except OSError:
            # Каталог без прав на обход (например, чужой ~/.config) — не повод
            # падать на старте: пробуем следующий кандидат.
            continue
    return None


_ENV_FILE = _find_env_file()
if _ENV_FILE is not None:
    load_env(_ENV_FILE)

from .rag_client import ask_gated, speakable  # noqa: E402
from . import rag_client as _rc  # noqa: E402  # диагностика конфигурации
from .backends import DEFAULT_LOCAL_SYSTEM_PROMPT, create_backend  # noqa: E402
from .nospeak import ANY_GROUP_RE, GROUPS  # noqa: E402

# Артефакт транскрипции: gigaam слышит «МИРЭА» как «МИРА». В нашем пакете
# нормализуем до канонического написания перед отправкой в RAG.
_MIREA_ARTIFACT = re.compile(r"рту\s+мира", re.IGNORECASE)
_MIREA_CANON = "РТУ МИРЭА"

# Локальные модели иногда отвечают Markdown-разметкой; вслух её читать нельзя.
_TTS_MARKDOWN_RE = re.compile(r"[*_`#>|]+")
# RKLLM отдаёт переносы строк экранированными (\ + n literals) — вслух
# озвучиваются как «бэкслэш-эн»; кавычки модели тоже не читаем.
_TTS_ESCAPES_RE = re.compile(r"\\[nrt]")
_TTS_QUOTES_RE = re.compile(r"[\"'«»„“”]")
# Всё, что robot не озвучит осмысленно (эмоджи, стрелки, рамки, псевдографика),
# вырезается: в белом списке только буквы (рус/англ), цифры, пробелы и знаки
# препинания. Остальное -> пробел.
_TTS_KEEP_RE = re.compile(
    r"[^A-Za-zА-Яа-яЁё0-9\s.,;:!?…\-—–()\[\]%№]+"
)


def _tts_clean(text: str) -> str:
    text = _TTS_ESCAPES_RE.sub(" ", text or "")
    text = _TTS_MARKDOWN_RE.sub(" ", text)
    text = _TTS_QUOTES_RE.sub(" ", text)
    text = _TTS_KEEP_RE.sub(" ", text)
    text = re.sub(r"[ \t]+([.,;:!?)\]])", r"\1", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


class TtsChunker:
    """Сырые токены ответа → куски для TTS по знакам препинания.

    Кусок = целое предложение: жёсткая пунктуация (точка, !, ?, …) режет при
    min_sentence_chars (20), чтобы не рвать сокращения типа «к.т.н.», «им.».
    Мягкая (запятая, точка с запятой, двоеточие, перенос) — только для
    длинных предложений без конца: не раньше min_chars (60), иначе речь
    дробится на осколки «Да,» / «я Панда,» и Paroli не соблюдает паузы.
    Из подходящих кандидатов берётся самый ранний.
    nospeak-теги не рвутся: резать можно только там, где все теги закрыты;
    сам тег фильтруется speakable() уже на куске. flush() отдаёт остаток.
    """

    _TAG_RE = re.compile(r"</?(?:" + "|".join(GROUPS) + r")>")
    _SOFT_PUNCT_RE = re.compile(r"[;:,\n]")
    _HARD_PUNCT_RE = re.compile(r"[.!?…]")

    def __init__(self, min_chars: int = 60,
                 min_sentence_chars: int = 20) -> None:
        self.min_chars = max(1, int(min_chars))
        self.min_sentence_chars = max(1, int(min_sentence_chars))
        self.buf = ""

    def feed(self, piece: str) -> list[str]:
        self.buf += piece
        return self._drain(final=False)

    def flush(self) -> list[str]:
        return self._drain(final=True)

    def _safe_end(self) -> int:
        """Конец префикса, в котором все nospeak-теги закрыты."""
        depth = 0
        open_at = 0
        for m in self._TAG_RE.finditer(self.buf):
            if m.group(0).startswith("</"):
                depth = max(0, depth - 1)
            else:
                if depth == 0:
                    open_at = m.start()
                depth += 1
        return open_at if depth > 0 else len(self.buf)

    @staticmethod
    def _is_abbrev_dot(region: str, m) -> bool:
        """Точка-аббревиатура: «к.т.н.», «им.», «проф.», «доц.»."""
        pos = m.start()
        # Точка сразу перед строчной буквой: «к.т.»
        if pos + 1 < len(region) and region[pos + 1].islower():
            return True
        # Короткое слово (≤4 букв) перед точкой: «им.», «доц.», «проф.»
        ws = region.rfind(' ', 0, pos)
        word = region[ws + 1:pos]
        return 1 <= len(word) <= 4 and word.isalpha()

    def _drain(self, final: bool) -> list[str]:
        out: list[str] = []
        while True:
            safe = self._safe_end()
            region = self.buf[:safe]
            blocks = [(m.start(), m.end())
                      for m in ANY_GROUP_RE.finditer(region)]
            cut = -1
            if final:
                cut = safe
            else:
                # Самый ранний из подходящих кандидатов: конец предложения
                # (от min_sentence_chars) или мягкая пунктуация (от min_chars).
                best = -1
                for rx, thresh in (
                        (self._HARD_PUNCT_RE, self.min_sentence_chars),
                        (self._SOFT_PUNCT_RE, self.min_chars)):
                    for m in rx.finditer(region):
                        # Порог считаем по содержательному тексту куска,
                        # без лидирующего пробела после предыдущей резки.
                        if len(region[:m.end()].lstrip()) < thresh:
                            continue
                        if any(s < m.start() < e for s, e in blocks):
                            continue
                        if (m.group(0) == '.'
                                and self._is_abbrev_dot(region, m)):
                            continue
                        if best < 0 or m.end() < best:
                            best = m.end()
                        break
                cut = best
            if cut <= 0:
                break
            raw = self.buf[:cut]
            self.buf = self.buf[cut:]
            text = _tts_clean(speakable(raw))
            if text:
                out.append(text)
            if final:
                break
        if final:
            self.buf = ""
        return out


class MireaRagNode(Node):
    def __init__(self) -> None:
        super().__init__("mirea_rag")

        self.declare_parameter("transcription_topic", "/audio/input/transcription")
        self.declare_parameter("speak_service", "/audio/output/speak")
        self.declare_parameter("tts_volume", 3.0)
        self.declare_parameter("min_query_chars", 2)
        self.declare_parameter("service_call_timeout", 5.0)
        self.declare_parameter("stream_tts", True)
        # Мягкая пунктуация (запятые) режется только на длинных фразах (от 60
        # символов), жёсткая (.!?) — от 20 (сокращения не рвём). Кусок = целое
        # предложение: Paroli получает текст с пунктуацией и сам держит паузы.
        self.declare_parameter("tts_min_chunk_chars", 60)
        # Пауза после публикации последнего куска: столько играет хвост в
        # буфере плеера (publish_lead + latency). Держим _busy, чтобы следующий
        # вопрос не наложил «Хм...» на последние слова ответа.
        self.declare_parameter("speak_tail_guard_sec", 0.8)
        self.declare_parameter("speak_timeout", 120.0)
        # «Хм...» параллельно с расчётом LLM, чтобы не было тишины.
        self.declare_parameter("filler_enabled", True)
        self.declare_parameter("filler_text", "Хм...")
        # WAV-филлер (PCM16 mono): пусто — share/mirea_rag_ros/sounds/hm.wav.
        # Файл есть → публикуем прямо в /audio/output, без синтеза paroli.
        self.declare_parameter("filler_wav", "")
        self.declare_parameter("audio_output_topic", "/audio/output")
        # Прогрев тяжёлых моделей при старте, а не на первом вопросе.
        self.declare_parameter("warmup_on_start", True)
        self.declare_parameter("warmup_search", True)
        self.declare_parameter("warmup_llm", True)
        # Ждать ли CPU-загрузку поиска перед объявлением готовности.
        # false — команды/LLM готовы сразу, поиск догружается в фоне.
        self.declare_parameter("warmup_wait_search", False)
        # Готовность: панда-звук (или фраза), когда прогрев закончен.
        self.declare_parameter("announce_ready", True)
        self.declare_parameter(
            "ready_sound", "/home/orangepi/rtulab_feetech/sound/bleat2.wav")
        self.declare_parameter("ready_sound_gain", 0.8)
        self.declare_parameter("ready_phrase", "Я готов.")
        # Реагируем только на обращение по имени (STT путает «панда/банда»).
        self.declare_parameter("wake_word_required", True)
        # Не отвечать RAG-ом на фразы, которые являются командами Панды.
        self.declare_parameter("command_filter_enabled", True)
        self.declare_parameter("command_filter_config", "")
        self.declare_parameter("force_rag", False)
        # OSM-гат «это про МИРЭА?» стоит 1.5–2.5 с. Для wake-word фраз он не нужен:
        # роль гата играет уверенность локального поиска.
        self.declare_parameter("osm_gate_enabled", True)
        self.declare_parameter(
            "wake_word_regex",
            # STT часто искажает «панда»: бандык, пандык, анда...
            r"(?i)\b(?:пандочк\w*|бандочк\w*|пандык|бандык|панда|панды|панде|панду|пандой|пандою|андочк\w*|андык|анда|анды|анде|анду|андой|андою|банда|банды|банде|банду|бандой|бандою)")
        self.declare_parameter(
            "forget_regex",
            r"(?i)\b(?:забудь|забудьте|сбрось(?:те)? историю|"
            r"очисти(?:те)? историю|сбрось(?:те)? диалог)\b")

        # Бэкенд OSM+LLM: api — прежний HTTP RAG API; local — ROS OSM + RKLLM.
        self.declare_parameter(
            "backend", os.environ.get("MIREA_RAG_BACKEND", "api"))
        self.declare_parameter("local_osm_service", "")
        self.declare_parameter("local_osm_service_type", "auto")
        self.declare_parameter("local_osm_model", "kev-0.8b")
        self.declare_parameter("local_osm_timeout", 5.0)
        self.declare_parameter("local_osm_max_state_chars", 0)
        self.declare_parameter("local_llm_action", "/rkllm_ros/complete")
        self.declare_parameter(
            "local_llm_clear_kv_service", "/rkllm_ros/clear_kv_cache")
        self.declare_parameter("local_llm_keep_history", True)
        self.declare_parameter("local_llm_clear_kv_before_query", False)
        self.declare_parameter("local_llm_max_new_tokens", 0)
        self.declare_parameter("local_llm_system_prompt", "")
        self.declare_parameter("local_llm_wait_server_sec", 5.0)
        self.declare_parameter("local_llm_timeout", 180.0)
        self.declare_parameter(
            "local_bundle_dir",
            os.environ.get("MIREA_RAG_BUNDLE", ""))
        self.declare_parameter("local_search_backend", "bundle")

        self._topic = (self.get_parameter("transcription_topic")
                       .get_parameter_value().string_value)
        self._service = (self.get_parameter("speak_service")
                         .get_parameter_value().string_value)
        self._volume = (self.get_parameter("tts_volume")
                        .get_parameter_value().double_value)
        self._min_chars = (self.get_parameter("min_query_chars")
                           .get_parameter_value().integer_value)
        self._svc_timeout = (self.get_parameter("service_call_timeout")
                             .get_parameter_value().double_value)
        self._stream_tts = (self.get_parameter("stream_tts")
                            .get_parameter_value().bool_value)
        self._min_chunk = (self.get_parameter("tts_min_chunk_chars")
                           .get_parameter_value().integer_value)
        self._speak_tail_guard = (self.get_parameter("speak_tail_guard_sec")
                                  .get_parameter_value().double_value)
        self._speak_timeout = (self.get_parameter("speak_timeout")
                               .get_parameter_value().double_value)
        self._filler_enabled = (self.get_parameter("filler_enabled")
                                .get_parameter_value().bool_value)
        self._filler_text = (self.get_parameter("filler_text")
                             .get_parameter_value().string_value or "").strip()
        self._audio_topic = (self.get_parameter("audio_output_topic")
                             .get_parameter_value().string_value or "").strip()
        filler_wav = (self.get_parameter("filler_wav")
                      .get_parameter_value().string_value or "").strip()
        self._filler_wav = filler_wav or str(_PACKAGE_DIR / "sounds" / "hm.wav")
        self._filler_pcm = None
        self._filler_rate = 0
        if self._filler_enabled and self._audio_topic:
            loaded = _load_wav_mono_i16(self._filler_wav)
            if loaded is not None:
                self._filler_pcm, self._filler_rate = loaded
            else:
                self.get_logger().warn(
                    f"filler_wav не загружен ({self._filler_wav}) — "
                    "filler через TTS")
        self._warmup_enabled = (self.get_parameter("warmup_on_start")
                                .get_parameter_value().bool_value)
        self._warmup_search = (self.get_parameter("warmup_search")
                               .get_parameter_value().bool_value)
        self._warmup_llm = (self.get_parameter("warmup_llm")
                            .get_parameter_value().bool_value)
        self._warmup_wait_search = (self.get_parameter("warmup_wait_search")
                                    .get_parameter_value().bool_value)
        self._announce_ready = (self.get_parameter("announce_ready")
                                .get_parameter_value().bool_value)
        self._ready_sound = (self.get_parameter("ready_sound")
                             .get_parameter_value().string_value.strip())
        self._ready_sound_gain = (self.get_parameter("ready_sound_gain")
                                  .get_parameter_value().double_value)
        self._ready_phrase = (self.get_parameter("ready_phrase")
                               .get_parameter_value().string_value.strip())
        self._warming = bool(self._warmup_enabled)
        self._pending_text: str | None = None
        self._wake_required = (self.get_parameter("wake_word_required")
                               .get_parameter_value().bool_value)
        self._force_rag = (self.get_parameter("force_rag")
                           .get_parameter_value().bool_value)
        self._osm_gate_enabled = (self.get_parameter("osm_gate_enabled")
                                  .get_parameter_value().bool_value)
        wake_regex = (self.get_parameter("wake_word_regex")
                      .get_parameter_value().string_value or "")
        forget_regex = (self.get_parameter("forget_regex")
                        .get_parameter_value().string_value or "")
        try:
            self._wake_re = re.compile(wake_regex)
        except re.error:
            self._wake_re = re.compile(r"(?i)\b(?:панд|банд)\w*\b")
        try:
            self._forget_re = re.compile(forget_regex)
        except re.error:
            self._forget_re = re.compile(r"(?i)\bзабудь(?:те)?\b")

        self._command_phrases = self._load_command_phrases()
        if self._command_phrases:
            self.get_logger().info(
                f"фильтр команд RAG: {len(self._command_phrases)} фраз")

        self._backend_name = (
            self.get_parameter("backend").get_parameter_value().string_value
            or "api").strip().lower()
        requested_backend = self._backend_name
        local_prompt = (
            self.get_parameter("local_llm_system_prompt")
            .get_parameter_value().string_value or "").strip()
        bundle_dir = (
            self.get_parameter("local_bundle_dir")
            .get_parameter_value().string_value or "").strip()
        if not bundle_dir:
            bundle_dir = os.environ.get("MIREA_RAG_BUNDLE", "") or str(
                _PACKAGE_DIR / "bundle")
        self._backend = None
        try:
            self._backend = create_backend(
                self._backend_name,
                self,
                osm_service=(self.get_parameter("local_osm_service")
                             .get_parameter_value().string_value or "").strip(),
                osm_service_type=(self.get_parameter("local_osm_service_type")
                                  .get_parameter_value().string_value or "auto"),
                osm_model=(self.get_parameter("local_osm_model")
                           .get_parameter_value().string_value or "kev-0.8b"),
                osm_timeout=(self.get_parameter("local_osm_timeout")
                             .get_parameter_value().double_value),
                osm_max_state_chars=(self.get_parameter("local_osm_max_state_chars")
                                     .get_parameter_value().integer_value),
                llm_action=(self.get_parameter("local_llm_action")
                            .get_parameter_value().string_value
                            or "/rkllm_ros/complete"),
                clear_kv_service=(self.get_parameter("local_llm_clear_kv_service")
                                  .get_parameter_value().string_value or ""),
                llm_keep_history=(self.get_parameter("local_llm_keep_history")
                                  .get_parameter_value().bool_value),
                clear_kv_before_query=(
                    self.get_parameter("local_llm_clear_kv_before_query")
                    .get_parameter_value().bool_value),
                llm_max_new_tokens=(self.get_parameter("local_llm_max_new_tokens")
                                    .get_parameter_value().integer_value),
                system_prompt=local_prompt or DEFAULT_LOCAL_SYSTEM_PROMPT,
                wait_server_sec=(self.get_parameter("local_llm_wait_server_sec")
                                 .get_parameter_value().double_value),
                llm_timeout=(self.get_parameter("local_llm_timeout")
                             .get_parameter_value().double_value),
                search_backend=(self.get_parameter("local_search_backend")
                                .get_parameter_value().string_value or "bundle"),
                bundle_dir=bundle_dir,
            )
        except Exception as e:  # noqa: BLE001 — не оставляем ноду без ответов
            self._backend = create_backend("api", self)
            self._backend_name = "api"
            self.get_logger().error(
                f"backend={requested_backend!r} не создан: {e}; "
                "использую api")

        # history живёт в памяти ноды и уходит в RAG целиком (без окна по ходам).
        self.history: list[dict] = []
        self._busy = False
        self._stop_event = threading.Event()

        # Reentrant: обработка одного вопроса (сеть, десятки секунд) не блокирует
        # приём транскрипции — она просто отбрасывается флагом _busy.
        # Прерывание отвечает единый /stop (уровень >= SPEECH).
        self._group = ReentrantCallbackGroup()
        self._speak_client = self.create_client(
            Speak, self._service, callback_group=self._group)
        self._filler_pub = None
        if self._filler_pcm is not None:
            qos = QoSProfile(
                reliability=ReliabilityPolicy.BEST_EFFORT,
                durability=DurabilityPolicy.VOLATILE,
                history=HistoryPolicy.KEEP_LAST,
                depth=50,
            )
            self._filler_pub = self.create_publisher(
                AudioStamped, self._audio_topic, qos)
        self.create_subscription(
            Transcription, self._topic, self._on_transcription, 10,
            callback_group=self._group)
        self.create_subscription(
            Stop, "/stop", self._on_stop, 5, callback_group=self._group)

        self.get_logger().info(
            f"мост запущен: {self._topic} → RAG → {self._service} "
            f"(прерывание: /stop>={Stop.LEVEL_SPEECH}, "
            f"volume {self._volume}, root={_PACKAGE_DIR})")
        if self._filler_pcm is not None:
            self.get_logger().info(
                f"filler: wav {self._filler_wav} "
                f"({self._filler_pcm.size / float(self._filler_rate):.2f} с) → "
                f"{self._audio_topic} (без TTS)")
        elif self._filler_enabled and self._filler_text:
            self.get_logger().info(f"filler: TTS «{self._filler_text}»")
        self.get_logger().info(
            f"RAG_API={_rc.BASE} · OSM={_rc.OSM_MODEL} enabled={_rc.OSM_ENABLED} "
            f"· nospeak={_rc.NOSPEAK_MODE} (env: {_ENV_FILE or 'defaults'})")
        self.get_logger().info(f"бэкенд OSM/LLM: {self._backend.describe()}")
        # Стиль подачи фактов зеркалим с сервера (api-режим), иначе префикс
        # разъедется и RKLLM пересчитает весь префилл. В local-режиме /health
        # недоступен — остаётся значение из env или glue.
        if self._backend_name == "api":
            _rc.sync_context_style()
        self.get_logger().info(
            f"bundle для локального режима: {bundle_dir}")
        self.get_logger().info(
            f"wake word: {'вкл' if self._wake_required else 'выкл'} "
            f"({self._wake_re.pattern}) · force_rag={self._force_rag}")
        self.get_logger().info(
            f"поточный TTS: {'вкл' if self._stream_tts else 'выкл'} "
            f"(кусок от {self._min_chunk} симв., таймаут озвучки "
            f"{self._speak_timeout:.0f} с)")
        self._warmup_t0 = time.monotonic()
        if self._warmup_enabled:
            threading.Thread(
                target=self._warmup_models, daemon=True,
                name="mirea_rag_warmup").start()

    def _warmup_info(self, message: str) -> None:
        """Ярко-зелёный этап прогрева (в лог-файле остаётся обычный INFO)."""
        line = f"[ПРОГРЕВ] {message}"
        if sys.stdout.isatty():
            line = f"\033[1;32m{line}\033[0m"
        self.get_logger().info(line)

    def _warmup_models(self) -> None:
        """Параллельно прогреть поиск и последовательно OSM → LLM.

        Поиск (SentenceTransformer/BM25) — самый долгий CPU-этап; он стартует
        сразу и не держит OSM/LLM. Готовность объявляется после OSM и LLM;
        если поиск ещё грузится, он догружается в фоне.
        """
        old_nice = None
        try:
            # Тяжёлый CPU-прогрев эмбеддера не должен душить команды/GigaAM.
            old_nice = os.nice(10)
        except Exception:  # noqa: BLE001
            pass

        search_done = threading.Event()
        search_error: list[str] = []
        if self._warmup_search and hasattr(self._backend, "warmup_search"):
            self._warmup_info("RAG-поиск: запуск в фоне")

            def _warm_search() -> None:
                t0 = time.monotonic()
                try:
                    self._backend.warmup_search()
                    self._warmup_info(
                        f"RAG-поиск готов за {time.monotonic() - t0:.1f} с")
                except Exception as e:  # noqa: BLE001
                    search_error.append(str(e))
                    self.get_logger().warn(
                        f"прогрев RAG-поиска не удался: {e}")
                finally:
                    search_done.set()

            threading.Thread(
                target=_warm_search, daemon=True,
                name="mirea_rag_warm_search").start()

        if getattr(self._backend, "osm_enabled", False):
            self._warmup_info("OSM: ожидание сервиса...")
            try:
                # Native system_one грузит Kev ~10 с; не сдаёмся через 5 с.
                ready = True
                if hasattr(self._backend, "osm_ready"):
                    deadline = time.monotonic() + 45.0
                    while not self._backend.osm_ready(0.5):
                        if time.monotonic() >= deadline:
                            ready = False
                            break
                        time.sleep(0.5)
                if ready:
                    self._warmup_info("OSM: сервис готов, первый запрос")
                    self._backend.osm_classify("привет", 5.0)
                    self._warmup_info(
                        f"OSM готов за {time.monotonic() - self._warmup_t0:.1f} с")
                else:
                    self.get_logger().warn(
                        "прогрев OSM: сервис не появился за 45 с")
            except Exception as e:  # noqa: BLE001
                self.get_logger().warn(f"прогрев OSM не удался: {e}")

        if self._warmup_llm and hasattr(self._backend, "warmup_llm"):
            self._warmup_info("LLM: прогрев...")
            try:
                # rkllm грузит модель ~10 с и только потом поднимает
                # action-сервер; не сдаёмся через 5 с.
                ready = True
                if hasattr(self._backend, "wait_llm_server"):
                    deadline = time.monotonic() + 45.0
                    while not self._backend.wait_llm_server(0.5):
                        if time.monotonic() >= deadline:
                            ready = False
                            break
                if ready:
                    self._backend.warmup_llm()
                    self._warmup_info(
                        f"LLM готов за {time.monotonic() - self._warmup_t0:.1f} с")
                else:
                    self.get_logger().warn(
                        "прогрев LLM: сервер не появился за 45 с")
            except Exception as e:  # noqa: BLE001
                self.get_logger().warn(f"прогрев LLM не удался: {e}")

        if self._warmup_search and hasattr(self._backend, "warmup_search"):
            # Поиск стартовал в начале функции. Ждём его только если явно
            # попросили; иначе команды и LLM готовы, а поиск догружается.
            if search_error:
                self.get_logger().warn(
                    f"RAG-поиск будет недоступен до перезапуска: {search_error[0]}")
            elif not search_done.is_set():
                if self._warmup_wait_search:
                    remaining = max(0.0, 30.0 - (
                        time.monotonic() - self._warmup_t0))
                    if not search_done.wait(timeout=remaining):
                        self.get_logger().warn(
                            "прогрев RAG-поиска идёт >30 с (CPU/диск); "
                            "готовность объявляю, поиск догрузится в фоне")
                else:
                    self._warmup_info(
                        "RAG-поиск ещё грузится; готовность не ждёт его")

        self._warming = False
        pending = self._pending_text
        self._pending_text = None
        self._warmup_info(
            f"модели готовы за {time.monotonic() - self._warmup_t0:.1f} с")
        if self._announce_ready:
            self._announce_ready_now()
        if old_nice is not None:
            try:
                os.nice(old_nice - os.nice(0))
            except Exception:  # noqa: BLE001
                pass
        if pending:
            self.get_logger().info(
                f"прогрев моделей: обрабатываю отложенную фразу «{pending}»")
            self._handle_text(pending)

    @staticmethod
    def _phrase_key(text: str) -> str:
        text = re.sub(r"[\W_]+", " ", (text or "").lower(), flags=re.UNICODE)
        return re.sub(r"\s+", " ", text).strip()

    def _load_command_phrases(self) -> set[str]:
        if not self.get_parameter("command_filter_enabled").value:
            return set()
        raw = (self.get_parameter("command_filter_config")
               .get_parameter_value().string_value or "").strip()
        paths = []
        if raw:
            paths.append(Path(raw).expanduser())
        try:
            from ament_index_python.packages import get_package_share_directory
            paths.append(
                Path(get_package_share_directory("rds_2p_commands"))
                / "config" / "panda_commands.yaml")
        except Exception:  # noqa: BLE001
            pass
        for path in paths:
            try:
                if not path.is_file():
                    continue
                doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except Exception as e:  # noqa: BLE001
                self.get_logger().warn(
                    f"фильтр команд: не прочитан {path}: {e}")
                continue
            phrases: set[str] = set()

            def walk(node) -> None:
                if isinstance(node, dict):
                    if node.get("kind") == "question":
                        for option in node.get("options") or []:
                            if not isinstance(option, dict):
                                continue
                            for item in option.get("examples") or []:
                                key = self._phrase_key(str(item))
                                if key:
                                    phrases.add(key)
                    for value in node.values():
                        walk(value)
                elif isinstance(node, list):
                    for value in node:
                        walk(value)

            walk(doc)
            if phrases:
                return phrases
        return set()

    # ⚠️ ПРАВИЛО ДЛЯ АГЕНТОВ (не удалять этот комментарий):
    # Маршрутизация «команда Панды vs вопрос для MIRÉA-RAG» решается
    # КЛАССИФИКАТОРОМ (system_one/OSM), а НЕ regex или списками ключевых слов.
    # Здесь допустим только точный матч по таблице примеров команд из конфигурации
    # (panda_commands.yaml) — это данные сценария, а не эвристика смысла.
    # НЕ добавлять сюда regex вида «похоже на вопрос» (кто/что/где/…), префильтры
    # намерения и прочие semantic-костыли: слово «что» в середине фразы («главное
    # что работать») — не вопрос, и такая фраза НЕ должна теряться ни у RAG, ни у
    # команд. Если два потребителя конкурируют за NPU / ловят таймаут — чинить
    # сериализацию/очередь/таймаут на уровне system_one, а НЕ отсекать фразы regex'ом.
    # (Ровно такой костыль `question_prefilter_regex` был удалён из panda_commands.)
    def _is_command_phrase(self, text: str) -> bool:
        if not self._command_phrases:
            return False
        key = self._phrase_key(text)
        key = re.sub(r"\bставай\b", "вставай", key)
        return key in self._command_phrases

    # --- приём транскрипции ------------------------------------------------
    @staticmethod
    def _normalize_wake_match(m: re.Match) -> str:
        """Банда/банды/... → Панда/панды/...; «панда» не трогаем."""
        word = m.group(0)
        if not word.lower().startswith("банд"):
            return word
        repl = "панд" + word[4:]
        if word.isupper():
            return repl.upper()
        if word[0].isupper():
            return repl[0].upper() + repl[1:]
        return repl

    def _normalize_wake_word(self, text: str) -> tuple[bool, str]:
        """Вернуть (найдено ли обращение, текст с банда→панда)."""
        if not self._wake_required:
            return True, self._wake_re.sub(self._normalize_wake_match, text)
        found = bool(self._wake_re.search(text))
        if not found:
            return False, text
        return True, self._wake_re.sub(self._normalize_wake_match, text)

    def _reset_history(self) -> None:
        self.history.clear()
        try:
            self._backend.reset_history()
        except Exception as e:  # noqa: BLE001
            self.get_logger().warning(f"сброс KV-кэша не сработал: {e}")

    def _on_transcription(self, msg: Transcription) -> None:
        text = (msg.text or "").strip()
        if not text:
            return
        fixed = _MIREA_ARTIFACT.sub(_MIREA_CANON, text)
        if fixed != text:
            self.get_logger().info(f"Транскрипт: {fixed}  (было: {text})")
        else:
            self.get_logger().info(f"Транскрипт: {text}")
        text = fixed
        if self._warming:
            # Не теряем первую фразу и не сталкиваем её с прогревочным LLM.
            self._pending_text = text
            self.get_logger().info(
                f"прогрев моделей: отложил фразу «{text}» до готовности")
            return
        self._handle_text(text)

    def _on_stop(self, msg: Stop) -> None:
        if msg.level < Stop.LEVEL_SPEECH:
            return
        if not self._busy:
            return
        # Паролі и плеер глушатся сами по /stop; здесь — остановить свой цикл.
        self._stop_event.set()
        self.get_logger().warn(f"/stop level={msg.level}: прерываю генерацию/озвучку")

    def _handle_text(self, text: str) -> None:
        if self._busy:
            self.get_logger().info(
                f"пропуск: робот говорит/думает, себя не слушаем — «{text}»")
            return
        if len(text) < self._min_chars:
            self.get_logger().debug(f"слишком коротко, отброшено: «{text}»")
            return

        if self._forget_re.search(text):
            self.get_logger().info(f"команда сброса истории: «{text}»")
            self._reset_history()
            self._busy = True
            self._speak("История диалога очищена.", text)
            return

        found, question = self._normalize_wake_word(text)
        if not found:
            self.get_logger().info(
                f"пропуск: нет обращения «панда/банда» — «{text}»")
            return
        bare = re.sub(r"\s+", " ", self._wake_re.sub("", question))
        bare = bare.strip(" \t,.;:!?—–-")
        if self._is_command_phrase(bare):
            self.get_logger().info(
                f"пропуск: это команда Панды, RAG не отвечает — «{bare}»")
            return
        if not bare:
            self.get_logger().info(f"обращение без вопроса: «{text}»")
            self._busy = True
            self._speak("Да?", text)
            return
        if question != text:
            self.get_logger().info(f"вопрос с обращением: «{question}»")

        self._busy = True
        try:
            # Обращение («панда/банда») — это триггер, а не часть вопроса:
            # иначе OSM-гат видит «панда» и чаще отвечает «не МИРЭА»,
            # а поиск получает лишний токен.
            self._process(bare)
        except Exception as e:  # noqa: BLE001 — узел должен пережить любую ошибку
            self._busy = False
            self.get_logger().error(f"ошибка обработки «{text}»: {e}")

    def _announce_ready_now(self) -> None:
        """Запустить «готов» в фоне, не задерживая готовность пайплайна.

        Звук (music_player) — если файл на месте и доступен ffmpeg; иначе
        фраза через TTS (Paroli). В docker-образах ffmpeg нет, поэтому на
        роботе/десктопе по умолчанию срабатывает фраза «Я готов.».
        """
        path = self._ready_sound
        have_sound = bool(
            path and os.path.isfile(path)
            and shutil.which("ffmpeg") is not None
            and shutil.which("ros2") is not None)
        if have_sound:
            self._warmup_info(f"готовность: звук {path}")

            def _play_ready() -> None:
                ok = False
                try:
                    proc = subprocess.Popen(
                        ["ros2", "run", "rds_2p_audio", "music_player.py", path,
                         "--gain", f"{self._ready_sound_gain:g}"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        env=os.environ.copy())
                    code = proc.wait(timeout=15.0)
                    ok = (code == 0)
                    if not ok:
                        self.get_logger().warn(
                            f"готовность: music_player вернул {code}; "
                            f"говорю фразу вместо")
                except Exception as e:  # noqa: BLE001
                    self.get_logger().warn(
                        f"готовность: звук не проигран: {e}")
                if not ok and self._ready_phrase:
                    self._speak_chunk(self._ready_phrase)

            threading.Thread(
                target=_play_ready, daemon=True,
                name="mirea_rag_ready_sound").start()
            return
        if self._ready_phrase:
            self._warmup_info(f"готовность: фраза «{self._ready_phrase}»")
            threading.Thread(
                target=self._speak_chunk, args=(self._ready_phrase,),
                daemon=True, name="mirea_rag_ready_phrase").start()

    def _start_filler(self, done: threading.Event) -> None:
        """Сказать короткое «Хм...» и не ждать его — LLM считается параллельно.

        filler_wav (PCM16 mono) — публикуем напрямую в /audio/output, без
        синтеза paroli: «раздумья» не тратят инференс TTS. Нет wav — прежний
        путь через Speak.
        """
        try:
            if not self._filler_enabled:
                done.set()
                return
            if self._filler_pcm is not None and self._filler_pub is not None:
                self.get_logger().info(
                    f"произносим: «{self._filler_text or 'Хм...'}» "
                    "(wav, пока LLM считает)")
                threading.Thread(
                    target=self._publish_filler_wav, args=(done,),
                    daemon=True, name="mirea_rag_filler_wav").start()
                return
            if not self._filler_text:
                done.set()
                return
            cli = self._speak_client
            if cli is None or not cli.service_is_ready():
                done.set()
                return
            req = Speak.Request()
            req.text = self._filler_text
            req.volume = self._volume
            self.get_logger().info(
                f"произносим: «{self._filler_text}» (пока LLM считает)")
            future = cli.call_async(req)

            def _finished(fut) -> None:
                done.set()
                try:
                    res = fut.result()
                except Exception as e:  # noqa: BLE001
                    self.get_logger().warn(f"TTS filler: {e}")
                    return
                if res is not None and not res.success:
                    self.get_logger().warn(f"Paroli filler: {res.message}")

            future.add_done_callback(_finished)
        except Exception as e:  # noqa: BLE001
            done.set()
            self.get_logger().warn(f"filler: {e}")

    def _publish_filler_wav(self, done: threading.Event) -> None:
        """WAV-филлер → AudioStamped в /audio/output (как tts_node: int16 mono,
        chunk 4096, первые publish_lead_sec — burst'ом, дальше в темпе 1x).
        done взводится по концу публикации; /stop обрывает публикацию."""
        try:
            pcm = self._filler_pcm
            if pcm is None:
                return
            gain = float(self._volume)
            if gain != 1.0:
                y = pcm.astype(np.float64) * gain
                pcm = np.clip(y, -32768.0, 32767.0).astype(np.int16)
            sr = int(self._filler_rate) or 44100
            chunk = 4096
            lead = 0.5
            t_next = time.monotonic() - lead
            clock = self.get_clock()
            i = 0
            n = pcm.size
            while i < n:
                if self._stop_event.is_set():
                    return
                piece = pcm[i:i + chunk]
                if piece.size == 0:
                    break
                msg = AudioStamped()
                msg.header.stamp = clock.now().to_msg()
                msg.header.frame_id = "tts.filler"
                msg.audio.info.format = PA_INT16
                msg.audio.info.channels = 1
                msg.audio.info.rate = sr
                msg.audio.info.chunk = int(piece.size)
                msg.audio.audio_data.int16_data = _np_int16_to_ros_sequence(piece)
                self._filler_pub.publish(msg)
                i += chunk
                t_next += piece.size / float(sr)
                delay = t_next - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
        except Exception as e:  # noqa: BLE001
            self.get_logger().warn(f"filler wav: {e}")
        finally:
            done.set()

    # --- генерация ответа и произнесение -----------------------------------
    def _cleanup_interrupt(self, question: str) -> None:
        # Прерванный ход не попадает в историю; KV-кэш сервера содержит
        # обрезанный assistant-ход — сбрасываем его, иначе следующий префилл
        # разъедется.
        try:
            self._backend.reset_history()
        except Exception as e:  # noqa: BLE001
            self.get_logger().warn(f"сброс KV после прерывания: {e}")
        self._busy = False
        self.get_logger().info(f"прервано по /stop: «{question}»")

    def _process(self, question: str) -> None:
        self._stop_event.clear()
        self.get_logger().info(f"вопрос: «{question}»")
        chunker = TtsChunker(self._min_chunk) if self._stream_tts else None
        spoken_any = False
        filler_done = threading.Event()
        filler_started = False

        def start_filler() -> None:
            nonlocal filler_started
            if filler_started:
                return
            filler_started = True
            self._start_filler(filler_done)

        # «Хм...» сразу при входе в RAG/LLM-ветку, не дожидаясь OSM-гата/поиска:
        # дальше Speak идёт параллельно с классификацией и поиском.
        start_filler()

        def on_token(piece: str) -> None:
            # Вызывается синхронно из ask_gated по мере генерации: кусок,
            # набранный до знака препинания, сразу уходит в TTS. Пока сервис
            # озвучивает его, следующие токены копятся в очереди emit().
            nonlocal spoken_any
            if self._stop_event.is_set():
                raise _Interrupted()
            if chunker is None or not piece:
                return
            for chunk in chunker.feed(piece):
                if self._stop_event.is_set():
                    raise _Interrupted()
                if not spoken_any and not filler_done.is_set():
                    filler_done.wait(timeout=3.0)
                self._speak_chunk(chunk)
                spoken_any = True

        try:
            answer, _rag_ctx, turn_msgs = ask_gated(
                question, self.history, on_token=on_token,
                backend=self._backend, force_rag=self._force_rag,
                on_llm_start=start_filler,
                skip_osm_gate=not self._osm_gate_enabled)
        except _Interrupted:
            self._cleanup_interrupt(question)
            return
        except Exception as e:  # noqa: BLE001 — узел должен пережить любую ошибку
            self._busy = False
            self.get_logger().error(f"RAG не ответил на «{question}»: {e}")
            return

        if self._stop_event.is_set():
            self._cleanup_interrupt(question)
            return

        if chunker is not None:
            # Хвост потока уже доганяется в бэкенде (result.text — тот же
            # аккумулятор, что и фидбеки), поэтому здесь остаётся только
            # добить буфер чанкера.
            for chunk in chunker.flush():
                if self._stop_event.is_set():
                    self._cleanup_interrupt(question)
                    return
                if not spoken_any and not filler_done.is_set():
                    filler_done.wait(timeout=3.0)
                self._speak_chunk(chunk)
                spoken_any = True

        if turn_msgs is not None and answer:
            # В историю — дословно сообщения хода (обычно echo turn_messages с
            # сервера), assistant-реплика — сырой поток токенов. Только так
            # LLM-сервер на следующем ходу узнаёт префикс и отдаёт reuse.
            # Историю не режем и не переформатируем.
            self.history.extend(turn_msgs)
            self.history.append({"role": "assistant", "content": answer})

        if chunker is None:
            # Прежний режим: весь ответ одним асинхронным вызовом.
            if self._stop_event.is_set():
                self._cleanup_interrupt(question)
                return
            if not filler_done.is_set():
                filler_done.wait(timeout=3.0)
            spoken = _tts_clean(speakable(answer or ""))
            if not spoken:
                self.get_logger().warning(f"пустой ответ на «{question}» — не произносим")
                self._busy = False
                return
            self._speak(spoken, question)
            return

        # Speak возвращается по окончании ПУБЛИКАЦИИ последнего куска; в буфере
        # плеера ещё играет ~publish_lead+latency хвоста. Не освобождая _busy
        # раньше времени, не даём следующему «Хм...» наложиться на последние
        # слова ответа (ощущение «проглоченного» последнего предложения).
        if spoken_any and self._speak_tail_guard > 0:
            time.sleep(self._speak_tail_guard)

        self._busy = False
        if spoken_any:
            self.get_logger().info(f"произнесено (вопрос «{question}»)")
        else:
            self.get_logger().warning(f"пустой ответ на «{question}» — не произносим")

    def _speak_chunk(self, text: str) -> None:
        """Синхронный вызов Speak: paroli отдаёт аудио в темпе речи и возвращает
        ответ, когда кусок озвучен, — куски идут строго последовательно."""
        cli = self._speak_client
        if not cli.service_is_ready() and not cli.wait_for_service(
                timeout_sec=self._svc_timeout):
            self.get_logger().error(
                f"сервис {self._service} недоступен — кусок не произнесён: «{text}»")
            return
        req = Speak.Request()
        req.text = text
        req.volume = self._volume
        self.get_logger().info(f"произносим: «{text}»")
        # В Humble у Future.result() нет таймаута: ждём done-колбэк через Event
        # (колбэк исполняется потоком executor'а, группа Reentrant).
        done = threading.Event()
        future = cli.call_async(req)
        future.add_done_callback(lambda _f: done.set())
        if not done.wait(timeout=self._speak_timeout):
            self.get_logger().error(
                f"TTS не ответил за {self._speak_timeout:.0f} с на «{text}»")
            return
        try:
            res = future.result()
        except Exception as e:  # noqa: BLE001
            self.get_logger().error(f"TTS-сервис вернул ошибку на «{text}»: {e}")
            return
        if res is not None and not res.success:
            self.get_logger().warn(f"Paroli speak: {res.message}")

    def _speak(self, text: str, question: str) -> None:
        cli = self._speak_client
        if not cli.service_is_ready() and not cli.wait_for_service(
                timeout_sec=self._svc_timeout):
            self._busy = False
            self.get_logger().error(
                f"сервис {self._service} недоступен — ответ не произнесён: «{text}»")
            return

        req = Speak.Request()
        req.text = text
        req.volume = self._volume
        self.get_logger().info(f"произносим: «{text}»")

        future = cli.call_async(req)
        future.add_done_callback(
            lambda fut, q=question, t=text: self._on_spoken(fut, q, t))

    def _on_spoken(self, future, question: str, text: str) -> None:
        # Произнесение закончилось (TTS-сервис ответил) — узел снова слушает.
        self._busy = False
        try:
            res = future.result()
        except Exception as e:  # noqa: BLE001
            self.get_logger().error(f"TTS-сервис вернул ошибку на «{text}»: {e}")
            return
        if res is not None and not res.success:
            self.get_logger().warn(f"Paroli speak: {res.message}")
        else:
            self.get_logger().info(f"произнесено (вопрос «{question}»)")


def main(args=None) -> None:
    rclpy.init(args=args)
    node = MireaRagNode()
    executor = MultiThreadedExecutor()
    executor.add_node(node)
    try:
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
