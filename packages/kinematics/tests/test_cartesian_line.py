"""``RobustIK`` and the singular-safe Cartesian line planner."""

from __future__ import annotations

import itertools
import math
from typing import Any

import numpy as np
import pytest
from forge_msgs import Pose
from scipy.spatial.transform import Rotation

from forge_kinematics import (
    RobustIK,
    RobustIKConfig,
    plan_cartesian_line,
    pose_to_matrix,
    so3_angle_rad,
)

# Measured state and reachable goal from the motion-server IK regression test.
SEED = (
    0.44497169279595433,
    1.9481539643685906,
    -1.3274799757743672,
    0.0,
    1.0374411606779494,
    2.0162741650739293,
)
TARGET = Pose(x=0.3224, y=0.1559, z=0.0964, qx=0.0, qy=1.0, qz=0.0, qw=0.0)


@pytest.fixture(scope="module")
def group(six_dof_group: Any) -> Any:
    return six_dof_group


@pytest.fixture(scope="module")
def solver(group: Any) -> RobustIK:
    return RobustIK(group)


def lift_target(group: Any, height_m: float = 0.05) -> np.ndarray:
    target = np.array(group.forward(SEED), dtype=np.float64, copy=True)
    target[:3, 3] = target[:3, 3] + np.array([0.0, 0.0, height_m])
    return target


# ------------------------------------------------------------------- RobustIK


def test_robust_ik_solves_recorded_target(group: Any, solver: RobustIK) -> None:
    target = pose_to_matrix(TARGET)
    result = solver.solve(target, SEED, 0.002, 0.15, 1.0)
    assert result.positions is not None
    assert result.status == "SUCCESS"
    assert result.success is True
    forward = group.forward(result.positions)
    assert float(np.linalg.norm(forward[:3, 3] - target[:3, 3])) <= 0.002
    assert so3_angle_rad(forward[:3, :3], target[:3, :3]) <= 0.15
    assert np.all(result.positions >= group.lower_limits)
    assert np.all(result.positions <= group.upper_limits)
    attempts = result.diagnostics["attempts"]
    assert attempts
    assert attempts[-1]["position_error_m"] <= 0.002
    assert solver.tolerances(0.01, 0.05) == (0.002, 0.05)


def test_robust_ik_rejects_invalid_seed(solver: RobustIK) -> None:
    target = pose_to_matrix(TARGET)
    invalid = np.array(SEED, dtype=np.float64)
    invalid[4] = 3.0
    with pytest.raises(ValueError):
        solver.solve(target, invalid, 0.002, 0.15, 0.5)
    with pytest.raises(ValueError):
        solver.solve(np.eye(3), SEED, 0.002, 0.15, 0.5)


def test_robust_ik_config_validation() -> None:
    assert RobustIKConfig().ik_max_attempts == 8
    with pytest.raises(ValueError):
        RobustIKConfig(ik_position_tolerance_scale=2.0)
    with pytest.raises(ValueError):
        RobustIKConfig(ik_max_attempts=0)
    with pytest.raises(ValueError):
        RobustIKConfig(ik_damping=0.0)
    with pytest.raises(ValueError):
        RobustIKConfig(ik_max_solution_joint_displacement=-1.0)
    with pytest.raises(TypeError):
        RobustIKConfig(ik_orientation_weight="heavy")  # type: ignore[arg-type]


# --------------------------------------------------------- plan_cartesian_line


def test_plan_cartesian_line_lifts_five_centimetres(group: Any, solver: RobustIK) -> None:
    target = lift_target(group)
    result = plan_cartesian_line(group, solver, SEED, target, timeout_s=2.0)
    assert result.ok is True
    assert result.error_code is None
    assert result.failed_fraction is None
    # 5 cm at a 5 mm step is 10 segments, plus the retained start waypoint.
    assert 11 <= len(result.waypoints_q) <= 12
    np.testing.assert_allclose(result.waypoints_q[0], SEED, atol=1e-12)
    assert 0.0 < result.max_step_dq_rad <= 0.15
    final = group.forward(np.array(result.waypoints_q[-1], dtype=np.float64))
    assert float(np.linalg.norm(final[:3, 3] - target[:3, 3])) <= 0.002
    assert so3_angle_rad(final[:3, :3], target[:3, :3]) <= 0.03
    for previous, current in itertools.pairwise(result.waypoints_q):
        delta = np.abs(group.difference(previous, current))
        assert float(np.max(delta)) <= 0.15 + 1e-12


def test_plan_cartesian_line_is_robust_to_low_orientation_weight(group: Any) -> None:
    """A legacy 0.01 orientation weight must not twist joint4/joint6 by ~0.17 rad."""

    weak = RobustIK(group, RobustIKConfig(ik_orientation_weight=0.01))
    target = lift_target(group)
    result = plan_cartesian_line(group, weak, SEED, target, timeout_s=2.0)
    assert result.ok is True
    assert result.error_code is None
    # The planner floors the orientation weight at 0.5 and bounds the solver displacement
    # by max_step_dq_rad, so every accepted waypoint stays well inside the jump guard.
    assert result.max_step_dq_rad < 0.10
    final = group.forward(np.array(result.waypoints_q[-1], dtype=np.float64))
    assert float(np.linalg.norm(final[:3, 3] - target[:3, 3])) <= 0.002
    assert so3_angle_rad(final[:3, :3], target[:3, :3]) <= 0.03


def test_plan_cartesian_line_interpolates_orientation(group: Any, solver: RobustIK) -> None:
    start = np.array(group.forward(SEED), dtype=np.float64, copy=True)
    target = np.array(start, copy=True)
    target[:3, 3] = start[:3, 3] + np.array([0.0, 0.0, 0.01])
    tilt = Rotation.from_rotvec(np.array([math.radians(10.0), 0.0, 0.0])).as_matrix()
    target[:3, :3] = tilt @ start[:3, :3]
    result = plan_cartesian_line(group, solver, SEED, target, timeout_s=2.0)
    assert result.ok is True
    final = group.forward(np.array(result.waypoints_q[-1], dtype=np.float64))
    assert float(np.linalg.norm(final[:3, 3] - target[:3, 3])) <= 0.002
    assert so3_angle_rad(final[:3, :3], target[:3, :3]) <= 0.03
    assert len(result.waypoints_q) >= 3


def test_plan_cartesian_line_detects_joint_jump(group: Any, solver: RobustIK) -> None:
    target = lift_target(group)
    result = plan_cartesian_line(
        group, solver, SEED, target, max_step_dq_rad=1e-9, timeout_s=2.0
    )
    assert result.ok is False
    assert result.error_code == "JOINT_JUMP_DETECTED"
    assert result.failed_fraction is not None
    assert 0.0 < result.failed_fraction <= 0.2
    # The reported maximum is the step that tripped the guard, not the running maximum
    # of the accepted waypoints (0.0 while the very first segment is being rejected).
    assert result.max_step_dq_rad > 1e-9
    # No physical motion is reported before the jump is rejected.
    assert len(result.waypoints_q) == 1
    np.testing.assert_allclose(result.waypoints_q[0], SEED, atol=1e-12)


def test_plan_cartesian_line_rejects_invalid_start(group: Any, solver: RobustIK) -> None:
    target = lift_target(group)
    out_of_limits = list(SEED)
    out_of_limits[1] = 99.0
    result = plan_cartesian_line(group, solver, out_of_limits, target)
    assert result.ok is False
    assert result.error_code == "LIMIT_VIOLATION"
    assert result.failed_fraction == 0.0
    assert result.waypoints_q == ()
    assert result.max_step_dq_rad == 0.0

    not_finite = list(SEED)
    not_finite[0] = float("nan")
    result = plan_cartesian_line(group, solver, not_finite, target)
    assert result.ok is False
    assert result.error_code == "LIMIT_VIOLATION"
    assert result.failed_fraction == 0.0

    with pytest.raises(ValueError):
        plan_cartesian_line(group, solver, [0.0, 0.0], target)


def test_plan_cartesian_line_reports_ik_failure(group: Any, solver: RobustIK) -> None:
    target = lift_target(group)
    target[:3, 3] = target[:3, 3] + np.array([5.0, 0.0, 0.0])
    result = plan_cartesian_line(group, solver, SEED, target, timeout_s=0.15)
    assert result.ok is False
    assert result.error_code == "IK_FAILED"
    assert result.failed_fraction is not None
    assert 0.0 <= result.failed_fraction <= 1.0
    assert result.waypoints_q


def test_plan_cartesian_line_honours_timeout(group: Any, solver: RobustIK) -> None:
    target = lift_target(group)
    result = plan_cartesian_line(group, solver, SEED, target, timeout_s=1e-9)
    assert result.ok is False
    assert result.error_code == "IK_FAILED"
    assert result.failed_fraction is not None
    assert 0.0 < result.failed_fraction <= 0.2
    assert len(result.waypoints_q) == 1


def test_plan_cartesian_line_validates_arguments(group: Any, solver: RobustIK) -> None:
    target = lift_target(group)
    with pytest.raises(ValueError):
        plan_cartesian_line(group, solver, SEED, target, step_m=0.0)
    with pytest.raises(ValueError):
        plan_cartesian_line(group, solver, SEED, target, max_step_dq_rad=-1.0)
    with pytest.raises(ValueError):
        plan_cartesian_line(group, solver, SEED, np.eye(3))
