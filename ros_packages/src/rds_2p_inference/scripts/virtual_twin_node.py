#!/usr/bin/env python3
"""ROS2 simulation node for RDS-2P robot using MuJoCo.

Uses MuJoCo callbacks for clean integration with ROS2 without threading.
This script is part of rds_2p_inference package and runs in headless mode by default.
"""

import sys
import os
import math
import time
import argparse
from etils import epath

import numpy as np
import mujoco

# mujoco_playground — внешняя зависимость в ros_packages/deps (ставится build_for_desktop.sh).
# Основной путь: PYTHONPATH уже содержит deps/ после source install/setup.bash (ament env-hook).
# Резервные пути — для запуска без окружения.
try:
    import mujoco_playground  # noqa: F401
except ImportError:
    _this_dir = os.path.dirname(os.path.realpath(__file__))
    for _parent in (
        os.path.join(_this_dir, '..', '..', '..', '..', 'deps'),  # install/rds_2p_inference/lib/rds_2p_inference/..
        os.path.join(_this_dir, '..', '..', '..', 'deps'),        # src/rds_2p_inference/scripts/..
    ):
        if os.path.isdir(os.path.join(_parent, 'mujoco_playground')):
            sys.path.insert(0, os.path.abspath(_parent))
            break
    else:
        raise ImportError(
            "mujoco_playground не найден в ros_packages/deps (вендорный subset). "
            "Проверь, что deps/mujoco_playground закоммичен, и source install/setup.bash."
        )

# Add parent directory to path for imports
sys.path.append(os.path.join(os.path.dirname(__file__), '..'))

from mujoco_playground._src.locomotion.rds2p import robot_constants
from mujoco_playground._src.locomotion.rds2p.base import get_assets

import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy, HistoryPolicy
from sensor_msgs.msg import JointState, Imu
from nav_msgs.msg import Odometry
from ftservo_ros.msg import MotorParams, MotorJointMapping
from std_srvs.srv import Trigger




_HERE = epath.Path(__file__).parent

# Try to import numba for JIT compilation
try:
    from numba import jit
    NUMBA_AVAILABLE = True
except ImportError:
    NUMBA_AVAILABLE = False
    # Fallback decorator that does nothing
    def jit(*args, **kwargs):
        def decorator(func):
            return func
        return decorator

# Performance tuning constants
SIMULATION_FREQUENCY = 250  # Hz (0.004s timestep) - physics stability
VIEWER_RENDER_RATE = 50  # Hz (smooth visuals, synced with data rate)
ROS_PUBLISH_RATE = 50  # Hz (synced with inference rate)


@jit(nopython=True)
def rotation_matrix_to_quaternion(R):
    """Convert rotation matrix to quaternion [w, x, y, z] - JIT compiled for speed."""
    trace = R[0, 0] + R[1, 1] + R[2, 2]
    
    if trace > 0:
        s = 0.5 / np.sqrt(trace + 1.0)
        w = 0.25 / s
        x = (R[2, 1] - R[1, 2]) * s
        y = (R[0, 2] - R[2, 0]) * s
        z = (R[1, 0] - R[0, 1]) * s
    elif R[0, 0] > R[1, 1] and R[0, 0] > R[2, 2]:
        s = 2.0 * np.sqrt(1.0 + R[0, 0] - R[1, 1] - R[2, 2])
        w = (R[2, 1] - R[1, 2]) / s
        x = 0.25 * s
        y = (R[0, 1] + R[1, 0]) / s
        z = (R[0, 2] + R[2, 0]) / s
    elif R[1, 1] > R[2, 2]:
        s = 2.0 * np.sqrt(1.0 + R[1, 1] - R[0, 0] - R[2, 2])
        w = (R[0, 2] - R[2, 0]) / s
        x = (R[0, 1] + R[1, 0]) / s
        y = 0.25 * s
        z = (R[1, 2] + R[2, 1]) / s
    else:
        s = 2.0 * np.sqrt(1.0 + R[2, 2] - R[0, 0] - R[1, 1])
        w = (R[1, 0] - R[0, 1]) / s
        x = (R[0, 2] + R[2, 0]) / s
        y = (R[1, 2] + R[2, 1]) / s
        z = 0.25 * s
    
    return np.array([w, x, y, z])


# Global variables for ROS2 integration
ros_node = None
sim_data_cache = {
    'imu_msg': None,
    'joint_states_msg': None,
    'odom_msg': None
        }


class VirtualTwinNode(Node):
    """ROS2 node for virtual twin simulation."""

    def __init__(self, joint_names: list):
        super().__init__('rds2p_simulation')
        
        self.joint_names = joint_names
        self._sim_model = None
        self._sim_data = None
        self.joint_commands_received = np.zeros(12, dtype=np.float32)
        # MuJoCo = физические сервы + тело. Два входа, как на реальном роботе:
        # 1) /joint_commands (политика/телеоп) → ctrl напрямую (один хоп,
        #    быстрая локальная петля — политика тренировалась на этом);
        # 2) canned-позы (canned pose) → /motors/commands → виртуальная шина
        #    (motor_controller is_sim) → /motors/states → motor_to_joint_bridge
        #    (единственная реализация кинематики) → его joint-цели → ctrl.
        # /motors/params enable=0 per-motor: серво держит последнюю применённую
        # цель и игнорирует новые (семантика motor_controller/stop_drivers).
        self._jc_time = 0.0
        self._motor_enabled = {}
        self._motor_to_joint = {}
        self._joint_to_motor = {}
        self._fk_target = np.full(len(joint_names), np.nan, dtype=np.float32)
        self._joint_index = {j: i for i, j in enumerate(joint_names)}
        self._applied = np.zeros(12, dtype=np.float32)
        self._gain0 = None
        self._bias0 = None
        self._torque_prev = None
        
        # Optimized QoS for minimal latency
        # BEST_EFFORT для IMU (высокая частота, допустима потеря данных)
        self.sensor_qos = QoSProfile(
            reliability=ReliabilityPolicy.BEST_EFFORT,
            durability=DurabilityPolicy.VOLATILE,
            history=HistoryPolicy.KEEP_LAST,
            depth=1
        )
        
        # RELIABLE для joint_states (нужно для robot_state_publisher и других узлов)
        self.joint_states_qos = QoSProfile(
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.VOLATILE,
            history=HistoryPolicy.KEEP_LAST,
            depth=1
        )
        
        self.command_qos = QoSProfile(
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.VOLATILE,
            history=HistoryPolicy.KEEP_LAST,
            depth=1
        )
        
        # Subscriber for /joint_commands
        self.joint_commands_sub = self.create_subscription(
            JointState,
            '/joint_commands',
            self.joint_commands_callback,
            self.command_qos
        )

        # Моторная шина (canned-позы из unified_action_server, в т.ч. из облака).
        self.motor_mapping_sub = self.create_subscription(
            MotorJointMapping,
            '/motors/joint_mapping',
            self.motor_mapping_callback,
            QoSProfile(
                reliability=ReliabilityPolicy.RELIABLE,
                durability=DurabilityPolicy.TRANSIENT_LOCAL,
                history=HistoryPolicy.KEEP_LAST,
                depth=1,
            ),
        )
        self.declare_parameter(
            'motor_joint_targets_topic', '/sim/motor_joint_targets')
        self.motor_joint_targets_sub = self.create_subscription(
            JointState,
            self.get_parameter('motor_joint_targets_topic').value,
            self.motor_joint_targets_callback,
            QoSProfile(
                reliability=ReliabilityPolicy.BEST_EFFORT,
                durability=DurabilityPolicy.VOLATILE,
                history=HistoryPolicy.KEEP_LAST,
                depth=1,
            ),
        )
        self.motor_params_sub = self.create_subscription(
            MotorParams,
            '/motors/params',
            self.motor_params_callback,
            QoSProfile(
                reliability=ReliabilityPolicy.RELIABLE,
                durability=DurabilityPolicy.VOLATILE,
                history=HistoryPolicy.KEEP_LAST,
                depth=5,
            ),
        )
        
        # Publishers for sensor data
        self.imu_pub = self.create_publisher(
            Imu,
            '/imu',
            self.sensor_qos
        )
        
        # Joint states с RELIABLE QoS для совместимости с robot_state_publisher
        self.joint_states_pub = self.create_publisher(
            JointState,
            '/joint_states',
            self.joint_states_qos
        )

        # Виртуальный одометр = mtf02p на железе: позиция/скорость базы из физики.
        # RELIABLE — совместимость с mtf02p_odom_node и odom_fusion_node
        # (BEST_EFFORT давал incompatible QoS и odom_fusion не получал /odom/raw).
        self.odom_pub = self.create_publisher(
            Odometry,
            '/odom/raw',
            self.joint_states_qos
        )

        # Reset-сервис для MuJoCo-сцены (Options+X с джойстика)
        self._sim_reset = None
        self._reset_srv = self.create_service(
            Trigger, '/sim/reset', self._handle_reset)

        self.get_logger().info('Simulation Node started')
        
        # Timer for publishing sensor data at control frequency
        self._publish_timer = self.create_timer(
            1.0 / ROS_PUBLISH_RATE,
            self.publish_timer_callback
        )

    def joint_commands_callback(self, msg: JointState):
        """Callback for /joint_commands messages."""
        if len(msg.position) >= 12:
            self.joint_commands_received = np.array(msg.position[:12], dtype=np.float32)
            self._jc_time = time.monotonic()

    def motor_mapping_callback(self, msg: MotorJointMapping):
        self._motor_to_joint = {
            int(b.motor_id): b.joint_name for b in msg.bindings}
        self._joint_to_motor = {
            b.joint_name: int(b.motor_id) for b in msg.bindings}

    def motor_joint_targets_callback(self, msg: JointState):
        # Joint-цели от motor_to_joint_bridge: углы уже нормализованы мостом
        # (ось/реверс/FK голеней) — берём как есть, gate по enable в compute_ctrl.
        pos = msg.position
        for i, name in enumerate(msg.name):
            j = self._joint_index.get(str(name))
            if j is None or i >= len(pos):
                continue
            self._fk_target[j] = float(pos[i])

    def motor_params_callback(self, msg: MotorParams):
        for param in msg.params:
            self._motor_enabled[int(param.motor_id)] = bool(param.enabled)

    def apply_torque_state(self, model) -> None:
        """enable=0 → серво обесточены (gain/bias-пружина = 0): сустав живой,
        тело оседает под гравитацией — ровно как stop_drivers на железе.
        enable=1 → штатные усиления возвращаются."""
        if not self.joint_names:
            return
        want = np.array([
            self._motor_enabled.get(self._joint_to_motor.get(j), True)
            if self._joint_to_motor.get(j) is not None else True
            for j in self.joint_names], dtype=bool)
        if self._gain0 is None:
            self._gain0 = model.actuator_gainprm[:, 0].copy()
            self._bias0 = model.actuator_biasprm[:, 1].copy()
            self._torque_prev = want
            return
        if self._torque_prev is not None and np.array_equal(want, self._torque_prev):
            return
        for i, enabled in enumerate(want):
            if not enabled:
                model.actuator_gainprm[i, 0] = 0.0
                model.actuator_biasprm[i, 1] = 0.0
            else:
                model.actuator_gainprm[i, 0] = self._gain0[i]
                model.actuator_biasprm[i, 1] = self._bias0[i]
        self._torque_prev = want

    def compute_ctrl(self) -> np.ndarray:
        """Приоритет: свежая joint-политика > поза с моторной шины > удержание.

        disabled-мотор держит последнюю применённую цель (torque off semantics).
        """
        out = self._applied.copy()
        joint_fresh = (time.monotonic() - self._jc_time) < 0.6
        for i, jname in enumerate(self.joint_names):
            motor_id = self._joint_to_motor.get(jname)
            enabled = True if motor_id is None else self._motor_enabled.get(motor_id, True)
            if enabled and joint_fresh:
                out[i] = self.joint_commands_received[i]
            elif enabled and not math.isnan(float(self._fk_target[i])):
                out[i] = float(self._fk_target[i])
            # !enabled → держим out[i] = _applied[i] (freeze), как снятый момент
        self._applied = out
        return out

    def publish_timer_callback(self):
        """Publish sensor data from simulation cache."""
        if sim_data_cache['imu_msg'] is not None:
            sim_data_cache['imu_msg'].header.stamp = self.get_clock().now().to_msg()
            self.imu_pub.publish(sim_data_cache['imu_msg'])
        if sim_data_cache['joint_states_msg'] is not None:
            # Обновляем временную метку joint_states (критично для robot_state_publisher!)
            sim_data_cache['joint_states_msg'].header.stamp = self.get_clock().now().to_msg()
            self.joint_states_pub.publish(sim_data_cache['joint_states_msg'])
        if sim_data_cache['odom_msg'] is not None:
            sim_data_cache['odom_msg'].header.stamp = self.get_clock().now().to_msg()
            self.odom_pub.publish(sim_data_cache['odom_msg'])

    def set_sim_ref(self, model, data):
        """Store model/data references for reset service."""
        self._sim_model = model
        self._sim_data = data

    def _handle_reset(self, request, response):
        """Reset MuJoCo simulation to keyframe 0."""
        if self._sim_model is None or self._sim_data is None:
            response.success = False
            response.message = 'model/data not yet initialized'
            return response
        mujoco.mj_resetDataKeyframe(self._sim_model, self._sim_data, 0)
        # Сбросить ctrl (мушки могут держать последний target)
        self._sim_data.ctrl[:] = 0.0
        self._sim_data.qvel[:] = 0.0
        self._jc_time = 0.0
        self._motor_enabled.clear()
        self._applied = np.zeros(12, dtype=np.float32)
        self._gain0 = None
        self._bias0 = None
        self._torque_prev = None
        self.get_logger().info('Simulation reset to keyframe 0')
        response.success = True
        response.message = 'Simulation reset to keyframe 0'
        return response


def setup_simulation():
    """Setup MuJoCo simulation model and data with control callback."""
    global ros_node
    
    # Load model and data
    model = mujoco.MjModel.from_xml_path(
        robot_constants.FEET_ONLY_FLAT_TERRAIN_XML.as_posix(),
        assets=get_assets(),
    )
    data = mujoco.MjData(model)
    mujoco.mj_resetDataKeyframe(model, data, 0)
    
    ctrl_dt = 0.02  # Control frequency
    sim_dt = 0.004  # Simulation timestep
    n_substeps = int(round(ctrl_dt / sim_dt))
    model.opt.timestep = sim_dt

    # Control callback that reads from ROS2 and writes to ROS2 cache
    def control_callback(model, data):
        global ros_node, sim_data_cache
        
        # Read joint commands from ROS2
        if ros_node is not None:
            ros_node.apply_torque_state(model)
            data.ctrl[:] = ros_node.compute_ctrl()
        
        # Extract and cache sensor data at control frequency (50 Hz)
        gyro = data.sensor("base_link_gyro").data
        imu_xmat = data.site_xmat[model.site("base_link_site").id].reshape(3, 3)
        
        # Convert rotation matrix to quaternion (JIT compiled)
        quat = rotation_matrix_to_quaternion(imu_xmat)
        
        # Compute gravity vector
        g = 9.81
        gravity_vec = imu_xmat[2, :] * g
        
        # Create IMU message
        imu_msg = Imu()
        imu_msg.header.frame_id = 'base_link'
        imu_msg.angular_velocity.x = float(gyro[0])
        imu_msg.angular_velocity.y = float(gyro[1])
        imu_msg.angular_velocity.z = float(gyro[2])
        imu_msg.orientation.w = float(quat[0])
        imu_msg.orientation.x = float(quat[1])
        imu_msg.orientation.y = float(quat[2])
        imu_msg.orientation.z = float(quat[3])
        imu_msg.linear_acceleration.x = float(gravity_vec[0])
        imu_msg.linear_acceleration.y = float(gravity_vec[1])
        imu_msg.linear_acceleration.z = float(gravity_vec[2])
        
        # Create joint states message
        joint_states_msg = JointState()
        joint_states_msg.header.frame_id = 'base_link'
        if ros_node is not None:
            joint_states_msg.name = ros_node.joint_names
        joint_states_msg.position = data.qpos[7:].tolist()  # Skip 7-DOF free joint
        joint_states_msg.velocity = data.qvel[6:].tolist()
        joint_states_msg.effort = []
        
        odom_msg = Odometry()
        odom_msg.header.frame_id = 'odom_link'
        odom_msg.child_frame_id = 'base_link'
        odom_msg.pose.pose.position.x = float(data.qpos[0])
        odom_msg.pose.pose.position.y = float(data.qpos[1])
        odom_msg.pose.pose.position.z = float(data.qpos[2])
        odom_msg.pose.pose.orientation.w = float(data.qpos[3])
        odom_msg.pose.pose.orientation.x = float(data.qpos[4])
        odom_msg.pose.pose.orientation.y = float(data.qpos[5])
        odom_msg.pose.pose.orientation.z = float(data.qpos[6])
        odom_msg.twist.twist.linear.x = float(data.qvel[0])
        odom_msg.twist.twist.linear.y = float(data.qvel[1])
        odom_msg.twist.twist.linear.z = float(data.qvel[2])

        # Update cache (ROS2 timer will publish)
        sim_data_cache['odom_msg'] = odom_msg
        sim_data_cache['imu_msg'] = imu_msg
        sim_data_cache['joint_states_msg'] = joint_states_msg
    
    mujoco.set_mjcb_control(control_callback)
    
    return model, data


def run_headless_simulation(model, data):
    """Run MuJoCo simulation in headless mode (no graphics)."""
    sim_dt = model.opt.timestep
    
    print(f"Running headless simulation at {1.0/sim_dt:.0f} Hz")
    print("Press Ctrl+C to exit.")
    
    try:
        while True:
            # Step simulation forward
            mujoco.mj_step(model, data)
            time.sleep(sim_dt)  # Real-time simulation
    except KeyboardInterrupt:
        print("\nSimulation stopped.")





def create_simulation_loader():
    """Create simulation loader callback for viewer.launch()."""
    def load_callback(model=None, data=None):
        return setup_simulation()
    return load_callback


def get_joint_names():
    """Get joint names from the robot model."""
    model = mujoco.MjModel.from_xml_path(
        robot_constants.FEET_ONLY_FLAT_TERRAIN_XML.as_posix(),
        assets=get_assets(),
    )
    
    # Get joint names from model
    joint_names = []
    for i in range(1, model.njnt):  # Start from 1 to skip freejoint
        joint_names.append(model.joint(i).name)
    
    return joint_names


def main():
    global ros_node
    
    # Parse command-line arguments
    parser = argparse.ArgumentParser(description='ROS2 MuJoCo simulation node for RDS-2P robot')
    parser.add_argument('--headless', action='store_true', default=False,
                        help='Run simulation without graphics (headless mode)')
    args, _ = parser.parse_known_args()
    
    # Initialize ROS2
    rclpy.init()
    
    node = None
    
    try:
        # Get joint names
        print("Getting joint names from model...")
        joint_names = get_joint_names()
        
        # Create ROS node
        print("Creating ROS2 simulation node...")
        node = VirtualTwinNode(joint_names)
        ros_node = node
        
        # Start ROS2 in a separate thread (non-blocking)
        print("Starting ROS2 in background thread...")
        print(f"Subscribing to: /joint_commands")
        print(f"Publishing to: /imu, /joint_states at {ROS_PUBLISH_RATE} Hz")
        
        def ros_spinner():
            rclpy.spin(node)
        
        import threading
        ros_thread = threading.Thread(target=ros_spinner, daemon=True)
        ros_thread.start()
        
        # Give ROS2 a moment to initialize
        time.sleep(0.1)

        print(f"Headless mode: {args.headless}")
        
        if args.headless:
            # Run headless simulation
            print("Starting MuJoCo simulation in headless mode...")
            model, data = setup_simulation()
            node.set_sim_ref(model, data)
            run_headless_simulation(model, data)
        else:
            import mujoco.viewer as viewer

            # Start MuJoCo simulation with viewer
            print("Starting MuJoCo simulation with viewer...")
            print("Close viewer window or press Ctrl+C to exit.")
            
            loader = create_simulation_loader()
            viewer.launch(loader=loader)
        
    except KeyboardInterrupt:
        print("\n\nCtrl+C pressed, shutting down...")
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
    finally:
        # Cleanup
        print("\nCleaning up...")
        if node:
            try:
                node.destroy_node()
            except:
                pass
        try:
            rclpy.shutdown()
        except:
            pass


if __name__ == "__main__":
    sys.exit(main())



