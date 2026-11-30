import os
import sys

import pytest
import yaml

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from edge_node.config.config_manager import ConfigManager


def test_ros2_topic_normalizes_device_id_without_changing_mqtt_topic(monkeypatch, tmp_path):
    config = tmp_path / 'edge.yaml'
    config.write_text('{}', encoding='utf-8')
    monkeypatch.setenv('EDGE_SIMULATION_ID', 'SIM-987')
    manager = ConfigManager(str(config))

    assert manager.render_ros2_topic('/simulation/{simulation_id}/joint_states') == (
        '/simulation/SIM_987/joint_states'
    )
    assert manager.render_topic('simulation/{simulation_id}/command') == (
        'simulation/SIM-987/command'
    )


def test_task_recovery_is_disabled_by_default_and_can_be_enabled(tmp_path):
    config = tmp_path / "edge.yaml"
    config.write_text("fault_tolerance:\n  enabled: true\n  task_recovery: true\n", encoding="utf-8")

    manager = ConfigManager(str(config))

    assert manager.ft_task_recovery is True


def test_task_recovery_defaults_to_disabled():
    manager = ConfigManager()

    assert manager.ft_task_recovery is False


def test_recovery_trajectory_limits_have_safe_defaults():
    manager = ConfigManager()

    assert manager.ft_recovery_max_velocity == 1.0
    assert manager.ft_recovery_max_acceleration == 2.0


def test_recovery_trajectory_limits_are_read_from_yaml(tmp_path):
    config = tmp_path / "edge.yaml"
    config.write_text(
        "fault_tolerance:\n"
        "  recovery_max_velocity: 0.6\n"
        "  recovery_max_acceleration: 1.4\n",
        encoding="utf-8",
    )

    manager = ConfigManager(str(config))

    assert manager.ft_recovery_max_velocity == 0.6
    assert manager.ft_recovery_max_acceleration == 1.4


@pytest.mark.parametrize("settings", [{}, {"robot_geometry": {}},
                                       {"robot_geometry": {"preset": "generic"}}])
def test_generic_geometry_uses_default_kinematics(tmp_path, settings):
    config = tmp_path / "edge.yaml"
    config.write_text(yaml.safe_dump(settings), encoding="utf-8")

    assert ConfigManager(str(config)).dh_params_override is None


def test_custom_geometry_is_normalized_when_config_loads(tmp_path):
    config = tmp_path / "edge.yaml"
    custom = [[0.125, 0, 1, -0.25]] * 6
    config.write_text(yaml.safe_dump({"robot_geometry": {"dh_params": custom}}), encoding="utf-8")

    dh_params = ConfigManager(str(config)).dh_params_override

    assert dh_params == ((0.125, 0.0, 1.0, -0.25),) * 6
    assert all(type(value) is float for row in dh_params for value in row)


@pytest.mark.parametrize("geometry", [
    None, [], "hydraulic_arm", {"unknown": True}, {"preset": "unknown"}, {"preset": False},
    {"preset": "hydraulic_arm", "dh_params": [[0, 0, 0, 0]] * 6},
    {"preset": "generic", "dh_params": [[0, 0, 0, 0]] * 6},
    {"dh_params": None}, {"dh_params": [[0, 0, 0, 0]] * 5},
    {"dh_params": [[0, 0, 0]] * 6}, {"dh_params": ["0000"] * 6},
    *({"dh_params": [[value, 0, 0, 0]] + [[0, 0, 0, 0]] * 5}
      for value in (True, "0.0", float("nan"), float("inf"), 10 ** 400)),
])
def test_invalid_geometry_is_rejected_at_load(tmp_path, geometry):
    config = tmp_path / "edge.yaml"
    config.write_text(yaml.safe_dump({"robot_geometry": geometry}), encoding="utf-8")

    with pytest.raises(ValueError, match="robot_geometry"):
        ConfigManager(str(config))


def test_custom_geometry_rejects_link_lengths_that_overflow_fk(tmp_path):
    config = tmp_path / "edge.yaml"
    config.write_text(
        "robot_geometry:\n  dh_params:\n" + "    - [0, 0, 1.0e+308, 0]\n" * 6,
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="robot_geometry.dh_params"):
        ConfigManager(str(config))


@pytest.mark.parametrize("joint_count", [5, 6.0, "6", True])
def test_geometry_override_requires_six_joints(tmp_path, joint_count):
    config = tmp_path / "edge.yaml"
    config.write_text(yaml.safe_dump({
        "robot_geometry": {"preset": "hydraulic_arm"}, "ros2": {"joint_count": joint_count},
    }), encoding="utf-8")

    with pytest.raises(ValueError, match="joint_count"):
        ConfigManager(str(config))
