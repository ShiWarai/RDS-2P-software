#!/usr/bin/env python3
"""ROS 2 system-one: нативный Kev/RKLLM или HTTP-клиент к контейнеру.

По умолчанию — native: узел сам грузит Kev-0.8B на NPU и отдаёт /system_one/ask.
HTTP-режим оставлен для совместимости (mode:=http, контейнер на server_url).
"""

import os

from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.conditions import IfCondition
from launch.substitutions import LaunchConfiguration, PythonExpression
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    mode = LaunchConfiguration('mode')
    native_condition = IfCondition(PythonExpression(["'", mode, "' == 'native'"]))
    http_condition = IfCondition(PythonExpression(["'", mode, "' == 'http'"]))

    return LaunchDescription([
        DeclareLaunchArgument(
            'mode', default_value='native',
            description='native — Kev внутри ROS 2 ноды; http — клиент контейнера'),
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

        # HTTP fallback (старый контейнер).
        DeclareLaunchArgument(
            'server_url', default_value='http://127.0.0.1:18477'),
        DeclareLaunchArgument(
            'timeout_sec', default_value='30.0'),
        DeclareLaunchArgument(
            'health_timeout_sec', default_value='3.0'),
        DeclareLaunchArgument(
            'health_period_sec', default_value='10.0'),

        Node(
            package='system_one_ros',
            executable='system_one_native',
            name='system_one',
            output='screen',
            condition=native_condition,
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
        Node(
            package='system_one_ros',
            executable='system_one_client',
            name='system_one',
            output='screen',
            condition=http_condition,
            parameters=[{
                'server_url': LaunchConfiguration('server_url'),
                'timeout_sec': ParameterValue(
                    LaunchConfiguration('timeout_sec'), value_type=float),
                'health_timeout_sec': ParameterValue(
                    LaunchConfiguration('health_timeout_sec'), value_type=float),
                'health_period_sec': ParameterValue(
                    LaunchConfiguration('health_period_sec'), value_type=float),
            }],
        ),
    ])