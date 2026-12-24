#!/usr/bin/env python3
"""ROS 2 system-one: нативный Kev/RKLLM на NPU.

Узел сам грузит Kev-0.8B и отдаёт /system_one/ask.
"""

import os

from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    return LaunchDescription([
        DeclareLaunchArgument(
            'model_root',
            default_value=os.environ.get('ROS_OSM_MODEL_PATH', ''),
            description='Каталог Kev: *.rkllm, tokenizer.json, pointer.json, *.npy'),
        DeclareLaunchArgument(
            'model_file', default_value='',
            description='Имя .rkllm в model_root; пусто — найти автоматически '
                        '(предпочитая *rubot*)'),
        # Пустые дефолты — автопоиск в ноде (та же схема, что у rkllm_node):
        # env ROS_RKLLM_LIB/ROS_RKNPU_LIB → vendor rkllm_ros
        # (lib/rkllm_ros/vendor/lib, unversioned .so) → legacy /opt/npu.
        DeclareLaunchArgument(
            'rkllm_lib',
            default_value=os.environ.get('ROS_RKLLM_LIB', ''),
            description='librkllmrt (явный путь); пусто — автопоиск'),
        DeclareLaunchArgument(
            'rknpu_lib',
            default_value=os.environ.get('ROS_RKNPU_LIB', ''),
            description='librknnrt (явный путь, RTLD_GLOBAL до RKLLM); '
                        'пусто — автопоиск'),
        DeclareLaunchArgument('model', default_value='kev-0.8b'),
        DeclareLaunchArgument(
            'max_context', default_value='2048',
            description='Потолок строки Kev (файл до 16384, ~1 MiB/токен RAM)'),

        Node(
            package='system_one_ros',
            executable='system_one_native',
            name='system_one',
            output='screen',
            parameters=[{
                'model_root': LaunchConfiguration('model_root'),
                'model_file': LaunchConfiguration('model_file'),
                'rkllm_lib': LaunchConfiguration('rkllm_lib'),
                'rknpu_lib': LaunchConfiguration('rknpu_lib'),
                'model': LaunchConfiguration('model'),
                'max_context': ParameterValue(
                    LaunchConfiguration('max_context'), value_type=int),
            }],
        ),
    ])
