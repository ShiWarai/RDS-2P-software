#!/usr/bin/env python3
"""Арбитр прерываний: единственный голосовой вход для /stop.

Слушает транскрипции STT, матчит стоп-фразы (нечётко, STT их коверкает) и
публикует rds_2p_audio/msg/Stop с УРОВНЕМ (упорядоченным). Актёры глушатся,
если level >= их порога: mirea_rag/плеер — SPEECH, panda_commands — TASKS,
dance — ALL. Больше нигде прерывание по голосу не решается.
"""

from __future__ import annotations

import difflib
import re
import time

import rclpy
from rclpy.node import Node

from rds_2p_audio.msg import Stop, Transcription


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower().strip())


def _tokens(text: str) -> list[str]:
    return re.findall(r"\w+", text, flags=re.UNICODE)


class StopArbiter(Node):
    def __init__(self) -> None:
        super().__init__("stop_arbiter")

        self.declare_parameter("input_topic", "/audio/input/transcription")
        self.declare_parameter("stop_topic", "/stop")
        self.declare_parameter("keywords_speech",
                               "замолчи,молчи,тише,говори тише,хватит говорить")
        self.declare_parameter("keywords_tasks",
                               "отмена,отмени,заверши,отмени задачу")
        self.declare_parameter("keywords_all",
                               "стоп,хватит,остановись,останови,прекрати,полный стоп")
        self.declare_parameter("fuzzy_ratio", 0.75)
        self.declare_parameter("max_words", 6)
        self.declare_parameter("debounce_sec", 1.5)

        self._ratio = float(self.get_parameter("fuzzy_ratio").value)
        self._max_words = int(self.get_parameter("max_words").value)
        self._debounce = float(self.get_parameter("debounce_sec").value)
        self._last_sent = 0.0

        # Порядок важен: проверяем от высшего уровня к низшему.
        self._levels: list[tuple[int, list[str]]] = [
            (Stop.LEVEL_ALL, self._parse("keywords_all")),
            (Stop.LEVEL_TASKS, self._parse("keywords_tasks")),
            (Stop.LEVEL_SPEECH, self._parse("keywords_speech")),
        ]

        self._pub = self.create_publisher(Stop, self._param_str("stop_topic"),
                                          rclcpp_keep())
        self.create_subscription(
            Transcription, self._param_str("input_topic"),
            self._on_transcription, 10)
        self.get_logger().info(
            f"stop_arbiter: «{_topic_preview(self._levels)}» -> /stop "
            f"(fuzzy>={self._ratio:.2f}, фраза<={self._max_words} сл.)")

    def _param_str(self, name: str) -> str:
        return str(self.get_parameter(name).value)

    def _parse(self, name: str) -> list[str]:
        raw = self._param_str(name)
        return [_normalize(k) for k in raw.split(",") if _normalize(k)]

    def _match(self, text: str, tokens: list[str], keys: list[str]) -> bool:
        for key in keys:
            key_tokens = _tokens(key)
            if len(key_tokens) > 1:
                if key in text:
                    return True
                continue
            for tok in tokens:
                if tok == key or (
                        len(tok) >= 4 and len(key) >= 4
                        and difflib.SequenceMatcher(None, tok, key).ratio()
                        >= self._ratio):
                    return True
        return False

    def _on_transcription(self, msg: Transcription) -> None:
        text = _normalize(msg.text)
        if not text:
            return
        tokens = _tokens(text)
        if not tokens or len(tokens) > self._max_words:
            return  # стоп-фраза короткая; длинные реплики — не про прерывание
        level = 0
        for candidate, keys in self._levels:
            if self._match(text, tokens, keys):
                level = candidate
                break
        if not level:
            return
        now = time.monotonic()
        if now - self._last_sent < self._debounce:
            return
        self._last_sent = now
        out = Stop()
        out.level = level
        self._pub.publish(out)
        self.get_logger().warn(
            f"прерывание: «{text}» -> /stop level={level}")


def _topic_preview(levels) -> str:
    return " | ".join(f"{n}: {', '.join(keys)}" for n, (_, keys) in
                      zip(("ALL", "TASKS", "SPEECH"), levels))


def rclcpp_keep():
    from rclpy.qos import QoSProfile, ReliabilityPolicy, HistoryPolicy
    return QoSProfile(depth=5, reliability=ReliabilityPolicy.RELIABLE,
                      history=HistoryPolicy.KEEP_LAST)


def main() -> None:
    rclpy.init()
    node = StopArbiter()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == "__main__":
    main()
