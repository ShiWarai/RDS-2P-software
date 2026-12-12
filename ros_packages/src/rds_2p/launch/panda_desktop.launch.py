"""[DEPRECATED alias] → virtual_panda_desktop.launch.py.

Совместимость для старых ссылок (`ros2 launch rds_2p panda_desktop.launch.py …`).
Перейдите: `ros2 launch rds_2p virtual_panda_desktop.launch.py …`
"""
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, IncludeLaunchDescription
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.substitutions import FindPackageShare

FORWARD = {
    "gui": "true",
    "headless": "false",
    "include_inference": "true",
    "include_teleop": "false",
    "include_audio": "true",
    "use_sim_time": "true",
}


def generate_launch_description():
    return LaunchDescription(
        [DeclareLaunchArgument(k, default_value=v) for k, v in FORWARD.items()]
        + [
            IncludeLaunchDescription(
                PythonLaunchDescriptionSource([PathJoinSubstitution([
                    FindPackageShare("rds_2p"), "launch",
                    "virtual_panda_desktop.launch.py"])]),
                launch_arguments={
                    k: LaunchConfiguration(k) for k in FORWARD
                }.items(),
            )
        ]
    )
