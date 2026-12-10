"""[DEPRECATED alias] → virtual_panda_backend.launch.py.

Нужен только чтобы старые деплои/systemd (`ros2 launch rds_2p panda_robot.launch.py`)
не сломались при переименовании. Дефолты совпадают с backend, форвард пустоты невозможен.
Перейдите: `ros2 launch rds_2p virtual_panda_backend.launch.py …`
"""
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, IncludeLaunchDescription
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.substitutions import FindPackageShare

# name -> default (совпадает с virtual_panda_backend.launch.py)
FORWARD = {
    "include_base": "false",
    "include_inference": "false",
    "is_sim": "false",
    "interface": "/dev/ttyS7",
    "stt": "gigaam",
    "commands_mode": "osm",
    "motion_mode": "walk",
    "include_audio_io": "false",
    "vad_enabled": "false",
    "denoise": "none",
}


def generate_launch_description():
    return LaunchDescription(
        [DeclareLaunchArgument(k, default_value=v) for k, v in FORWARD.items()]
        + [
            IncludeLaunchDescription(
                PythonLaunchDescriptionSource([PathJoinSubstitution([
                    FindPackageShare("rds_2p"), "launch",
                    "virtual_panda_backend.launch.py"])]),
                launch_arguments={
                    k: LaunchConfiguration(k) for k in FORWARD
                }.items(),
            )
        ]
    )
