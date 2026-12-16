"""NPU-мозг ВИРТУАЛЬНОЙ панды в robot-rk3588-образе (backend, часть 2/2).

Аппаратно-зависимые расчёты для OrangePi5 (NPU RK3588): голос (GigaAM/Paroli),
локальная LLM, OSM, команды, RAG. Тело (виртуальные/реальные моторы, imu,
политика ходьбы) и **аудио-I/O (микрофон/динамик)** — в virtual_panda_desktop;
оба конца видят один граф по Zenoh (rmw_zenoh_cpp + ROS_DOMAIN_ID=0 +
ZENOH_CONFIG_OVERRIDE). По умолчанию `include_audio_io:=false` — на облаке
микрофона/динамика НЕТ (на голом OPi5 es8388 нет, а для виртуальной панды
звук живёт на десктопе). Для однокорпусной реальной панды audio-I/O включает
`panda.launch.py` (там include_audio_io:=true).

Запуск::

    ros2 launch rds_2p virtual_panda_backend.launch.py
    # реальная панда «всё в одной коробке» (моторы/политика/микрофон тоже здесь):
    ros2 launch rds_2p virtual_panda_backend.launch.py include_base:=true include_inference:=true include_audio_io:=true

Что поднимается:
  * voice_system — STT (GigaAM на NPU | Vosk) + Paroli + липсинк; аудио-I/O по умолчанию выключен;
  * rkllm_ros — локальная LLM на NPU (/rkllm_ros/complete);
  * system_one_ros — OSM нативно на NPU (/system_one/ask);
  * rds_2p_commands — команды на /audio/input/transcription:
    ``commands_mode:=osm`` (panda_commands + system-one) по умолчанию или
    ``commands_mode:=regex`` (command_parser + commands.yaml);
  * mirea_rag_ros — RAG+LLM на том же топике (команды фильтруются,
    OSM-гейт включён);
  * include_base — virtual_twin_sim (реальные моторы + mtf02p + face) для
    однокорпусной конфигурации; include_inference — политика ходьбы рядом;
  * include_battery_monitor — телеметрия батареи по моторам.

RAG можно временно заблокировать сервисом::

    ros2 service call /mirea_rag/enable std_srvs/srv/SetBool "{data: false}"
"""
import os
from pathlib import Path

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, IncludeLaunchDescription
from launch.conditions import IfCondition
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import (
    LaunchConfiguration, PathJoinSubstitution, PythonExpression)
from launch_ros.substitutions import FindPackageShare


def generate_launch_description():
    share_rag = Path(get_package_share_directory("mirea_rag_ros"))
    ftservo_config = PathJoinSubstitution([
        FindPackageShare("ftservo_ros"), "config", "config_example.yaml"])
    offsets_config = PathJoinSubstitution([
        FindPackageShare("rds_2p"), "config", "joint_offsets_example.yaml"])
    bundle = LaunchConfiguration("local_bundle_dir")

    return LaunchDescription([
        DeclareLaunchArgument(
            "stt", default_value="gigaam",
            description="STT для voice_system: gigaam | vosk"),
        DeclareLaunchArgument(
            "vosk_model_path",
            default_value=os.environ.get("ROS_VOSK_MODEL_PATH", ""),
            description="Каталог модели Vosk; пусто — модель из share/vosk_ros"),
        DeclareLaunchArgument(
            "gigaam_model_path",
            default_value=os.environ.get("ROS_GIGAAM_MODEL_PATH", ""),
            description="Каталог/файл модели GigaAM; пусто — модель из share/gigaam_ros"),
        DeclareLaunchArgument(
            "paroli_model_root",
            default_value=os.environ.get("ROS_PAROLI_MODEL_PATH", ""),
            description="Каталог HF-модели paroli-rknn-ru (внутри ruslan/)"),
        DeclareLaunchArgument("capturer_device", default_value="-1"),
        # Аппарат Panda RDS: встроенный кодек ES8388 (динамик + микрофон).
        # Задаём здесь (robot-лаунч), общий audio/voice_system остаются generic.
        DeclareLaunchArgument("output_device_name", default_value="es8388"),
        DeclareLaunchArgument(
            "pulse_sink", default_value="alsa_output.platform-es8388-sound.stereo-fallback"),
        DeclareLaunchArgument(
            "pulse_source", default_value="alsa_input.platform-es8388-sound.stereo-fallback"),
        DeclareLaunchArgument("vad_enabled", default_value="false"),
        DeclareLaunchArgument("denoise", default_value="none"),
        DeclareLaunchArgument(
            "lip_sync_log_level", default_value="info",
            description="Лог-уровень lip_sync_face"),
        DeclareLaunchArgument(
            "encoder_model_path",
            default_value=os.environ.get("ROS_LLM_ENCODER_PATH", "")),
        DeclareLaunchArgument(
            "llm_model_path",
            default_value=os.environ.get("ROS_LLM_RKLLM_PATH", "")),
        DeclareLaunchArgument(
            "system_one_url", default_value="http://127.0.0.1:18477",
            description="HTTP fallback (mode=http); native OSM URL не использует"),
        DeclareLaunchArgument(
            "osm_max_context", default_value="2048",
            description="Потолок строки Kev (файл до 16384, ~1 MiB/токен RAM)"),
        DeclareLaunchArgument(
            "osm_model_root",
            default_value=os.environ.get("ROS_OSM_MODEL_PATH", ""),
            description="Каталог OSM Kev (Rubot/MIREA)"),
        DeclareLaunchArgument(
            "osm_model_file", default_value="",
            description="Имя .rkllm; пусто — автоопределение в osm_model_root"),
        DeclareLaunchArgument(
            "commands_log_level", default_value="info",
            description="Лог-уровень command_parser/unified_action_server"),
        DeclareLaunchArgument(
            "commands_mode", default_value="osm",
            description="regex — command_parser по commands.yaml; "
                        "osm — panda_commands + system-one (локальная OSM)"),
        DeclareLaunchArgument(
            "commands_config", default_value="commands.yaml",
            description="Какой commands.yaml грузить command_parser (regex)"),
        DeclareLaunchArgument(
            "osm_config", default_value="panda_commands.yaml",
            description="Сценарий panda_commands (OSM) в share/rds_2p_commands/config/"),
        DeclareLaunchArgument(
            "osm_min_confidence", default_value="0.0",
            description="Порог confidence OSM-классификатора (0 = выключен)"),
        DeclareLaunchArgument(
            "rag_enabled", default_value="true",
            description="Начальное состояние входа RAG (сервис /mirea_rag/enable)"),
        DeclareLaunchArgument(
            # Средо-безопасный дефолт: сим/облако (is_sim:=true) берут репозиторную
            # calibrate_sim.json (1-в-1 с MuJoCo-сценой); реальная панда (is_sim:=false)
            # — живую калибровку OPi. Иначе systemd-путь робота (panda_robot→backend)
            # молча грузил сим-калибровку на живое железо.
            "motor_calibrate_path",
            default_value=PythonExpression([
                "'calibrate_sim.json' if '", LaunchConfiguration("is_sim"),
                "'.lower() == 'true' else "
                "'/home/orangepi/rtulab_feetech/calibrate.json'"]),
            description="Калибровка серво для /motors/commands (норма→регистр). "
                        "Относительное имя = share/rds_2p_commands/config/<имя>; "
                        "абсолютный путь — живая калибровка Panda-OPi. По умолчанию: "
                        "is_sim:=true → calibrate_sim.json, иначе → калибр OPi"),
        DeclareLaunchArgument(
            "local_search_backend", default_value="bundle",
            description="bundle — локальный BM25; api — удалённый /search"),
        DeclareLaunchArgument(
            "local_bundle_dir", default_value=str(share_rag / "bundle")),
        DeclareLaunchArgument(
            "rag_config", default_value="commands.yaml",
            description="commands.yaml для фильтра команд в RAG"),
        DeclareLaunchArgument(
            "include_base", default_value="false",
            description="Однокорпусная конфигурация: поднимать virtual_twin_sim "
                        "(реальные моторы, mtf02p, face) на этой же машине"),
        DeclareLaunchArgument(
            "include_inference", default_value="false",
            description="Однокорпусная конфигурация: политика ходьбы рядом"),
        DeclareLaunchArgument(
            "is_sim", default_value="false",
            description="Для include_base: сим-моторы вместо реальных"),
        DeclareLaunchArgument(
            "interface", default_value="/dev/ttyS7"),
        DeclareLaunchArgument(
            "base_log_level", default_value="warn",
            description="Лог-уровень motor_controller/bridge/cmd_vel_mux"),
        DeclareLaunchArgument(
            "mtf02p_log_level", default_value="warn"),
        DeclareLaunchArgument(
            "face_log_level", default_value="info"),
        DeclareLaunchArgument(
            "dance_joy_log_level", default_value="warn"),
        DeclareLaunchArgument(
            "motion_mode", default_value="walk",
            description="walk — ходьба/inference; pose — стоим и слушаем"),
        DeclareLaunchArgument(
            "require_control_input", default_value="true",
            description="Inference не едет без свежего /cmd_vel и active cmd_vel_mux"),
        DeclareLaunchArgument(
            "control_timeout_sec", default_value="0.5"),
        DeclareLaunchArgument(
            "include_battery_monitor", default_value="false",
            description="Поднимать battery_monitor (телеметрия батареи по моторам)"),
        DeclareLaunchArgument(
            "include_audio_io", default_value="false",
            description="Микрофон/динамик (audio.launch) на этом конце. Для виртуальной "
                        "панды false (звук на virtual_panda_desktop); true — однокорпусная "
                        "реальная панда (es8388 здесь же)"),

        # --- голос: STT (NPU) + Paroli; аудио-I/O по умолчанию НЕ поднимается ---
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("rds_2p"), "launch",
                    "voice_system.launch.py"])]),
            launch_arguments={
                "include_audio_io": LaunchConfiguration("include_audio_io"),
                "stt": LaunchConfiguration("stt"),
                "vosk_model_path": LaunchConfiguration("vosk_model_path"),
                "gigaam_model_path": LaunchConfiguration("gigaam_model_path"),
                "paroli_model_root": LaunchConfiguration("paroli_model_root"),
                "capturer_device": LaunchConfiguration("capturer_device"),
                "output_device_name": LaunchConfiguration("output_device_name"),
                "pulse_sink": LaunchConfiguration("pulse_sink"),
                "pulse_source": LaunchConfiguration("pulse_source"),
                "vad_enabled": LaunchConfiguration("vad_enabled"),
                "denoise": LaunchConfiguration("denoise"),
                "lip_sync_log_level": LaunchConfiguration(
                    "lip_sync_log_level"),
            }.items(),
        ),

        # --- LLM + OSM на NPU -------------------------------------------------
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("rkllm_ros"), "launch",
                    "rkllm.launch.py"])]),
            launch_arguments={
                "encoder_model_path": LaunchConfiguration("encoder_model_path"),
                "llm_model_path": LaunchConfiguration("llm_model_path"),
                "max_context_len": os.environ.get(
                    "ROS_LLM_MAX_CONTEXT_LEN", "16384"),
                "apply_chat_template": os.environ.get(
                    "ROS_LLM_APPLY_CHAT_TEMPLATE", "false"),
                "chat_template_system": os.environ.get(
                    "ROS_LLM_CHAT_TEMPLATE_SYSTEM", ""),
                "chat_template_prefix": os.environ.get(
                    "ROS_LLM_CHAT_TEMPLATE_PREFIX", "<|im_start|>user\\n"),
                "chat_template_postfix": os.environ.get(
                    "ROS_LLM_CHAT_TEMPLATE_POSTFIX",
                    "<|im_end|>\\n<|im_start|>assistant\\n"),
            }.items(),
        ),
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("system_one_ros"), "launch",
                    "system_one.launch.py"])]),
            launch_arguments={
                "mode": "native",
                "server_url": LaunchConfiguration("system_one_url"),
                "model_root": LaunchConfiguration("osm_model_root"),
                "model_file": LaunchConfiguration("osm_model_file"),
                "max_context": LaunchConfiguration("osm_max_context"),
            }.items(),
        ),

        # --- команды: regex или локальная OSM --------------------------------
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("rds_2p_commands"), "launch",
                    "commands_system.launch.py"])]),
            launch_arguments={
                "log_level": LaunchConfiguration("commands_log_level"),
                "config_file": LaunchConfiguration("commands_config"),
                "transcription_topics": "['/audio/input/transcription']",
                "command_debounce_sec": "3.0",
                "motor_calibrate_path": LaunchConfiguration("motor_calibrate_path"),
            }.items(),
            condition=IfCondition(PythonExpression([
                "'", LaunchConfiguration("commands_mode"), "' == 'regex'"])),
        ),
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("rds_2p_commands"), "launch",
                    "panda_commands.launch.py"])]),
            launch_arguments={
                "include_system_one": "false",
                "include_action_server": "true",
                "config_file": LaunchConfiguration("osm_config"),
                "input_topic": "/audio/input/transcription",
                "system_one_service": "/system_one/ask",
                "min_confidence": LaunchConfiguration("osm_min_confidence"),
                "log_level": LaunchConfiguration("commands_log_level"),
                "motor_calibrate_path": LaunchConfiguration("motor_calibrate_path"),
            }.items(),
            condition=IfCondition(PythonExpression([
                "'", LaunchConfiguration("commands_mode"), "' == 'osm'"])),
        ),

        # --- RAG на том же входе, команды фильтруются -----------------------
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("mirea_rag_ros"), "launch",
                    "mirea_rag.launch.py"])]),
            launch_arguments={
                "backend": "local",
                "transcription_topic": "/audio/input/transcription",
                # Виртуальная схема: paroli(OPi5)->WAN->desktop-плеер. Стрим по
                # 20-симв. кускам + медленный OSM = дыры на WAN. Говорим весь
                # ответ одним Speak (непрерывно на десктопе). На живой панде
                # (panda.launch) остаётся дефолт mirea_rag=true.
                "stream_tts": "false",
                "rag_enabled": LaunchConfiguration("rag_enabled"),
                "enable_service": "/mirea_rag/enable",
                "ignore_command_keywords": "true",
                "commands_config": LaunchConfiguration("rag_config"),
                "local_search_backend": LaunchConfiguration(
                    "local_search_backend"),
                "local_bundle_dir": bundle,
                "local_llm_clear_kv_before_query": "false",
                "osm_gate_enabled": "true",
                "command_filter_enabled": "true",
                "command_filter_config": PathJoinSubstitution([
                    FindPackageShare("rds_2p_commands"), "config",
                    LaunchConfiguration("osm_config")]),
            }.items(),
        ),

        # --- опционально: тело на той же машине (реальная панда) -------------
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("rds_2p_inference"), "launch",
                    "virtual_twin_sim.launch.py"])]),
            launch_arguments={
                "interface": LaunchConfiguration("interface"),
                "config_file": ftservo_config,
                "offsets_config_file": offsets_config,
                "is_sim": LaunchConfiguration("is_sim"),
                "log_level": LaunchConfiguration("base_log_level"),
                "mtf02p_log_level": LaunchConfiguration("mtf02p_log_level"),
                "face_log_level": LaunchConfiguration("face_log_level"),
                "dance_joy_log_level": LaunchConfiguration(
                    "dance_joy_log_level"),
            }.items(),
            condition=IfCondition(LaunchConfiguration("include_base")),
        ),
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("rds_2p_inference"), "launch",
                    "inference_node.launch.py"])]),
            launch_arguments={
                "require_control_input": LaunchConfiguration(
                    "require_control_input"),
                "control_timeout_sec": LaunchConfiguration(
                    "control_timeout_sec"),
            }.items(),
            condition=IfCondition(PythonExpression([
                "'", LaunchConfiguration("motion_mode"),
                "' == 'walk' and '", LaunchConfiguration("include_inference"),
                "'.lower() == 'true'"
            ])),
        ),
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("rds_2p"), "launch",
                    "battery_monitor.launch.py"])]),
            condition=IfCondition(LaunchConfiguration("include_battery_monitor")),
        ),
    ])
