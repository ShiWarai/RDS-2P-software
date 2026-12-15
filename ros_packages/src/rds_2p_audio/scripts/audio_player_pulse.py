#!/usr/bin/env python3
"""WSLg/desktop плеер /audio/output через pacat --raw (обычный libpulse-клиент).

PortAudio (и C++ audio_player_node, и его ALSA-mmap) молчит с pulse поверх
WSLg — даже на нативном unix-сокете. Поэтому здесь обычный клиент pacat
(PULSE_SERVER из env; на WSLg — unix:/mnt/wslg/PulseServer из docker/run.sh).
Декод/гейн — numpy (C-уровень, отпускает GIL).

Паралия (анти-underrun) решена на ИСТОЧНИКЕ: paroli.publish_lead_sec заранее
высылает ~1.2с чанков впереди realtime, поэтому буфер держится полным и
кратковременные стопы publish-цикла (NPU/GIL на кластере) не слышны. Клиенту
остаётся лишь небольшой фикс. lead для чистого старта pacat. Между фразами
подливаем тишину, чтобы RDP-канал не переходил в простій (треск на концах).
QoS best_effort (совместим со всеми издателями /audio/output), глубина большая.
"""
from __future__ import annotations

import array
import os
import queue
import subprocess
import threading
import time

import numpy as np
import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy
from audio_common_msgs.msg import AudioStamped

PA_INT16 = 8  # portaudio paInt16


def _pcm_bytes(msg: AudioStamped, gain: float) -> bytes:
    ad = msg.audio.audio_data
    if ad.int16_data:
        arr = np.asarray(ad.int16_data, dtype=np.int16).astype(np.float32) / 32768.0
    elif ad.float32_data:
        arr = np.asarray(ad.float32_data, dtype=np.float32)
    elif ad.int32_data:
        arr = np.asarray(ad.int32_data, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif ad.int8_data:
        arr = np.asarray(ad.int8_data, dtype=np.int8).astype(np.float32) / 128.0
    elif ad.uint8_data:
        arr = (np.asarray(ad.uint8_data, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        return b""
    if gain != 1.0:
        arr = np.tanh(arr * gain)
    return np.clip(arr * 32767.0, -32768.0, 32767.0).astype(np.int16).tobytes()


def _ms_to_bytes(ms, rate, channels):
    return max(2, int(rate * channels * 2 * ms / 1000)) & ~1


class AudioPlayerPulse(Node):
    def __init__(self):
        super().__init__("audio_player")
        self.declare_parameter("topic", "/audio/output")
        self.declare_parameter("pulse_sink", "")
        self.declare_parameter("pulse_server", "")
        self.declare_parameter("master_gain", 2.0)
        self.declare_parameter("qos_depth", 300)
        self.declare_parameter("max_queue_chunks", 400)
        self.declare_parameter("latency_ms", 200)
        self.declare_parameter("lead_ms", 300)      # фикс. преролл старта (пресёт кластер)
        self.declare_parameter("silence_gap_ms", 400)  # тише этого паузы не греем
        self.declare_parameter("publish_reference", True)  # эталон в "played" (липинк/AEC)
        self.topic = self.get_parameter("topic").value
        self.sink = self.get_parameter("pulse_sink").value or ""
        self.server = self.get_parameter("pulse_server").value or ""
        self.gain = float(self.get_parameter("master_gain").value)
        self.latency_ms = int(self.get_parameter("latency_ms").value)
        self.lead_ms = int(self.get_parameter("lead_ms").value)
        self.silence_gap_ms = int(self.get_parameter("silence_gap_ms").value)
        depth = int(self.get_parameter("qos_depth").value)
        maxq = int(self.get_parameter("max_queue_chunks").value)
        self.q = queue.Queue(maxsize=maxq)
        self.proc = None
        self.key = None
        self.cnt = 0
        self.buf_ms = 0.0
        self.last_data = 0.0
        self.stop = threading.Event()
        self.create_subscription(AudioStamped, self.topic, self.on_audio,
                                 QoSProfile(depth=depth, reliability=ReliabilityPolicy.BEST_EFFORT))
        self.ref_pub = None
        if bool(self.get_parameter("publish_reference").value):
            # Тот же контракт, что у C++ плеера: "played" ремуатится в
            # /audio/played; блоки публикуются по факту записи в pacat.
            self.ref_pub = self.create_publisher(
                AudioStamped, "played",
                QoSProfile(depth=50, reliability=ReliabilityPolicy.RELIABLE))
        self.writer = threading.Thread(target=self._write_loop, daemon=True)
        self.writer.start()
        self.get_logger().info(
            "audio_player_pulse: pacat client topic='%s' sink='%s' server='%s' gain=%.2f "
            "latency=%dms lead=%dms"
            % (self.topic, self.sink or "(default)", self.server or "(env)",
               self.gain, self.latency_ms, self.lead_ms))

    def on_audio(self, msg: AudioStamped):
        info = msg.audio.info
        rate = int(info.rate)
        channels = int(info.channels)
        if rate <= 0 or channels <= 0:
            return
        pcm = _pcm_bytes(msg, self.gain)
        if not pcm:
            return
        self.cnt += 1
        if self.cnt == 1 or self.cnt % 200 == 0:
            self.get_logger().info("recv #%d rate=%d ch=%d fmt=%d" % (self.cnt, rate, channels, info.format))
        self.buf_ms += len(pcm) / 2.0 / rate * 1000.0
        self.last_data = time.monotonic()
        try:
            self.q.put_nowait((rate, channels, pcm))
        except queue.Full:
            # Кластер прислал больше, чем мы успеваем съесть (например, длинный
            # preread). Дропаем СТАРЫЕ из очереди, держим свежий хвост в realtime.
            self.get_logger().warn("queue full (buf_ms=%.0f) — skip ahead" % self.buf_ms)
            try:
                while self.q.qsize() > self.q.maxsize // 2:
                    _, _, p = self.q.get_nowait()
                    self.buf_ms -= len(p) / 2.0 / rate * 1000.0
            except queue.Empty:
                pass
            try:
                self.q.put_nowait((rate, channels, pcm))
            except queue.Full:
                pass

    def _spawn(self, rate, channels):
        cmd = ["pacat", "--playback", "--raw", "--format=s16le",
               "--rate=%d" % rate, "--channels=%d" % channels,
               "--latency-msec=%d" % self.latency_ms,
               "--process-time-msec=%d" % max(60, self.latency_ms // 2)]
        if self.sink:
            cmd += ["--device=" + self.sink]
        env = dict(os.environ)
        if self.server:
            env["PULSE_SERVER"] = self.server
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, env=env)
        self.key = (rate, channels)

    def _kill(self):
        if self.proc is not None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.kill()
                self.proc.wait(timeout=2)
            except Exception:
                pass
            self.proc = None
            self.key = None

    def _write(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def _publish_reference(self, rate, channels, pcm: bytes):
        if self.ref_pub is None:
            return
        arr = array.array("h")
        arr.frombytes(pcm)
        msg = AudioStamped()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.header.frame_id = "audio_player"
        msg.audio.info.format = PA_INT16
        msg.audio.info.channels = channels
        msg.audio.info.rate = rate
        msg.audio.info.chunk = len(arr) // max(1, channels)
        msg.audio.audio_data.int16_data = arr
        self.ref_pub.publish(msg)

    def _write_loop(self):
        warmed = False   # лили ли тишину в текущей паузе (греем канал однократно)
        pending = None   # чанк изъят из очереди, ждём накопления lead (не выбрасываем!)
        while not self.stop.is_set():
            if self.proc is not None and self.proc.poll() is not None:
                self.get_logger().warn("pacat died (pulse restart?) — respawn")
                self._kill()
                warmed = False
            if pending is None:
                try:
                    pending = self.q.get(timeout=0.2)
                except queue.Empty:
                    pending = None
            if pending is None:
                if self.proc is not None and not warmed:
                    # Пауза/конец фразы: подлить тишины, чтобы RDP-канал не ушёл
                    # в простій (иначе треск на возобновлении). Один раз за паузу.
                    r, c = self.key or (44100, 1)
                    if (time.monotonic() - self.last_data) > self.silence_gap_ms / 1000.0:
                        try:
                            self._write(b"\x00" * _ms_to_bytes(200, r, c))
                            warmed = True
                        except Exception:
                            self._kill()
                            warmed = False
                continue
            rate, channels, pcm = pending
            fresh = (time.monotonic() - self.last_data) <= 0.4
            if self.proc is None or self.key != (rate, channels):
                self._kill()
                try:
                    self._spawn(rate, channels)
                except Exception as exc:
                    self.get_logger().warn("spawn: %s" % exc)
                    pending = None
                    continue
                warmed = False
            if self.buf_ms < self.lead_ms and fresh:
                continue  # держим pending в руке, копим lead
            try:
                self._write(pcm)
            except Exception as exc:
                self.get_logger().warn("playback: %s" % exc)
                self._kill()
                warmed = False
                continue
            self._publish_reference(rate, channels, pcm)
            self.buf_ms -= len(pcm) / 2.0 / rate * 1000.0
            if self.buf_ms < 0:
                self.buf_ms = 0.0
            pending = None
            warmed = False

    def destroy_node(self):
        self.stop.set()
        self._kill()
        super().destroy_node()


def main():
    rclpy.init()
    node = AudioPlayerPulse()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
