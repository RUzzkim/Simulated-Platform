"""Check the exported arm against the numerical twin's standard DH frames."""

import math
from pathlib import Path
import sys
import unittest

import numpy as np
import pytest

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
EDGE_ROOT = PACKAGE_ROOT.parents[1] / "edge" / "edge_node"
sys.path.insert(0, str(PACKAGE_ROOT))
sys.path.insert(0, str(PACKAGE_ROOT.parent / "hydraulic-arm" / "python_twin"))
sys.path.insert(0, str(EDGE_ROOT))

import hydraulic_arm_twin as twin
from edge_node.config.config_manager import ConfigManager
from edge_node.fault.kinematics import forward_kinematics
from gazebo_arm.end_effector import EndEffector, rotation
from gazebo_arm.scenarios import HOME


class DhAlignmentTest(unittest.TestCase):
    def test_urdf_pose_matches_numerical_twin(self):
        arm = EndEffector(PACKAGE_ROOT / "urdf" / "hydraulic_arm.urdf")
        poses = [[0.0] * 6, HOME]
        poses.extend([[math.pi / 4 if j == i else 0.0 for j in range(6)] for i in range(6)])
        for angles in poses:
            with self.subTest(angles=angles):
                expected_position = np.zeros(3)
                expected_orientation = np.eye(3)
                for i in range(6):
                    orientation, translation = twin._dh_frame(i, angles, twin.PARAMS)
                    expected_position += expected_orientation @ translation
                    expected_orientation = expected_orientation @ orientation
                pose = arm.pose(angles)
                np.testing.assert_allclose(pose[:3], expected_position, atol=1e-12, rtol=0)
                np.testing.assert_allclose(rotation(*pose[3:]), expected_orientation, atol=1e-12, rtol=0)


@pytest.mark.parametrize("angles", [[0.0] * 6, HOME, [0.6, -0.4, 0.7, -0.2, 1.1, -0.8]])
def test_edge_hydraulic_preset_matches_urdf_link_6(tmp_path, angles):
    config = tmp_path / "edge.yaml"
    config.write_text("robot_geometry: {preset: hydraulic_arm}\n", encoding="utf-8")
    dh_params = ConfigManager(str(config)).dh_params_override
    assert dh_params == tuple((0.0, d, a, alpha) for a, alpha, d in twin.PARAMS["dh"])

    urdf = EndEffector(PACKAGE_ROOT / "urdf" / "hydraulic_arm.urdf")
    urdf_pose = urdf.pose(angles)
    position, orientation = forward_kinematics(angles, dh_params_override=dh_params)

    np.testing.assert_allclose(position, urdf_pose[:3], atol=1e-12, rtol=0)
    np.testing.assert_allclose(orientation, rotation(*urdf_pose[3:]), atol=1e-12, rtol=0)
    if not any(angles):
        assert position == pytest.approx([0.95, -0.20, 0.18])
