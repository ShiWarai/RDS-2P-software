#!/usr/bin/env python3
"""Аудио для RDS-2P: ``audio_player`` (микшер → динамик) + опционально ``audio_capturer``.

Порядок нод: сначала плеер, затем захват (частично снижает конфликты ALSA/PortAudio).

Единственный launch-файл пакета для звука; мета-сборки (дисплей, vosk, paroli) — в ``rds_2p``,
см. ``voice_system.launch.py``.
"""

from __future__ import annotations

from launch import LaunchDescription
from launch.actions import (
    DeclareLaunchArgument,
    OpaqueFunction,
    SetEnvironmentVariable,
    UnsetEnvironmentVariable,
)
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def _as_bool(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _opaque_audio_nodes(context, *_args, **_kwargs):
    enable_capturer = _as_bool(context.launch_configurations.get("enable_capturer", "true"))
    capturer_respawn = _as_bool(context.launch_configurations.get("capturer_respawn", "true"))
    actions = []
    pulse_source = str(context.launch_configurations.get("pulse_source", "")).strip()
    if pulse_source:
        # Пин микрофона к конкретному Pulse-source (робот: es8388). Пусто на
        # desktop → PortAudio берёт default source (WSLg Pulse), не ломаясь.
        actions.append(SetEnvironmentVariable("PULSE_SOURCE", pulse_source))
    backend = str(context.launch_configurations.get("player_backend", "portaudio")).strip().lower()
    if backend == "pulse":
        # WSLg/desktop: pacat --raw (обычный libpulse-клиент). C++ PortAudio-плеер
        # молчит с pulse на WSLg (ALSA-mmap, проверено) — потому отдельный бэкенд.
        # player_lead_ms: статичный преролл клиента. 2500мс пока кластерный
        # paroli не развёз publish_lead_sec (pre-buffer на источнике); после
        # деплоя кластера снизить до 300.
        audio_player_node = Node(
            package="rds_2p_audio",
            executable="audio_player_pulse.py",
            name="audio_player",
            output="screen",
            parameters=[{
                "topic": LaunchConfiguration("output_topic"),
                "pulse_sink": LaunchConfiguration("pulse_sink"),
                "master_gain": ParameterValue(LaunchConfiguration("master_gain"), value_type=float),
                "qos_depth": ParameterValue(LaunchConfiguration("qos_depth"), value_type=int),
                "lead_ms": ParameterValue(LaunchConfiguration("player_lead_ms"), value_type=int),
            }],
            remappings=[("played", "/audio/played")],
            emulate_tty=True,
            respawn=True,
            respawn_delay=1.0,
        )
    else:
        audio_player_node = Node(
            package="rds_2p_audio",
            executable="audio_player_node",
            name="audio_player",
            output="screen",
            parameters=[{
                "topic": LaunchConfiguration("output_topic"),
                "device": ParameterValue(LaunchConfiguration("output_device"), value_type=int),
                "device_name": LaunchConfiguration("output_device_name"),
                "pulse_sink": LaunchConfiguration("pulse_sink"),
                "channels": ParameterValue(LaunchConfiguration("output_channels"), value_type=int),
                "output_sample_rate": ParameterValue(
                    LaunchConfiguration("output_sample_rate"), value_type=int
                ),
                "block_ms": ParameterValue(LaunchConfiguration("block_ms"), value_type=float),
                "latency_ms": ParameterValue(LaunchConfiguration("latency_ms"), value_type=float),
                "preroll_ms": ParameterValue(LaunchConfiguration("preroll_ms"), value_type=float),
                "source_evict_sec": ParameterValue(
                    LaunchConfiguration("source_evict_sec"), value_type=float
                ),
                "max_source_buffer_sec": ParameterValue(
                    LaunchConfiguration("max_source_buffer_sec"), value_type=float
                ),
                "qos_depth": ParameterValue(LaunchConfiguration("qos_depth"), value_type=int),
                "master_gain": ParameterValue(
                    LaunchConfiguration("master_gain"), value_type=float),
            }],
            remappings=[("played", "/audio/played")],
            emulate_tty=True,
        )

    if not enable_capturer:
        return actions + [audio_player_node]

    capturer_node = Node(
        package="audio_common",
        executable="audio_capturer_node",
        name="audio_capturer",
        parameters=[{
            "device": int(context.launch_configurations["capturer_device"]),
            "device_name": context.launch_configurations.get("capturer_device_name", ""),
            "rate": int(context.launch_configurations["capturer_rate"]),
            "channels": int(context.launch_configurations["capturer_channels"]),
            "format": int(context.launch_configurations["capturer_format"]),
            "chunk": int(context.launch_configurations["capturer_chunk"]),
        }],
        remappings=[("audio", context.launch_configurations["capturer_topic"])],
        output="screen",
        respawn=capturer_respawn,
        respawn_delay=1.0,
    )

    return actions + [audio_player_node, capturer_node]


def generate_launch_description():
    return LaunchDescription([
    # headless: без X11 libpulse/xcb сыпет xcb_connection_has_error
    UnsetEnvironmentVariable("DISPLAY"),
    DeclareLaunchArgument(
        "output_topic",
        default_value="/audio/output",
        description="Шина воспроизведения AudioStamped (контрактный frame_id + rate)",
    ),
    DeclareLaunchArgument(
        "player_backend",
        default_value="portaudio",
        description=(
            "portaudio — C++ микшер (робот: ALSA es8388); pulse — pacat --raw "
            "обычный клиент (desktop/WSLg: C++ PortAudio молчит с pulse через ALSA-mmap)"
        ),
    ),
    DeclareLaunchArgument(
        "player_lead_ms",
        default_value="2500",
        description=(
            "Статичный преролл клиента, мс. 2500 = защита от стопов publish-цикла "
            "paroli на кластере; после деплоя publish_lead_sec (pre-buffer источника) → 300"
        ),
    ),
        DeclareLaunchArgument(
            "output_device",
            default_value="-1",
            description="PortAudio индекс выхода (−1 = default ALSA; используется, если output_device_name пуст)",
        ),
        DeclareLaunchArgument(
            "output_device_name",
            default_value="",
            description=(
                "Подстрока имени выходного PortAudio-устройства. Пусто (default) — "
                "PortAudio берёт default output (ALSA/Pulse); на роботе задаётся 'es8388' "
                "через voice_system.launch.py"
            ),
        ),
        DeclareLaunchArgument(
            "pulse_sink",
            default_value="",
            description=(
                "Имя sink PulseAudio для PULSE_SINK у audio_player. Пусто (default) — не "
                "тревожить окружение (PortAudio/Pulse default sink); на роботе 'alsa_output.*es8388*' "
                "через voice_system.launch.py"
            ),
        ),
        DeclareLaunchArgument(
            "pulse_source",
            default_value="",
            description=(
                "Имя source PulseAudio для PULSE_SOURCE у audio_capturer. Пусто (default) — "
                "PortAudio/Pulse default source (на desktop — WSLg); на роботе 'alsa_input.*es8388*' "
                "через voice_system.launch.py"
            ),
        ),
        DeclareLaunchArgument(
            "output_channels",
            default_value="1",
            description="Каналы динамика",
        ),
        DeclareLaunchArgument(
            "output_sample_rate",
            default_value="44100",
            description="Должен совпадать с полем audio.info.rate у входящего потока",
        ),
        DeclareLaunchArgument(
            "block_ms",
            default_value="20.0",
        description="Размер блока PortAudio (мс) — такт колбэка и шага микширования. Больше — запас против underflow, меньше — задержка",
    ),
    DeclareLaunchArgument(
        "latency_ms",
        default_value="100.0",
        description=(
            "Размер буфера вывода PortAudio/ALSA (мс). Больше — сглаживание джиттера и "
            "меньше «прирывов» звука, но выше задержка. ≤0 — дефолтный high-latency устройства"
        ),
    ),
    DeclareLaunchArgument(
        "preroll_ms",
        default_value="120.0",
        description=(
            "Джиттер-буфер источника (мс): плеер не начинает играть, пока не накопит этот "
            "запас. Сглаживает рывки при realtime-подаче с джиттером. 0 — без preroll"
        ),
    ),
    DeclareLaunchArgument(
        "source_evict_sec",
            default_value="5.0",
            description="Удалять источник frame_id если нет новых сообщений дольше (с)",
        ),
        DeclareLaunchArgument(
            "max_source_buffer_sec",
            default_value="15.0",
            description="Буфер одного источника не длиннее этого (с); сверху — сброс старых кадров (backpressure)",
        ),
        DeclareLaunchArgument(
            "qos_depth",
            default_value="50",
            description="Очередь ROS подписчика /audio/output",
        ),
        DeclareLaunchArgument(
            "master_gain",
            default_value="2.0",
            description="Общий гейн микшера (голос + звуки); >1 громче, tanh-лимитер",
        ),
        DeclareLaunchArgument(
            "enable_capturer",
            default_value="true",
            description="false — только воспроизведение без микрофона",
        ),
        DeclareLaunchArgument(
            "capturer_device",
            default_value="-1",
            description="Индекс PortAudio микрофона (−1 = default input; список: python3 -m sounddevice)",
        ),
        DeclareLaunchArgument(
            "capturer_device_name",
            default_value="",
            description="Подстрока имени PortAudio input (es8388) — приоритетнее индекса, не зависит от Pulse default",
        ),
        DeclareLaunchArgument(
            "capturer_rate",
            default_value="44100",
            description="Частота захвата (встроенный ES8388 через Pulse по умолчанию 44100 Hz)",
        ),
        DeclareLaunchArgument(
            "capturer_channels",
            default_value="1",
            description="Каналы микрофона (безопасный дефолт для большинства USB/board mic — mono)",
        ),
        DeclareLaunchArgument(
            "capturer_format",
            default_value="8",
            description="PortAudio кодек (8=int16 для audio_common по умолчанию)",
        ),
        DeclareLaunchArgument(
            "capturer_chunk",
            default_value="1024",
            description="Размер чанка на одно сообщение AudioStamped входа микрофона",
        ),
        DeclareLaunchArgument(
            "capturer_topic",
            default_value="/audio/input",
            description="Выход топика аудиопоточного микрофона",
        ),
        DeclareLaunchArgument(
            "capturer_respawn",
            default_value="true",
            description="перезапускать audio_capturer при падении",
        ),
        OpaqueFunction(function=_opaque_audio_nodes),
    ])
