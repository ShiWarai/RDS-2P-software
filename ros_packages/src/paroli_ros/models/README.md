# Модели

Голос больше не хранится в пакете. `paroli_ros` берёт его из
**`ROS_PAROLI_MODEL_PATH`** (HF **`ShiWarai/paroli-rknn-ru`**):

| Путь | Назначение |
|------|------------|
| `$ROS_PAROLI_MODEL_PATH/ruslan/encoder.onnx` | энкодер ONNX (CPU) |
| `$ROS_PAROLI_MODEL_PATH/ruslan/decoder.rknn` | декодер RKNN (NPU) |
| `$ROS_PAROLI_MODEL_PATH/ruslan/ru_RU-ruslan-medium.onnx.json` | конфиг голоса |
| `models/espeak-ng-data/` | фонемизация (остаётся в пакете) |

## Скачивание

```bash
set -a; source ros_packages/.env; set +a
hf download ShiWarai/paroli-rknn-ru --local-dir "$ROS_PAROLI_MODEL_PATH"
# или
git clone https://huggingface.co/ShiWarai/paroli-rknn-ru "$ROS_PAROLI_MODEL_PATH"
```

Другой каталог задаётся launch-аргументом `model_root` или параметром ноды
`model_root`. Переменная должна быть задана в `.env` — без неё нода не стартует.

`models/espeak-ng-data/` в git не хранится — `fetch_paroli_runtime.sh`
стейджит его из официального релиза rhasspy/piper-phonemize `2023.11.14-4`
в prepare robot-сборки (тот же дистрибутив, что и `vendor/lib`).