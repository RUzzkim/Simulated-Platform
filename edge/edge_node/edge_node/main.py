"""边端主节点：串联 ROS 2 <-> 数据处理 <-> MQTT 全链路

数据流：
  仿真端 --joint_states/sim_state--> StateSubscriber/MQTT --> RobotSignalFilter（离群剔除+中值+EMA）
       --> StateProcessor（状态推断） --> 故障检测/容错 --> (latest_state)
  定时器(state_publish_hz) --> MqttClient.publish_state
  定时器(heartbeat)        --> MqttClient.publish_heartbeat
  云端 --command(MQTT)--> MqttClient --> Controller --> CommandPublisher --joint_command--> 仿真端
  云端 --config(MQTT)-->  MqttClient --> ConfigManager.update_runtime
"""
from __future__ import annotations

import argparse
import math
import signal
import threading
import time
import uuid
from typing import Optional

from edge_node.config.config_manager import ConfigManager
from edge_node.control.adaptive_nn_controller import AdaptiveNNController
from edge_node.control.controller import PassThroughController
from edge_node.fault.detector import CompositeFaultDetector, NoOpFaultDetector
from edge_node.fault.kinematics import compute_pose
from edge_node.fault.tolerant import FaultTolerantController
from edge_node.model.messages import (
    FAULT_JOINT_LOCKED,
    FAULT_SEVERITY_CRITICAL,
    Heartbeat,
    RobotCommand,
    RobotState,
)
from edge_node.mqtt.mqtt_client import MqttClient
from edge_node.processor.signal_filter import RobotSignalFilter
from edge_node.processor.state_processor import StateProcessor
from edge_node.utils.logger import get_logger

logger = get_logger('edge_node.main')


def main(args=None):
    parser = argparse.ArgumentParser(description='工业机械臂仿真平台 - 边端节点')
    parser.add_argument('--config', type=str, required=True, help='edge_config.yaml 路径')
    parsed, _ = parser.parse_known_args(args)

    # Windows：服务停止/自动化测试发送 CTRL_BREAK_EVENT（SIGBREAK），
    # 注册为与 Ctrl+C 相同的处理，统一走 finally 的优雅收尾
    if hasattr(signal, 'SIGBREAK'):
        signal.signal(signal.SIGBREAK, signal.default_int_handler)

    cfg = ConfigManager(parsed.config)
    sim_id = cfg.simulation_id
    robot_id = cfg.robot_id

    # ---- 实时实验 Run 上下文（契约 2.0.0 的部分 Run）----
    experiment_run_id = cfg.experiment_run_id or uuid.uuid4().hex
    experiment_started_ms = int(time.time() * 1000)
    experiment_state = {
        'run_sent': False,
        'last_fault': None,
        'last_decision': None,
        # 实时 Run 定量字段：首帧卡滞特征时刻、确认时刻、收尾末端误差
        'fault_info': None,
        'first_anomaly_ms': {},
        'final_ee_error_m': None,
        # 实时 Run 的全程峰值（随处理管线累计，退出时随 INCOMPLETE 快照上报）
        'max_joint_speed': 0.0,
        'max_joint_torque': 0.0,
        'peak_fault_joint_torque': 0.0,
    }

    def build_live_run(status: str = 'IN_PROGRESS') -> dict:
        fault_info = experiment_state['fault_info'] or {}
        return {
            'contract_version': '2.0.0',
            'run_id': experiment_run_id,
            'algorithm_version': cfg.experiment_algorithm_version,
            'started_at_ms': experiment_started_ms,
            'simulation': {
                'simulation_id': sim_id,
                'robot_id': robot_id,
                'plant': 'ros2-gazebo' if ros2_available else 'python-6r',
                'control_hz': int(round(cfg.control_rate_hz)),
                'duration_s': 8.0,
            },
            'scenario': {
                'scenario_id': cfg.experiment_scenario_id,
                'split': cfg.experiment_split,
                'seed': cfg.experiment_seed,
                'task_goal_rad': (
                    list(active_target['value']) if active_target['value']
                    else [0.0] * cfg.joint_count
                ),
                'description': '实时边端运行（部分记录，结束后状态为 INCOMPLETE）',
            },
            'fault': {
                'type': fault_info.get('type'),
                'joint_index': fault_info.get('joint_index'),
                'joint_name': fault_info.get('joint_name'),
                'injected_at_s': fault_info.get('injected_at_s'),
                'detected_at_s': fault_info.get('detected_at_s'),
                'detection_latency_ms': fault_info.get('latency_ms'),
                'confirmed': bool(fault_info),
            },
            'reachability': {
                'status': 'NOT_ASSESSED',
                'reason': None,
                'planner_position_error_m': None,
            },
            'strategy': cfg.experiment_strategy,
            'decision': {'action': None, 'reason': None, 'at_s': None},
            'task': {
                'status': status,
                'final_ee_error_m': experiment_state['final_ee_error_m'],
                'recovery_time_s': None,
                'stop_time_s': None,
                'peak_fault_joint_torque_nm': (
                    round(experiment_state['peak_fault_joint_torque'], 4)
                    if experiment_state['fault_info'] else None
                ),
                'max_joint_speed_rad_s': round(experiment_state['max_joint_speed'], 4),
                'max_joint_torque_nm': round(experiment_state['max_joint_torque'], 4),
            },
            'trace': {
                'path': f'live://{experiment_run_id}',
                'sha256': '0' * 64,
                'frame_count': 1,
                'sample_rate_hz': 100,
            },
        }

    logger.info("启动边端节点 simulation_id=%s robot_id=%s run_id=%s",
                sim_id, robot_id, experiment_run_id)

    # ---- 业务层 ----
    processor = StateProcessor(
        sim_id, robot_id,
        default_status=cfg.default_status,
        max_torque=cfg.max_torque,
    )
    # 信号预处理：MAD 离群点剔除 + 中值 + EMA（位于所有处理/检测之前）
    if cfg.signal_filter_enabled:
        signal_filter = RobotSignalFilter(
            n_joints=cfg.joint_count,
            window_size=cfg.sf_window_size,
            outlier_k=cfg.sf_outlier_k,
            alpha_position=cfg.sf_alpha_position,
            alpha_velocity=cfg.sf_alpha_velocity,
            alpha_effort=cfg.sf_alpha_effort,
            min_sigma_position=cfg.sf_min_sigma_position,
            min_sigma_velocity=cfg.sf_min_sigma_velocity,
            min_sigma_effort=cfg.sf_min_sigma_effort,
        )
        logger.info("信号滤波已启用 (window=%d k=%.1f alpha=%.2f/%.2f/%.2f)",
                    cfg.sf_window_size, cfg.sf_outlier_k,
                    cfg.sf_alpha_position, cfg.sf_alpha_velocity, cfg.sf_alpha_effort)
    else:
        signal_filter = None
        logger.info("信号滤波未启用（原始信号直通）")

    # 故障检测器：根据配置启用复合检测器或占位检测器
    if cfg.fault_detection_enabled:
        fault_detector = CompositeFaultDetector(
            n_joints=cfg.joint_count,
            window_size=cfg.fault_window_size,
            persistence=cfg.fault_persistence,
            max_velocity=cfg.fault_max_velocity,
            position_limit=cfg.fault_position_limit,
            torque_overload_threshold=cfg.fault_torque_overload_threshold,
            lock_position_threshold=cfg.fault_lock_position_threshold,
            lock_torque_threshold=cfg.fault_lock_torque_threshold,
            comm_timeout_ms=cfg.fault_comm_timeout_ms,
        )
        logger.info("故障检测已启用 (window=%d persistence=%d)",
                    cfg.fault_window_size, cfg.fault_persistence)
    else:
        fault_detector = NoOpFaultDetector()
        logger.info("故障检测未启用")

    # 容错控制器：故障发生时对控制输出做安全补偿
    if cfg.fault_tolerance_enabled:
        ftc = FaultTolerantController(
            n_joints=cfg.joint_count,
            torque_overload_scale=cfg.ft_torque_overload_scale,
            velocity_clamp=cfg.ft_velocity_clamp,
            recovery_frames=cfg.ft_recovery_frames,
            active_replanning=cfg.ft_active_replanning,
            replanning_damping=cfg.ft_replanning_damping,
            replanning_step=cfg.ft_replanning_step,
            task_recovery=cfg.ft_task_recovery,
            control_dt=cfg.control_dt,
            recovery_max_velocity=cfg.ft_recovery_max_velocity,
            recovery_max_acceleration=cfg.ft_recovery_max_acceleration,
        )
        logger.info("容错控制已启用 (torque_scale=%.2f vel_clamp=%.3f active_replan=%s task_recovery=%s)",
                    cfg.ft_torque_overload_scale, cfg.ft_velocity_clamp,
                    cfg.ft_active_replanning, cfg.ft_task_recovery)
    else:
        ftc = None
        logger.info("容错控制未启用")

    # 控制器：根据配置选择透传或自适应 NN
    control_mode = cfg.control_mode
    pass_through = PassThroughController()
    nn_controller: Optional[AdaptiveNNController] = None
    if control_mode == 'adaptive_nn':
        nn_controller = AdaptiveNNController(
            n_joints=cfg.joint_count,
            lambda_gain=cfg.lambda_gain,
            kd=cfg.kd,
            learning_rate=cfg.learning_rate,
            leakage=cfg.leakage,
            n_centers=cfg.n_centers,
            nominal_inertia=cfg.nominal_inertia,
            position_range=cfg.position_range,
            velocity_range=cfg.velocity_range,
            dt=cfg.control_dt,
        )
        logger.info("控制模式: adaptive_nn (lambda=%.1f kd=%.1f lr=%.3f centers=%d)",
                    cfg.lambda_gain, cfg.kd, cfg.learning_rate, cfg.n_centers)
    else:
        logger.info("控制模式: pass_through")

    # 共享的最新状态（状态回调写，控制循环/MQTT 定时器读）
    latest_state: dict = {'value': None}
    latest_fault: dict = {'value': None}
    # 云端最近一次位置目标（无 ROS 2 容错闭环的参考目标）；None=无活动目标
    active_target: dict = {'value': None}
    safe_command_active: dict = {'value': False}
    last_logged_recovery_decision: dict = {'value': None}
    state_lock = threading.Lock()

    def log_task_recovery_decision() -> None:
        decision = ftc.last_recovery_decision if ftc is not None else None
        if decision is None or decision is last_logged_recovery_decision['value']:
            return
        last_logged_recovery_decision['value'] = decision
        logger.warning(
            "[任务恢复] action=%s reason=%s 末端位置误差=%.4fm 几何误差下界=%s iterations=%d target=%s",
            decision.action,
            decision.reason,
            decision.position_error,
            (
                "未证明"
                if decision.position_error_lower_bound is None
                else f"{decision.position_error_lower_bound:.4f}m"
            ),
            decision.iterations,
            [round(value, 4) for value in decision.target_q],
        )

    # ---- 状态处理管线（ROS 2 joint_states 与 MQTT sim_state 共用）----
    # 实时 Run 的检测延迟：以首帧出现「该关节卡滞特征」（速度≈0 且力矩达阈值）
    # 作为可观测的注入时刻，确认时刻与首帧之差即确认延迟；仅记录首个确认的卡滞故障。
    lock_torque_threshold = getattr(fault_detector, 'lock_torque_threshold', 10.0)

    def note_fault_timing(fault, velocity, effort) -> None:
        now_ms = int(time.time() * 1000) - experiment_started_ms
        if velocity is not None and effort is not None:
            for joint, (qd, tau) in enumerate(zip(velocity, effort)):
                if qd is None or tau is None:
                    continue
                if abs(float(qd)) <= 1e-3 and abs(float(tau)) >= lock_torque_threshold:
                    experiment_state['first_anomaly_ms'].setdefault(joint, now_ms)
        if (
            fault is not None
            and fault.fault_type == FAULT_JOINT_LOCKED
            and experiment_state['fault_info'] is None
        ):
            onset_ms = experiment_state['first_anomaly_ms'].get(fault.joint_index, now_ms)
            experiment_state['fault_info'] = {
                'type': fault.fault_type,
                'joint_index': fault.joint_index,
                'joint_name': f'J{fault.joint_index}',
                'injected_at_s': round(onset_ms / 1000.0, 3),
                'detected_at_s': round(now_ms / 1000.0, 3),
                'latency_ms': round(now_ms - onset_ms, 1),
            }

    def update_peak_metrics(velocity, effort) -> None:
        """累计实时 Run 的全程峰值速度/力矩，以及确认故障后的故障关节峰值力矩。"""
        if velocity:
            speeds = [abs(float(v)) for v in velocity if v is not None]
            if speeds:
                experiment_state['max_joint_speed'] = max(
                    experiment_state['max_joint_speed'], max(speeds))
        if effort:
            torques = [abs(float(t)) for t in effort if t is not None]
            if torques:
                experiment_state['max_joint_torque'] = max(
                    experiment_state['max_joint_torque'], max(torques))
            joint = (experiment_state['fault_info'] or {}).get('joint_index')
            if joint is not None and joint < len(effort) and effort[joint] is not None:
                experiment_state['peak_fault_joint_torque'] = max(
                    experiment_state['peak_fault_joint_torque'], abs(float(effort[joint])))

    def handle_joint_state(position, velocity, effort, stamp_ns=None):
        try:
            # 信号预处理：离群点剔除 + 中值 + EMA（ROS 2 与 MQTT sim_state 共用此入口）
            if signal_filter is not None:
                position, velocity, effort, outlier_mask = signal_filter.filter(
                    position, velocity, effort)
                if any(outlier_mask):
                    joints = [str(i) for i, flagged in enumerate(outlier_mask) if flagged]
                    logger.debug("[滤波] 离群帧已剔除并保持 joints=%s 累计剔除帧=%d",
                                 ','.join(joints), signal_filter.outlier_frames)
            state = processor.from_joint_state(
                position=position,
                velocity=velocity,
                effort=effort,
                stamp_nanosec=stamp_ns,
            )
            # 故障检测：严重度为 CRITICAL 的故障强制状态置 ERROR
            fault = fault_detector.detect_event(state)
            note_fault_timing(fault, velocity, effort)
            update_peak_metrics(velocity, effort)
            if ftc is not None:
                ftc.update_fault(fault)
            if fault is not None:
                logger.warning("[故障] %s joint=%d severity=%s: %s",
                               fault.fault_type, fault.joint_index,
                               fault.severity, fault.detail)
                if fault.severity == FAULT_SEVERITY_CRITICAL:
                    state.status = 'ERROR'
                # v1.1：故障明细随 state 上云（可选 faults 数组；无故障为空数组）
                if cfg.publish_faults:
                    state.faults = [fault]
                publish_fault_event(fault)
            else:
                # 故障清除后复位去重状态，允许同关节同类型故障再次上报
                experiment_state['last_fault'] = None
            with state_lock:
                latest_state['value'] = state
                latest_fault['value'] = fault
        except Exception as e:
            logger.error("状态处理失败: %s", e)

    def handle_mqtt_state(data: dict) -> None:
        """无 ROS 2 模式：仿真端 MQTT 原始状态 → 同一处理管线"""
        handle_joint_state(
            position=data.get('jointPosition'),
            velocity=data.get('jointVelocity'),
            effort=data.get('jointTorque'),
            stamp_ns=data.get('stampNanosec'),
        )

    # ---- ROS 2 ----
    try:
        import rclpy
        from rclpy.node import Node
        from edge_node.ros2.state_subscriber import StateSubscriber
        from edge_node.ros2.command_publisher import CommandPublisher
        ros2_available = True
    except ImportError:
        ros2_available = False
        logger.warning("rclpy 不可用，将以无 ROS 2 模式运行（仅 MQTT 链路可测）")

    node = None
    command_publisher = None
    if ros2_available:
        rclpy.init(args=args)
        node = Node('edge_node')

        joint_states_topic = cfg.render_ros2_topic(cfg.get('ros2', 'joint_states_topic'))
        joint_command_topic = cfg.render_ros2_topic(cfg.get('ros2', 'joint_command_topic'))

        def on_joint_state(position, velocity, effort, stamp_ns=None):
            handle_joint_state(position, velocity, effort, stamp_ns)

        StateSubscriber(node, joint_states_topic, on_joint_state)
        command_publisher = CommandPublisher(node, joint_command_topic)
        logger.info("ROS 2 已订阅 %s，发布 %s", joint_states_topic, joint_command_topic)

    # ---- 云端指令回调 ----
    def on_command(cmd: RobotCommand):
        try:
            # 状态推断：根据指令类型更新运行状态（STOP→STOPPED，其余→RUNNING）
            processor.set_command_status(cmd.cmd_type)
            target = pass_through.command_to_target(cmd)
            # 记录活动目标（无 ROS 2 容错闭环参考）；STOP 后清空，避免对刹车中的臂下发补偿
            with state_lock:
                if cmd.cmd_type == 'STOP':
                    active_target['value'] = None
                    safe_command_active['value'] = False
                elif target is not None:
                    active_target['value'] = list(target)
                    safe_command_active['value'] = False
            if target is not None and ftc is not None:
                ftc.reset()
            if cmd.cmd_type == 'STOP':
                if nn_controller is not None:
                    nn_controller.reset()
                if ros2_available and command_publisher is not None:
                    with state_lock:
                        cur_state = latest_state['value']
                    if cur_state is not None:
                        command_publisher.publish_position(cur_state.joint_position)
                if not ros2_available:
                    mqtt_client.publish_stop_command(robot_id)
                if ftc is not None:
                    ftc.reset()
            elif nn_controller is not None:
                # 自适应 NN 模式：把云端目标设为 setpoint，由控制循环闭环跟踪
                if target is not None:
                    nn_controller.set_setpoint(target)
                    logger.info("NN setpoint 已更新 commandId=%s cmdType=%s target=%s",
                                cmd.command_id, cmd.cmd_type,
                                [round(t, 3) for t in target])
                else:
                    logger.info("收到指令 commandId=%s cmdType=%s（无位置目标）",
                                cmd.command_id, cmd.cmd_type)
            else:
                # 透传模式：直接转发到仿真端（故障时做容错补偿）
                if target is not None and command_publisher is not None:
                    if ftc is not None and ftc.requires_compensation:
                        with state_lock:
                            cur_state = latest_state['value']
                        if cur_state is not None:
                            task_goal = target if ftc.task_recovery else None
                            target = ftc.compensate(cur_state, target, task_goal=task_goal)
                            logger.info("容错补偿后目标: %s",
                                        [round(t, 3) for t in target])
                    command_publisher.publish_position(target)
                    logger.info("已转发指令到仿真端 commandId=%s cmdType=%s", cmd.command_id, cmd.cmd_type)
                else:
                    logger.info("收到指令 commandId=%s cmdType=%s（无需发布位置或无 ROS 2）",
                                cmd.command_id, cmd.cmd_type)
            mqtt_client.publish_command_ack(robot_id, cmd.command_id, cmd.cmd_type,
                                            'SUCCESS', 'accepted')
        except Exception as e:
            logger.error("处理云端指令失败 commandId=%s: %s", cmd.command_id, e)
            mqtt_client.publish_command_ack(robot_id, cmd.command_id, cmd.cmd_type,
                                            'FAILED', str(e))

    def on_config(runtime_cfg):
        cfg.update_runtime(runtime_cfg)
        logger.info("运行时配置已更新: controlMode=%s", runtime_cfg.control_mode)

    # ---- MQTT ----
    mqtt_client = MqttClient(
        broker_url=cfg.get('mqtt', 'broker_url'),
        client_id=cfg.get('mqtt', 'client_id'),
        simulation_id=sim_id,
        state_topic=cfg.render_topic(cfg.get('mqtt', 'state_topic')),
        heartbeat_topic=cfg.render_topic(cfg.get('mqtt', 'heartbeat_topic')),
        command_topic=cfg.render_topic(cfg.get('mqtt', 'command_topic')),
        config_topic=cfg.render_topic(cfg.get('mqtt', 'config_topic')),
        username=cfg.get('mqtt', 'username', default=''),
        password=cfg.get('mqtt', 'password', default=''),
        qos=int(cfg.get('mqtt', 'qos', default=1)),
        keepalive=int(cfg.get('mqtt', 'keepalive', default=60)),
        on_command=on_command,
        on_config=on_config,
        # 无 ROS 2 模式：订阅仿真端 MQTT 原始状态，走同一故障检测/容错管线
        on_state=None if ros2_available else handle_mqtt_state,
        upstream_state_topic=(
            None if ros2_available
            else cfg.render_topic(cfg.get(
                'mqtt', 'upstream_state_topic',
                default='simulation/{simulation_id}/sim_state'))
        ),
        # 双向 TLS（broker 仅开 8883，本机映射 8884）：路径相对 edge_config.yaml 解析
        ca_certs=cfg.mqtt_tls_ca_certs,
        certfile=cfg.mqtt_tls_certfile,
        keyfile=cfg.mqtt_tls_keyfile,
        tls_insecure=cfg.mqtt_tls_insecure,
        # 优雅下线 OFFLINE 心跳与遗嘱使用真实 robotId
        robot_id=robot_id,
    )
    # ---- V2 实时实验事件上报 ----
    def ensure_experiment_run() -> None:
        if experiment_state['run_sent'] or not mqtt_client.is_connected:
            return
        mqtt_client.publish_experiment_run(build_live_run())
        experiment_state['run_sent'] = True

    def experiment_stamp():
        now_ms = int(time.time() * 1000)
        return now_ms, round((now_ms - experiment_started_ms) / 1000.0, 3)

    def publish_fault_event(fault) -> None:
        if fault is None or not mqtt_client.is_connected:
            return
        key = (fault.fault_type, fault.joint_index)
        if key == experiment_state['last_fault']:
            return
        ensure_experiment_run()
        stamp_ms, sim_s = experiment_stamp()
        mqtt_client.publish_experiment_event({
            'contract_version': '2.0.0',
            'run_id': experiment_run_id,
            'event_type': 'FAULT',
            'timestamp': stamp_ms,
            'sim_time_s': sim_s,
            'fault_type': fault.fault_type,
            'joint_index': fault.joint_index,
            'action': None,
            'reason': None,
            'reachability_status': None,
            'detail': fault.detail,
        })
        experiment_state['last_fault'] = key

    def publish_decision_event() -> None:
        if ftc is None or not mqtt_client.is_connected:
            return
        decision = ftc.last_recovery_decision
        if decision is None:
            return
        key = (decision.action, decision.reason,
               tuple(round(float(x), 4) for x in (decision.target_q or [])))
        if key == experiment_state['last_decision']:
            return
        ensure_experiment_run()
        stamp_ms, sim_s = experiment_stamp()
        if decision.action == 'RECOVER':
            reachability = 'REACHABLE'
        elif decision.action == 'STOP':
            reachability = 'NO_FEASIBLE_PLAN'
        else:
            reachability = 'NOT_ASSESSED'
        mqtt_client.publish_experiment_event({
            'contract_version': '2.0.0',
            'run_id': experiment_run_id,
            'event_type': 'DECISION',
            'timestamp': stamp_ms,
            'sim_time_s': sim_s,
            'fault_type': 'JOINT_LOCKED',
            # active_faults 含全部关节键，必须过滤出真正有故障的关节（否则恒为 0）
            'joint_index': next(
                (joint for joint, faults in ftc.active_faults.items() if faults), None
            ),
            'action': decision.action,
            'reason': decision.reason,
            'reachability_status': reachability,
            'detail': f"iterations={decision.iterations}",
        })
        experiment_state['last_decision'] = key

    mqtt_client.connect()

    # ---- 心跳线程（独立线程，不依赖 ROS 2 spin）----
    def heartbeat_loop():
        interval = cfg.heartbeat_interval_sec
        while True:
            try:
                hb = Heartbeat(
                    simulation_id=sim_id,
                    robot_id=robot_id,
                    timestamp=int(time.time() * 1000),
                    status='ONLINE',
                )
                mqtt_client.publish_heartbeat(hb)
            except Exception as e:
                logger.error("心跳发布失败: %s", e)
            time.sleep(interval)

    hb_thread = threading.Thread(target=heartbeat_loop, daemon=True)
    hb_thread.start()

    # ---- 状态上传线程（按 state_publish_hz 节流）----
    def state_publish_loop():
        interval = 1.0 / max(cfg.state_publish_hz, 0.1)
        while True:
            try:
                # 通信超时检测
                timeout_fault = fault_detector.check_timeout() if hasattr(
                    fault_detector, 'check_timeout') else None
                if timeout_fault is not None:
                    if ftc is not None:
                        ftc.update_fault(timeout_fault)
                    logger.warning("[故障] %s: %s",
                                   timeout_fault.fault_type, timeout_fault.detail)
                with state_lock:
                    state: Optional[RobotState] = latest_state['value']
                if state is not None and mqtt_client.is_connected:
                    ensure_experiment_run()
                    # 通信超时在发布线程检出（非状态回调），发布前挂到本帧 faults
                    if cfg.publish_faults and timeout_fault is not None:
                        state.faults = [timeout_fault]
                    mqtt_client.publish_state(state)
            except Exception as e:
                logger.error("状态发布失败: %s", e)
            time.sleep(interval)

    state_thread = threading.Thread(target=state_publish_loop, daemon=True)
    state_thread.start()

    # ---- ROS 2 控制循环（NN 控制，或 V2 容错任务目标保持）----
    def control_loop():
        if nn_controller is None and not (ftc is not None and ftc.task_recovery):
            return
        interval = cfg.control_dt
        logger.info("自适应 NN 控制循环启动，频率=%.1fHz", cfg.control_rate_hz)
        while True:
            try:
                with state_lock:
                    state: Optional[RobotState] = latest_state['value']
                    task_goal = active_target['value']
                    task_goal = list(task_goal) if task_goal is not None else None
                if state is not None and command_publisher is not None and task_goal is not None:
                    q = state.joint_position
                    q_dot = state.joint_velocity
                    if nn_controller is not None:
                        q_target = nn_controller.compute_target_position(q, q_dot)
                    else:
                        q_target = list(task_goal)
                    # 容错补偿：故障时对目标做安全修正
                    if ftc is not None:
                        final_goal = task_goal if ftc.task_recovery else None
                        q_target = ftc.compensate(state, q_target, task_goal=final_goal)
                        log_task_recovery_decision()
                        publish_decision_event()
                    command_publisher.publish_position(q_target)
            except Exception as e:
                logger.error("控制循环失败: %s", e)
            time.sleep(interval)

    control_thread = threading.Thread(target=control_loop, daemon=True)
    control_thread.start()

    # ---- 无 ROS 2 容错执行器闭环（MQTT 安全指令线程）----
    # 故障时把 ftc 补偿目标以 MOVE_JOINT_SAFE 下发仿真端（直接伺服、不做轨迹规划）；
    # 恢复后下发 resume，仿真端重新梯形规划回云端原目标。
    if not ros2_available and cfg.safe_command_enabled and ftc is not None:
        def safe_command_loop():
            interval = 1.0 / max(cfg.state_publish_hz, 0.1)
            safe_active = False
            logger.info("容错 MQTT 闭环已启用（频率=%.1fHz）", cfg.state_publish_hz)
            while True:
                try:
                    with state_lock:
                        state: Optional[RobotState] = latest_state['value']
                        raw_target = active_target['value']
                        raw_target = list(raw_target) if raw_target is not None else None
                        new_command_received = not safe_command_active['value']
                    if state is not None and raw_target is not None:
                        if nn_controller is not None:
                            q_target = nn_controller.compute_target_position(
                                state.joint_position, state.joint_velocity)
                        else:
                            q_target = raw_target
                        if ftc.requires_compensation:
                            final_goal = raw_target if ftc.task_recovery else None
                            safe_target = ftc.compensate(
                                state, q_target, task_goal=final_goal
                            )
                            publish_decision_event()
                            mqtt_client.publish_safe_command(robot_id, target=safe_target)
                            if not safe_active:
                                logger.warning("容错激活：下发安全目标 %s",
                                               [round(t, 3) for t in safe_target])
                            safe_active = True
                            with state_lock:
                                safe_command_active['value'] = True
                        elif safe_active and not new_command_received:
                            mqtt_client.publish_safe_command(robot_id, resume=True)
                            logger.info("容错解除：通知仿真端恢复原目标轨迹 %s",
                                        [round(t, 3) for t in raw_target])
                            safe_active = False
                            with state_lock:
                                safe_command_active['value'] = False
                except Exception as e:
                    logger.error("安全指令循环失败: %s", e)
                time.sleep(interval)

        safe_thread = threading.Thread(target=safe_command_loop, daemon=True)
        safe_thread.start()

    # ---- 收尾末端误差：末帧关节位姿与最近任务目标的末端位置差（米）----
    def compute_final_ee_error() -> Optional[float]:
        with state_lock:
            state: Optional[RobotState] = latest_state['value']
            goal = active_target['value']
        if state is None or goal is None:
            return None
        try:
            pose_now = compute_pose(state.joint_position)
            pose_goal = compute_pose(list(goal))
            return round(math.dist(pose_now[:3], pose_goal[:3]), 4)
        except Exception as e:
            logger.warning("计算末端误差失败: %s", e)
            return None

    # ---- 主循环 ----
    try:
        if ros2_available and node is not None:
            rclpy.spin(node)
        else:
            # 无 ROS 2 模式：阻塞主线程，保持 MQTT 与心跳线程运行
            while True:
                time.sleep(1.0)
    except KeyboardInterrupt:
        logger.info("收到中断信号，正在退出...")
    finally:
        try:
            if mqtt_client.is_connected:
                ensure_experiment_run()
                experiment_state['final_ee_error_m'] = compute_final_ee_error()
                mqtt_client.publish_experiment_run(build_live_run('INCOMPLETE'))
        except Exception as e:
            logger.warning("收尾实验 Run 状态失败: %s", e)
        mqtt_client.disconnect()
        if ros2_available and node is not None:
            node.destroy_node()
            rclpy.shutdown()
        logger.info("边端节点已退出")


if __name__ == '__main__':
    main()
