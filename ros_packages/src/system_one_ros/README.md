# system_one_ros

ROS 2 (Humble) сервер решений **Kev-0.8B** на NPU RK3588 (`choice` / `noul` / `score`)
без генерации текста. По умолчанию Kev/RKLLM работает **внутри ROS 2 ноды**:
ни Docker, ни HTTP.

## Интерфейсы

| Интерфейс | Тип | Описание |
|-----------|-----|----------|
| `/system_one/ask` | `llm_msgs_ros/srv/Ask` | JSON `{model, state, questions}` — как `POST /v1/systemone` |
| `/system_one/health` | `std_srvs/srv/Trigger` | `success`, модели и каталог модели в `message` |

`Ask` принимает один или несколько вопросов за вызов. Поля `.srv`:

```
string request_json
---
bool success
string message
uint32 http_status
string response_json
uint32 latency_ms
```

## Native-узел

Узел **`system_one`** сам грузит `KevEngine` из
`system-one-rknn` (dev, RKLLM 2.0.0) и вызывает RKLLM напрямую. Параметры:

| Параметр | По умолчанию |
|----------|--------------|
| `model_root` | `ROS_OSM_MODEL_PATH` из `.env` |
| `model_file` | пусто → первый `*rubot*.rkllm` в `model_root` (`*-200*` — fallback) |
| `rkllm_lib` | пусто → автопоиск (см. ниже) |
| `rknpu_lib` | пусто → автопоиск (см. ниже); отсутствие не фатально (предупреждение) |
| `model` | `kev-0.8b` |
| `max_context` | `2048` (потолок строки; арена ~1 MiB/токен RAM) |

**Автопоиск RK-библиотек** (та же схема, что у `rkllm_node`, — один вендор на оба узла):
первый существующий из 1) параметр `rkllm_lib`/`rknpu_lib` (или env
`ROS_RKLLM_LIB`/`ROS_RKNPU_LIB`), 2) vendor пакета `rkllm_ros`
(`<prefix>/lib/rkllm_ros/vendor/lib/librkllmrt.so`, `librknnrt.so` — unversioned),
3) legacy `/opt/npu/librkllmrt-2.0.0.so` / `/opt/npu/librknnrt-2.3.2.so`.
В robot-образах путь (2) — штатный, `/opt/npu` и симлинки не нужны.

Активная модель — **`kev-0.8b-rubot-mirea-w8a8-opt0-ctx16384.rkllm`** (HF
[`ShiWarai/kev-0.8b-rubot-rknn`](https://huggingface.co/ShiWarai/kev-0.8b-rubot-rknn),
RKLLM Toolkit **2.0.0**, w8a8, пересобранный Rubot/MIREA: русские команды
робота + MIREA RAG gate; окно задаётся `max_context` на init). Fallback —
`kev-0.8b-w8a8-200.rkllm` (HF [`ShiWarai/kev-0.8b-rknn`](https://huggingface.co/ShiWarai/kev-0.8b-rknn),
merged Qwen3.5-0.8B).
Нужны также `tokenizer.json`, `pointer.json`, `q_weight.npy`, `q_bias.npy`,
`k_weight.npy`, `k_bias.npy`. Temperature в `pointer.json` — 2.2974
(rubot-mirea3-e3; у `-200`-модели 1.35035); там же `serving_thresholds`
(`no_command` 0.89, `mirea_gate` 0.5, `polite` 0.34, `direct` 0.5).

Сборка и запуск:

```bash
cd ~/RDS-2P-software/ros_packages
source /opt/ros/humble/setup.bash
colcon build --packages-select system_one_ros
source install/setup.bash
ros2 launch system_one_ros system_one.launch.py
```

Другие модель/библиотеки:

```bash
ros2 launch system_one_ros system_one.launch.py \
  model_root:=/path/to/kev rkllm_lib:=/path/to/librkllmrt.so
```

Проверка:

```bash
ros2 service call /system_one/health std_srvs/srv/Trigger '{}'
ros2 run system_one_ros example_ask '{"model":"kev-0.8b","state":"привет","questions":{"q":{"type":"noul"}}}'
```

## Пример: несколько вопросов за один вызов

```bash
cat >/tmp/systemone_request.json <<'JSON'
{
  "model": "kev-0.8b",
  "state": "Продовый сервер базы данных упал, клиенты не могут оплатить счета, всё срочно.",
  "questions": {
    "intent": {
      "type": "choice",
      "instructions": "Classify the root cause domain.",
      "criteria": {
        "infrastructure": "Database, hardware, network, or server failures",
        "billing": "Invoices, payments, refunds"
      }
    },
    "is_urgent": {"type": "noul", "instructions": "Requires immediate attention?"},
    "severity": {
      "type": "score",
      "instructions": "Rate the incident severity.",
      "criteria": ["Low", "Medium", "High"]
    }
  }
}
JSON
ros2 run system_one_ros example_ask --file /tmp/systemone_request.json
```

Другие формы вызова:

```bash
ros2 run system_one_ros example_ask '{"model":"kev-0.8b","state":"…","questions":{"q":{"type":"noul"}}}'
cat /tmp/systemone_request.json | ros2 run system_one_ros example_ask
ros2 service call /system_one/ask llm_msgs_ros/srv/Ask \
  "{request_json: '{\"model\":\"kev-0.8b\",\"state\":\"…\",\"questions\":{\"q\":{\"type\":\"noul\"}}}'}"
```

## Ошибки

Валидация JSON/модели — `success=false`, `http_status` 422, `response_json` с `detail`.
Ошибка инференса — `http_status` 500.

## Замечания

- Инференс сериализуется внутри ноды: параллельные `Ask` встают в очередь.
- Native-режим использует rubot 2.0.0-файл (`kev-0.8b-rubot-mirea-*.rkllm`):
  `max_context` по умолчанию 2048, поднимать при запасе RAM (~1 MiB/токен).
- Для native нужны RKLLM **2.0.0** / RKNN 2.3.2 (vendor `rkllm_ros`) и доступ к `/dev/dri`, `/dev/dma_heap`.
