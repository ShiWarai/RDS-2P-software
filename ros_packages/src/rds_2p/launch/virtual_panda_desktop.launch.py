"""Тело ВИРТУАЛЬНОЙ панды в desktop-образе (frontend, часть 1/2).

Симулирует «условно реальную панду» без NPU-узлов: виртуальные моторы/датчики
(imu) + MuJoCo-твин + политика ходьбы + телеоп. Голос/LLM/OSM/RAG и STT/TTS-движки
живут в virtual_panda_backend.launch.py на robot-rk3588 — оба конца видят один
граф по Zenoh (rmw_zenoh_cpp + ROS_DOMAIN_ID=0 + ZENOH_CONFIG_OVERRIDE).
Микрофон/динамик (по умолчанию include_audio:=true) — здесь, на десктопе.

Запуск::

    ros2 launch rds_2p virtual_panda_desktop.launch.py                 # MuJoCo-окно (WSLg) + аудио
    ros2 launch rds_2p virtual_panda_desktop.launch.py gui:=false      # headless MuJoCo
    ros2 launch rds_2p virtual_panda_desktop.launch.py include_teleop:=true
    ros2 launch rds_2p virtual_panda_desktop.launch.py include_audio:=false

Что поднимается:
  * gui:=true  — virtual_twin_desktop: ftservo-сим + мост joint→motor +
    /imu_transform + static TF + MuJoCo-окно + dance_action_server;
    cmd_vel_mux добавляется отдельно (в desktop-твине его нет);
  * gui:=false — virtual_twin_sim is_sim:=true: то же, но headless,
    с cmd_vel_mux; mtf02p/face в desktop-образе не собраны и пропускаются;
  * inference_node — ONNX-политика ходьбы (/joint_commands 50Hz);
  * include_teleop — teleop_twist_keyboard → /cmd_vel/keyboard (источник
    cmd_vel_mux; при auto_follow мукс сам переключается на свежий источник).

Проверка: ``ros2 node list`` покажет локальные (/motor_controller,
/joint_to_motor_bridge, /imu_transform_publisher, /cmd_vel_mux,
/rds2p_simulation, /rds2p_inference) и кластерные (/system_one, /rkllm_ros,
/panda_commands, /mirea_rag).
"""
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, IncludeLaunchDescription
from launch.conditions import IfCondition
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import (
    LaunchConfiguration, PathJoinSubstitution, PythonExpression)
from launch_ros.actions import Node
from launch_ros.substitutions import FindPackageShare


def generate_launch_description():
    is_gui = PythonExpression([
        "'", LaunchConfiguration("gui"), "' == 'true'"])
    is_headless_twin = PythonExpression([
        "'", LaunchConfiguration("gui"), "' != 'true'"])
    ftservo_config = PathJoinSubstitution([
        FindPackageShare("ftservo_ros"), "config", "config_example.yaml"])
    offsets_config = PathJoinSubstitution([
        FindPackageShare("rds_2p"), "config", "joint_offsets_example.yaml"])

    return LaunchDescription([
        DeclareLaunchArgument(
            "gui", default_value="true",
            description="true — MuJoCo-окно (WSLg, virtual_twin_desktop); "
                        "false — headless MuJoCo (virtual_twin_sim is_sim:=true)"),
        DeclareLaunchArgument(
            "headless", default_value="false",
            description="Для gui:=true — твин без окна (virtual_twin_desktop)"),
        DeclareLaunchArgument(
            "interface", default_value="/dev/ttyS7",
            description="«Последовательный» интерфейс моторов (в симе декоративен)"),
        DeclareLaunchArgument(
            "is_sim", default_value="true",
            description="Режим симуляции моторов (ftservo)"),
        DeclareLaunchArgument(
            "include_inference", default_value="true",
            description="Поднимать ONNX-политику ходьбы (inference_node)"),
        DeclareLaunchArgument(
            "include_teleop", default_value="false",
            description="Поднимать teleop_twist_keyboard → источник мукса"),
        DeclareLaunchArgument(
            "teleop_topic", default_value="/cmd_vel/keyboard",
            description="Топик Twist телеопа (источник cmd_vel_mux, не /cmd_vel)"),
        DeclareLaunchArgument(
            "include_audio", default_value="true",
            description="Поднимать audio.launch.py: микрофон→/audio/input, "
                        "динамик←/audio/output (WSLg/PortAudio default). Для голоса "
                        "с ноутбука в общем zenoh-графе с backend — default true."),
        DeclareLaunchArgument("capturer_topic", default_value="/audio/input"),
        DeclareLaunchArgument("audio_output_topic", default_value="/audio/output"),
        DeclareLaunchArgument(
            "require_control_input", default_value="true",
            description="Политика не едет без свежего /cmd_vel и active cmd_vel_mux"),
        DeclareLaunchArgument(
            "control_timeout_sec", default_value="0.5"),
        DeclareLaunchArgument(
            "base_log_level", default_value="warn",
            description="Лог-уровень ftservo/bridge/cmd_vel_mux: "
                        "debug | info | warn | error | fatal"),
        DeclareLaunchArgument(
            "mtf02p_log_level", default_value="warn"),
        DeclareLaunchArgument(
            "face_log_level", default_value="info"),
        DeclareLaunchArgument(
            "dance_joy_log_level", default_value="warn"),
        DeclareLaunchArgument(
            "motor_command_rate", default_value="50.0",
            description="Частота команд виртуальным моторам (Гц)"),
        DeclareLaunchArgument(
            "use_sim_time", default_value="true"),

        # --- твин: GUI (MuJoCo-окно) или headless -----------------------------
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("rds_2p_inference"), "launch",
                    "virtual_twin_desktop.launch.py"])]),
            launch_arguments={
                "use_sim_time": LaunchConfiguration("use_sim_time"),
                "interface": LaunchConfiguration("interface"),
                "config_file": ftservo_config,
                "offsets_config_file": offsets_config,
                "is_sim": LaunchConfiguration("is_sim"),
                "log_level": LaunchConfiguration("base_log_level"),
                "headless": LaunchConfiguration("headless"),
                "motor_command_rate": LaunchConfiguration(
                    "motor_command_rate"),
                "dance_joy_log_level": LaunchConfiguration(
                    "dance_joy_log_level"),
            }.items(),
            condition=IfCondition(is_gui),
        ),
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
            condition=IfCondition(is_headless_twin),
        ),
        # cmd_vel_mux входит в virtual_twin_sim, но НЕ в virtual_twin_desktop —
        # без него политика с require_control_input не поедет.
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("rds_2p_cmd_vel_mux"), "launch",
                    "cmd_vel_mux.launch.py"])]),
            launch_arguments={
                "log_level": LaunchConfiguration("base_log_level"),
            }.items(),
            condition=IfCondition(is_gui),
        ),

        # --- политика ходьбы (ONNX → /joint_commands 50Hz) -------------------
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("rds_2p_inference"), "launch",
                    "inference_node.launch.py"])]),
            launch_arguments={
                "use_sim_time": LaunchConfiguration("use_sim_time"),
                "require_control_input": LaunchConfiguration(
                    "require_control_input"),
                "control_timeout_sec": LaunchConfiguration(
                    "control_timeout_sec"),
            }.items(),
            condition=IfCondition(LaunchConfiguration("include_inference")),
        ),

        # --- телеоп с клавиатуры → источник мукса /cmd_vel/keyboard ------------
        Node(
            package="teleop_twist_keyboard",
            executable="teleop_twist_keyboard",
            name="teleop_twist_keyboard",
            output="screen",
            emulate_tty=True,
            remappings=[("cmd_vel", LaunchConfiguration("teleop_topic"))],
            condition=IfCondition(LaunchConfiguration("include_teleop")),
        ),

        # --- аудио-I/O (mic→/audio/input, speaker←/audio/output), WSLg default --
        # Backend (virtual_panda_backend) даёт STT/TTS-движки; десктоп — реальный микрофон
        # и динамики. topic-имена согласованы с voice_system на кластере.
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([
                PathJoinSubstitution([
                    FindPackageShare("rds_2p_audio"), "launch",
                    "audio.launch.py"])]),
            launch_arguments={
                "capturer_topic": LaunchConfiguration("capturer_topic"),
                "output_topic": LaunchConfiguration("audio_output_topic"),
                "enable_capturer": "true",
                "player_backend": "pulse",
                "capturer_chunk": "4096",  # крупнее кольцо PortAudio -> нет дыр от jitter WSLg-over-TCP
            }.items(),
            condition=IfCondition(LaunchConfiguration("include_audio")),
        ),
    ])
