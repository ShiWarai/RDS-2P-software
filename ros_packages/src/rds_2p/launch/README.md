# Launch файлы RDS-2P

## Основные launch файлы

### 🐼 Panda-стек (основные сценарии)
- **`panda.launch.py`** — единый стек «всё в одной коробке» (по умолчанию в `docker/run_robot.sh`): база + голос + LLM + команды + RAG на одной машине.
- **`virtual_panda_desktop.launch.py`** — desktop-контур (образ `rds2p/desktop`): виртуальное тело (MuJoCo-твин + вирт. моторы/IMU) + политика ходьбы + опц. телеоп. Соединяется с «мозгом» на роботе по Zenoh (`rmw_zenoh_cpp`, `ROS_DOMAIN_ID=0`, `ZENOH_CONFIG_OVERRIDE`).
  ```bash
  ros2 launch rds_2p virtual_panda_desktop.launch.py               # MuJoCo-окно (WSLg) + inference
  ros2 launch rds_2p virtual_panda_desktop.launch.py gui:=false    # headless-твин
  ros2 launch rds_2p virtual_panda_desktop.launch.py include_teleop:=true
  ```
  Ключевые аргументы: `gui`, `headless`, `include_inference`, `include_teleop`, `require_control_input`, `control_timeout_sec`, `motor_command_rate`.
- **`virtual_panda_backend.launch.py`** — robot-контур (образ `rds2p/robot-rk3588`): голос (GigaAM на NPU / Vosk + Paroli) + LLM (`rkllm_ros`) + OSM (`system_one_ros`) + команды (`commands_mode:=osm|regex`) + MIREA RAG (OSM-гейт). Тело не поднимает.
  ```bash
  ros2 launch rds_2p virtual_panda_backend.launch.py
  # Реальная панда «всё в одной коробке» (моторы + политика рядом):
  ros2 launch rds_2p virtual_panda_backend.launch.py include_base:=true include_inference:=true
  ```
  Ключевые аргументы: `stt`, `llm_model_path`, `encoder_model_path`, `osm_model_root`, `commands_mode`, `rag_enabled`, `include_base`, `include_inference`, `motion_mode`. RAG блокируется на лету: `ros2 service call /mirea_rag/enable std_srvs/srv/SetBool "{data: false}"`.

### 🤖 Визуализация робота
- **`sim/display.launch.py`** - Визуализация робота для реальных моторов и датчиков
  ```bash
  ros2 launch rds-2p sim/display.launch.py
  ```

### 🔧 Дополнительные файлы
- **`bridge_motors_to_joints.launch.py`** - Только мост мотор-сустав (без визуализации)
  ```bash
  ros2 launch rds-2p bridge_motors_to_joints.launch.py
  ```
- **`sim/fake_imu.launch.py`** - Фейковый IMU паблишер для разработки без железа
  ```bash
  ros2 launch rds-2p sim/fake_imu.launch.py
  ```
- **`sim/description.launch.py`** - Запуск robot_state_publisher (используется другими launch файлами)
- **`sim/controllers.launch.py`** - Контроллеры суставов
- **`sim/gazebo_sim.launch.py`** - Симуляция в Gazebo

### 🗣️ Голос + LLM
- **`voice_system.launch.py`** - голосовой контур: audio + STT (Vosk/GigaAM) + Paroli + lip_sync.
  Выбор распознавателя: `stt:=vosk` (по умолчанию, CPU) или `stt:=gigaam` (RKNN NPU).
  Для GigaAM — AEC (`aec_enabled:=true`, эталон `/audio/played`, barge-in) и шумодав
  `denoise:=rnnoise|none` (по умолчанию `none` — больше дальность).
  LLM (`rkllm_ros`/`system_one`/`mirea_rag`) сюда не входит — только распознавание, синтез и «рот».
  ```bash
  ros2 launch rds_2p voice_system.launch.py                 # Vosk
  ros2 launch rds_2p voice_system.launch.py stt:=gigaam     # GigaAM
  ```
- **`mirea_rag`** - диалог/LLM: транскрипции → OSM/поиск → `rkllm_ros` + Paroli.
  Команды идут отдельно через `rds_2p_commands` (`commands_mode:=osm|regex`).
  OSM работает нативно в `system_one_ros` (`/system_one/ask`), контейнер не нужен.

## Схема использования

### Для работы с реальными моторами:
```bash
# Терминал 1: Контроллер моторов
ros2 run ftservo_ros motor_controller_node --ros-args \
  -p interface:=/dev/ttyS7 \
  -p config_file:=src/ftservo_ros/config/config_example.yaml \
  -p is_sim:=false

# Терминал 2: Мост + визуализация
ros2 launch rds-2p bridge_motors_to_joints.launch.py
ros2 launch rds-2p sim/display.launch.py
```

### Для разработки без железа:
```bash
# Фейковый IMU для разработки
ros2 launch rds-2p sim/fake_imu.launch.py

# Визуализация робота
ros2 launch rds-2p sim/display.launch.py
```

### Для симуляции:
```bash
ros2 launch rds-2p sim/gazebo_sim.launch.py
```