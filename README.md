# RDS-2P Software

Программное обеспечение для ROS 2-квадропеда **RDS-2P**: роботная платформа на базе Repka Pi 4 / RK3588.

[![Deploy](https://github.com/ShiWarai/RDS-2P-software/actions/workflows/deploy.yml/badge.svg)](https://github.com/ShiWarai/RDS-2P-software/actions/workflows/deploy.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![ROS 2 Humble](https://img.shields.io/badge/ROS%202-Humble-blueviolet.svg)](https://docs.ros.org/en/humble/index.html)
[![Platform](https://img.shields.io/badge/platform-arm64-orange.svg)](https://github.com/ShiWarai/RDS-2P-software)
[![Docker](https://img.shields.io/badge/docker-GHCR-blue.svg)](https://github.com/ShiWarai/RDS-2P-software/pkgs/container/rds-2p-software-desktop)

## Возможности

- Управление сервоприводами FTServo (SCS40) и IMU (MPU6050)
- Ходьба на ONNX-политике, инференс на CPU (x86_64) или NPU (RK3588)
- Голосовой интерфейс: STT (Vosk / GigaAM), TTS (Paroli), LLM (RKLLM)
- Камера Astra Mini, распознавание лиц, телеметрия
- Веб-симуляция на MuJoCo WASM в браузере
- Самодостаточные Docker-образы — ROS 2 на хосте не нужен

## Быстрый старт

### Docker (рекомендуется)

```bash
# Десктоп: twin-симуляция MuJoCo GUI
docker pull ghcr.io/shiwari/rds-2p-software-desktop:main
docker run --rm -it --gpus all ghcr.io/shiwari/rds-2p-software-desktop:main

# Борт робота (RK3588)
docker pull ghcr.io/shiwari/rds-2p-software-robot-rk3588:main
```

Подробности — [`docker/README.md`](docker/README.md).

### Нативная сборка

```bash
# 1. Подключите ROS 2 Humble
source /opt/ros/humble/setup.bash

# 2. Первый раз:
sudo rosdep init && rosdep update

# 3. Сборка (desktop или robot)
bash ros_packages/scripts/build_for_desktop.sh   # ПК / симуляция
cd ros_packages && ./scripts/build_for_robot.sh  # борт робота

# 4. Активируйте окружение
source ros_packages/install/setup.bash
```

Подробности, опции и ручная сборка — [`ros_packages/README.md`](ros_packages/README.md).

## Структура репозитория

| Каталог | Назначение |
|---------|------------|
| [`ros_packages/`](ros_packages/) | Colcon workspace: 24 ROS 2 пакета (модель, моторы, инференс, голос, LLM, телеметрия) |
| [`docker/`](docker/) | Docker-образы: desktop, robot, robot-rk3588, web |
| [`experiments/wasm_demo/`](experiments/wasm_demo/) | Простая браузерная симуляция (MuJoCo + three.js) |
| [`experiments/rds-2p_mujoco_wasm/`](experiments/rds-2p_mujoco_wasm/) | Веб-симулятор «Панда»: MuJoCo WASM + ONNX-политика, Laya, Vosk |
| `urdf_src/` | Исходники/черновики URDF |
| `mjcf_src/` | Скрипты и конфигурации MJCF |
| `experiments/inverse_kinematic/` | Наброски по обратной кинематике |

## Зависимости

- **ROS 2 Humble** (Ubuntu 22.04)
- Python 3.10, Colcon
- Внешние репозитории (FTServoLibrary, Orbbec SDK, ONNX, Vosk, GigaAM) — подтягиваются автоматически скриптами сборки
- Модели (LLM, OSM, TTS, STT) — не в git, пути в `ros_packages/.env` (шаблон: `.env.example`)

## Лицензия

[MIT](LICENSE)
