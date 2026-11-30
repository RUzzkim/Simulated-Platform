import math
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from edge_node.config.config_manager import ConfigManager
from edge_node.fault.kinematics import DH_PARAMS, compute_pose
from edge_node.fault.recovery import RecoveryPlanner


def test_reachable_target_recovers_with_faulted_joint_locked():
    planner = RecoveryPlanner(position_tolerance=0.01, max_iterations=180)
    current = [0.1, -0.4, 0.5, 0.1, -0.2, 0.0]
    target = [0.2, -0.3, 0.4, 0.2, -0.1, 0.1]

    decision = planner.plan(current, [0.0] * 6, compute_pose(target), locked_joints=[0])

    assert decision.action == "RECOVER"
    assert decision.position_error <= planner.position_tolerance
    assert decision.target_q[0] == current[0]
    assert all(math.isfinite(value) for value in decision.target_q)


def test_unreachable_target_uses_safe_stop_target():
    planner = RecoveryPlanner(position_tolerance=0.005, max_iterations=80)
    current = [0.0, -0.4, 0.5, 0.0, -0.2, 0.0]
    unreachable_pose = [-0.8, 0.0, 0.4, 0.0, 0.0, 0.0]

    decision = planner.plan(current, [0.0] * 6, unreachable_pose, locked_joints=[0])

    assert decision.action == "STOP"
    assert decision.position_error > planner.position_tolerance
    assert decision.reason == "NO_FEASIBLE_PLAN"
    assert decision.target_q == current


def test_stop_target_brakes_using_velocity_and_holds_locked_joint():
    planner = RecoveryPlanner(max_deceleration=2.0)
    current = [0.0, -0.4, 0.5, 0.0, -0.2, 0.0]
    velocity = [0.0, 1.0, -2.0, 0.0, 0.0, 0.0]

    decision = planner.plan(current, velocity, [-0.8, 0.0, 0.4, 0.0, 0.0, 0.0], [0])

    assert decision.action == "STOP"
    assert decision.target_q[0] == current[0]
    assert decision.target_q[1] == current[1] + 0.25
    assert decision.target_q[2] == current[2] - 1.0


def test_invalid_locked_joint_index_is_rejected():
    planner = RecoveryPlanner()

    try:
        planner.plan([0.0] * 6, [0.0] * 6, [0.0] * 6, [-1])
    except ValueError as error:
        assert "locked joint" in str(error).lower()
    else:
        raise AssertionError("invalid fault joint should be rejected")


def test_recovery_search_uses_final_task_configuration_as_a_second_seed():
    planner = RecoveryPlanner(position_tolerance=0.02)
    goal = [0.8, 0.6, -0.5, 0.4, 0.3, 0.2]
    current = [0.8, 0.0, 0.0, 0.0, 0.0, 0.0]

    decision = planner.plan(
        current, [0.0] * 6, compute_pose(goal), [0], preferred_q=goal
    )

    assert decision.action == "RECOVER"
    assert decision.position_error <= planner.position_tolerance
    assert decision.target_q[0] == current[0]


def test_j0_geometric_unreachability_stops_before_numerical_search():
    planner = RecoveryPlanner()
    goal = [-0.6, 0.25, 0.45, -0.2, 0.3, -0.25]
    locked_j0 = -0.48851365
    current = [locked_j0, 0.2, -0.1, 0.3, 0.4, -0.2]
    target_pose = compute_pose(goal)

    def fail_if_search_starts(*_args, **_kwargs):
        raise AssertionError("a geometrically infeasible target should skip numerical search")

    planner._search_from_seed = fail_if_search_starts
    decision = planner.plan(
        current, [0.0] * 6, target_pose, locked_joints=[0], preferred_q=goal
    )

    assert decision.action == "STOP"
    assert decision.reason == "GEOMETRICALLY_UNREACHABLE"
    assert math.isclose(decision.position_error_lower_bound, 0.051001394, abs_tol=1e-9)
    assert decision.target_q == current


def test_j0_target_within_geometric_bound_still_uses_recovery_search():
    planner = RecoveryPlanner(max_iterations=1)
    goal = [0.35, 0.55, -0.3, 0.2, -0.15, 0.1]
    current = [goal[0], -0.4, 0.5, 0.1, -0.2, 0.0]

    decision = planner.plan(
        current, [0.0] * 6, compute_pose(goal), locked_joints=[0], preferred_q=goal
    )

    assert decision.reason != "GEOMETRICALLY_UNREACHABLE"
    assert decision.position_error_lower_bound <= 0.05


def test_j0_t2_fault_positions_are_classified_by_the_geometric_lower_bound():
    planner = RecoveryPlanner()
    goal = [-0.6, 0.25, 0.45, -0.2, 0.3, -0.25]
    target_pose = compute_pose(goal)
    lock_angles = (
        (-0.052781084, 0.243765786),
        (-0.259676353, 0.158249857),
        (-0.488513650, 0.051001394),
    )

    for locked_j0, expected_lower_bound in lock_angles:
        current = [locked_j0, 0.2, -0.1, 0.3, 0.4, -0.2]
        decision = planner.plan(
            current, [0.0] * 6, target_pose, locked_joints=[0], preferred_q=goal
        )

        assert decision.action == "STOP"
        assert decision.reason == "GEOMETRICALLY_UNREACHABLE"
        assert math.isclose(
            decision.position_error_lower_bound,
            expected_lower_bound,
            abs_tol=1e-9,
        )


@pytest.mark.parametrize(("row_index", "column_index"), [(3, 3), (3, 2)])
def test_modified_dh_geometry_disables_j0_geometric_shortcut(row_index, column_index):
    changed = [list(row) for row in DH_PARAMS]
    changed[row_index][column_index] += 1e-13
    planner = RecoveryPlanner(dh_params_override=tuple(map(tuple, changed)))
    goal = [0.4, 0.25, 0.45, -0.2, 0.3, -0.25]
    current = [goal[0], 0.2, -0.1, 0.3, 0.4, -0.2]

    decision = planner.plan(
        current, [0.0] * 6, planner.target_pose(goal), locked_joints=[0]
    )

    assert decision.position_error_lower_bound is None
    assert decision.action == "RECOVER"
    assert decision.reason != "GEOMETRICALLY_UNREACHABLE"


@pytest.fixture
def hydraulic_dh_params(tmp_path):
    config = tmp_path / "edge.yaml"
    config.write_text("robot_geometry: {preset: hydraulic_arm}\n", encoding="utf-8")
    return ConfigManager(str(config)).dh_params_override


@pytest.mark.parametrize("locked_angle", [0.0, -0.6, 0.8])
def test_hydraulic_j0_target_in_negative_side_of_slab_recovers(hydraulic_dh_params, locked_angle):
    planner = RecoveryPlanner(dh_params_override=hydraulic_dh_params)
    goal = [locked_angle, -0.24, 0.31, 0.12, -0.4, 0.14]
    current = [locked_angle, -0.4, 0.5, 0.1, -0.2, 0.0]
    target_pose = planner.target_pose(goal)
    normal_coordinate = -math.sin(locked_angle) * target_pose[0] + math.cos(locked_angle) * target_pose[1]
    assert normal_coordinate == pytest.approx(-0.1936848795)

    decision = planner.plan(
        current, [0.0] * 6, target_pose, locked_joints=[0]
    )

    assert decision.position_error_lower_bound == 0.0
    assert decision.action == "RECOVER"
    assert decision.iterations > 0
    assert decision.target_q[0] == locked_angle


def test_huge_planar_link_does_not_false_stop_an_exact_fk_target(hydraulic_dh_params):
    changed = (hydraulic_dh_params[0], (0.0, 0.0, 1e16, 0.0), *hydraulic_dh_params[2:])
    planner = RecoveryPlanner(dh_params_override=changed)
    current = [0.0, math.pi / 2, 0.0, 0.0, 0.0, 0.0]
    target_pose = planner.target_pose(current)

    decision = planner.plan(current, [0.0] * 6, target_pose, locked_joints=[0])

    assert decision.position_error == 0.0
    assert decision.action == "RECOVER"
    assert decision.position_error_lower_bound <= planner.position_tolerance


@pytest.mark.parametrize("base_offset", [0.0, 0.55])
def test_hydraulic_j0_stops_for_target_outside_shifted_slab(hydraulic_dh_params, base_offset):
    changed = ((base_offset, *hydraulic_dh_params[0][1:]), *hydraulic_dh_params[1:])
    planner = RecoveryPlanner(dh_params_override=changed)
    goal = [math.pi / 2 - base_offset, 0.0, 0.0, 0.0, 0.0, 0.0]
    current = [-base_offset, 0.0, 0.0, 0.0, 0.0, 0.0]
    target_pose = planner.target_pose(goal)
    assert target_pose[:3] == pytest.approx([0.20, 0.95, 0.18])

    decision = planner.plan(current, [0.0] * 6, target_pose, locked_joints=[0])

    assert (decision.action, decision.reason) == ("STOP", "GEOMETRICALLY_UNREACHABLE")
    assert decision.iterations == 0
    assert decision.position_error_lower_bound == pytest.approx(0.99)


def test_j0_shortcut_respects_a_wider_planner_position_tolerance():
    planner = RecoveryPlanner(position_tolerance=0.07)
    current = [0.0, 0.0, 0.0, 0.0, math.pi / 2, 0.0]
    pose = planner.target_pose(current)
    pose[1] = 0.16

    decision = planner.plan(current, [0.0] * 6, pose, locked_joints=[0])

    assert decision.position_error_lower_bound == pytest.approx(0.06)
    assert decision.action == "RECOVER"


def test_j0_shortcut_allows_roundoff_at_the_50_mm_boundary():
    planner = RecoveryPlanner(max_iterations=1)
    current = [0.0, 0.0, 0.0, 0.0, math.pi / 2, 0.0]
    pose = planner.target_pose(current)
    pose[1] = math.nextafter(0.15, math.inf)

    decision = planner.plan(current, [0.0] * 6, pose, locked_joints=[0])

    assert decision.position_error_lower_bound == pytest.approx(0.05)
    assert decision.iterations > 0


@pytest.mark.parametrize("locked_joints", [[1], [0, 1]])
def test_lock_other_than_sole_j0_does_not_use_geometric_bound(locked_joints):
    planner = RecoveryPlanner()
    goal = [0.35, 0.55, -0.3, 0.2, -0.15, 0.1]
    current = [goal[0], goal[1], -0.4, 0.1, -0.2, 0.0]

    decision = planner.plan(
        current, [0.0] * 6, compute_pose(goal), locked_joints=locked_joints, preferred_q=goal
    )

    assert decision.action == "RECOVER"
    assert decision.position_error_lower_bound is None
