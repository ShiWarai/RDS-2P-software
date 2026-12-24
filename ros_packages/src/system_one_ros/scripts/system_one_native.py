#!/usr/bin/env python3
"""Нативный ROS 2 сервер system-one: Kev-0.8B на RKLLM/NPU, без HTTP и Docker.

Сервис: ``~/ask`` (``llm_msgs_ros/srv/Ask``) — тот же JSON, что POST /v1/systemone.
``~/health`` — Trigger.

Модель и библиотеки задаются параметрами:
  model_root  — каталог с kev-*.rkllm, tokenizer.json, pointer.json, *.npy
  rkllm_lib   — librkllmrt (пусто — автопоиск: env ROS_RKLLM_LIB,
                затем vendor rkllm_ros, затем legacy /opt/npu)
  rknpu_lib   — librknnrt (пусто — автопоиск: env ROS_RKNPU_LIB, затем
                vendor rkllm_ros, затем legacy /opt/npu); грузится
                RTLD_GLOBAL до RKLLM, отсутствие не фатально
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import sys
import threading
import time

import rclpy
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from std_srvs.srv import Trigger

from llm_msgs_ros.srv import Ask

_HERE = os.path.dirname(os.path.realpath(__file__))
for _path in (_HERE, os.path.dirname(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from osm_app.api import (  # noqa: E402
    ApiError, LimitError, assemble, parse_request, response, softmax)
from osm_app.kev_engine import KevEngine  # noqa: E402


def _rk_vendor_dir() -> str:
    """Каталог RK-рантайма rkllm_ros (те же unversioned .so, что у rkllm_node)."""
    try:
        from ament_index_python.packages import get_package_prefix
    except Exception:  # noqa: BLE001
        return ''
    try:
        return os.path.join(
            get_package_prefix('rkllm_ros'), 'lib', 'rkllm_ros', 'vendor', 'lib')
    except Exception:  # noqa: BLE001
        return ''


def _resolve_rk_lib(
        param_value: str, env_name: str, vendor_name: str,
        legacy: str) -> str:
    """Первый существующий из: параметр → env → vendor rkllm_ros → legacy /opt/npu.

    Пустая строка — ничего не найдено (обязательность решает вызывающий).
    """
    vendor = _rk_vendor_dir()
    candidates = [
        (param_value or '').strip(),
        (os.environ.get(env_name) or '').strip(),
        os.path.join(vendor, vendor_name) if vendor else '',
        legacy,
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return ''


class SystemOneNative(Node):
    def __init__(self) -> None:
        super().__init__('system_one')

        self.declare_parameter(
            'model_root', os.environ.get('ROS_OSM_MODEL_PATH', ''))
        self.declare_parameter('model_file', '')
        # Пустые дефолты — автопоиск: env → vendor rkllm_ros → legacy /opt/npu.
        self.declare_parameter('rkllm_lib', os.environ.get('ROS_RKLLM_LIB', ''))
        self.declare_parameter('rknpu_lib', os.environ.get('ROS_RKNPU_LIB', ''))
        self.declare_parameter('model', 'kev-0.8b')
        # Потолок строки Kev (RAM арены ~1 MiB/токен; окно задаётся при init).
        self.declare_parameter('max_context', 2048)

        root = self._string_param('model_root')
        rkllm_lib = _resolve_rk_lib(
            self._string_param('rkllm_lib'), 'ROS_RKLLM_LIB',
            'librkllmrt.so', '/opt/npu/librkllmrt-2.0.0.so')
        rknpu_lib = _resolve_rk_lib(
            self._string_param('rknpu_lib'), 'ROS_RKNPU_LIB',
            'librknnrt.so', '/opt/npu/librknnrt-2.3.2.so')
        self._model = self._string_param('model') or 'kev-0.8b'
        self._max_context = int(self.get_parameter('max_context').value)

        if not root:
            raise RuntimeError('ROS_OSM_MODEL_PATH не задан — заполните .env')
        if not os.path.isdir(root):
            raise RuntimeError(f'нет каталога модели: {root}')
        if not rkllm_lib:
            raise RuntimeError(
                'нет RKLLM-библиотеки (librkllmrt.so): задайте параметр '
                'rkllm_lib или ROS_RKLLM_LIB, либо соберите rkllm_ros '
                '(vendor: lib/rkllm_ros/vendor/lib)')
        if rknpu_lib:
            ctypes.CDLL(rknpu_lib, mode=ctypes.RTLD_GLOBAL)
        else:
            self.get_logger().warning(
                'librknnrt.so не найдена — RKLLM может не загрузиться '
                '(NEEDED librknnrt.so); задайте rknpu_lib/ROS_RKNPU_LIB')
        os.environ['KEV_MAX_CONTEXT'] = str(self._max_context)
        self.get_logger().info(
            f'загружаю Kev из {root}, model_file='
            f'{self._string_param("model_file") or "auto"}, '
            f'({rkllm_lib}), max_context={self._max_context}')
        self._engine = KevEngine(
            root, rkllm_lib, self._string_param('model_file') or None)
        self._known = {self._engine.name}
        self._lock = threading.Lock()
        # FIFO-очередь: RAG и команды могут прийти одновременно, но NPU
        # выполняет строго по одному запросу. Так второй запрос не отъедает
        # чужой таймаут и не получает «нет ответа» из-за ожидания lock.
        self._ask_jobs: queue.Queue = queue.Queue()
        self._ask_worker = threading.Thread(
            target=self._ask_worker_loop, daemon=True,
            name='system_one_ask_worker')
        self._ask_worker.start()

        self._group = ReentrantCallbackGroup()
        self.create_service(
            Ask, '~/ask', self._on_ask, callback_group=self._group)
        self.create_service(
            Trigger, '~/health', self._on_health, callback_group=self._group)
        self.get_logger().info(
            f'system_one native готов: /system_one/ask, model={self._model}, '
            f'max_context={self._max_context}')

    def _string_param(self, name: str) -> str:
        return self.get_parameter(name).get_parameter_value().string_value

    def _on_health(
        self, _request: Trigger.Request, response_msg: Trigger.Response
    ) -> Trigger.Response:
        response_msg.success = True
        response_msg.message = (
            f'models={sorted(self._known)}; native; '
            f'root={self._string_param("model_root")}')
        return response_msg

    def _on_ask(
        self, request: Ask.Request, response_msg: Ask.Response
    ) -> Ask.Response:
        response_msg.success = False
        response_msg.http_status = 0
        job = {
            'request_json': request.request_json,
            'response': response_msg,
            'enqueued': time.monotonic(),
            'done': threading.Event(),
        }
        self._ask_jobs.put(job)
        if not job['done'].wait(timeout=120.0):
            response_msg.http_status = 504
            response_msg.message = 'system_one: таймаут очереди Ask'
        return response_msg

    def _ask_worker_loop(self) -> None:
        while True:
            job = self._ask_jobs.get()
            try:
                started = time.monotonic()
                queue_wait = started - job['enqueued']
                self._process_ask(
                    job['request_json'], job['response'], started, queue_wait)
            except Exception as exc:  # noqa: BLE001
                job['response'].success = False
                job['response'].http_status = 500
                job['response'].message = f'{type(exc).__name__}: {exc}'[:400]
            finally:
                job['done'].set()
                self._ask_jobs.task_done()

    def _process_ask(
        self, request_json: str, response_msg: Ask.Response,
        started: float, queue_wait: float,
    ) -> None:
        response_msg.success = False
        response_msg.http_status = 0

        try:
            payload = json.loads(request_json or 'null')
        except json.JSONDecodeError as exc:
            response_msg.message = f'request_json: {exc}'[:400]
            return response_msg
        if not isinstance(payload, dict):
            response_msg.message = 'request_json должен быть JSON-объектом'
            return response_msg

        try:
            model, state, items = parse_request(payload, self._known)
            answers = {}
            tokens = 0
            latency = 0.0
            with self._lock:
                for item in items:
                    logits, used, elapsed = self._engine.forward(state, item)
                    probs = softmax(logits, self._engine.temperature(item['kind']))
                    answers[item['id']] = assemble(item, probs)
                    tokens += used
                    latency += elapsed
            body = response(model, answers, tokens, 0, latency_ms=round(latency, 1))
        except ApiError as exc:
            response_msg.http_status = int(exc.status)
            response_msg.message = str(exc)[:400]
            response_msg.response_json = json.dumps(
                {'detail': exc.detail}, ensure_ascii=False)
            return response_msg
        except LimitError as exc:
            response_msg.http_status = 422
            response_msg.message = str(exc)[:400]
            response_msg.response_json = json.dumps(
                {'detail': [{'loc': ['body'], 'msg': str(exc),
                             'type': 'value_error'}]},
                ensure_ascii=False)
            return response_msg
        except Exception as exc:  # noqa: BLE001
            response_msg.http_status = 500
            response_msg.message = f'{type(exc).__name__}: {exc}'[:400]
            return response_msg

        response_msg.success = True
        response_msg.message = 'ok'
        response_msg.http_status = 200
        response_msg.response_json = json.dumps(body, ensure_ascii=False)
        service_ms = int((time.monotonic() - started) * 1000)
        response_msg.latency_ms = service_ms
        self.get_logger().info(
            f'native ask: queue={int(queue_wait * 1000)} ms, '
            f'service={service_ms} ms (tokens={tokens})')
        return response_msg


def main() -> None:
    rclpy.init()
    node = None
    try:
        node = SystemOneNative()
        executor = MultiThreadedExecutor(num_threads=3)
        executor.add_node(node)
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        if node is not None:
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
