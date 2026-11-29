"""``RobustIK`` and the singular-safe Cartesian line planner."""

from __future__ import annotations

import itertools
import math
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import forge_kinematics.robust_ik as robust_ik_mod
import numpy as np
import pytest
from forge_kinematics import (
    FULL_RANGE_SEED_INDEX,
    RobotModel,
    RobustIK,
    RobustIKConfig,
    plan_cartesian_line,
    pose_to_matrix,
    so3_angle_rad,
)
from forge_msgs import Pose
from scipy.spatial.transform import Rotation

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
    assert FULL_RANGE_SEED_INDEX == 4
    assert RobustIKConfig().ik_max_attempts == 12
    assert RobustIKConfig(ik_seed_perturbation_rad=0.0).ik_seed_perturbation_rad == 0.0
    with pytest.raises(ValueError):
        RobustIKConfig(ik_position_tolerance_scale=2.0)
    with pytest.raises(ValueError):
        RobustIKConfig(ik_max_attempts=0)
    with pytest.raises(ValueError):
        RobustIKConfig(ik_damping=0.0)
    with pytest.raises(ValueError):
        RobustIKConfig(ik_max_solution_joint_displacement=-1.0)
    with pytest.raises(ValueError):
        RobustIKConfig(ik_seed_perturbation_rad=-0.01)
    with pytest.raises(TypeError):
        RobustIKConfig(ik_orientation_weight="heavy")  # type: ignore[arg-type]


def test_robust_ik_handles_continuous_joints_and_12_attempt_full_range_seeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    urdf = textwrap.dedent(
        """\
        <?xml version="1.0"?>
        <robot name="continuous_arm">
          <link name="base_link"/>
          <link name="link1"/>
          <joint name="j1" type="continuous">
            <parent link="base_link"/>
            <child link="link1"/>
            <origin xyz="0 0 0.1" rpy="0 0 0"/>
            <axis xyz="0 0 1"/>
          </joint>
          <link name="link2"/>
          <joint name="j2" type="revolute">
            <parent link="link1"/>
            <child link="link2"/>
            <origin xyz="0 0 0.1" rpy="0 0 0"/>
            <axis xyz="0 1 0"/>
            <limit lower="-1.5" upper="1.5" effort="10" velocity="2"/>
          </joint>
          <link name="link3"/>
          <joint name="j3" type="continuous">
            <parent link="link2"/>
            <child link="link3"/>
            <origin xyz="0.3 0 0" rpy="0 0 0"/>
            <axis xyz="0 1 0"/>
          </joint>
          <link name="tcp"/>
          <joint name="tcp_fixed" type="fixed">
            <parent link="link3"/>
            <child link="tcp"/>
            <origin xyz="0.2 0 0" rpy="0 0 0"/>
          </joint>
        </robot>
        """
    )
    urdf_file = tmp_path / "continuous_arm.urdf"
    urdf_file.write_text(urdf, encoding="utf-8")
    cont_model = RobotModel.from_urdf(urdf_file)
    cont_group = cont_model.create_group(
        name="cont_arm",
        joint_names=("j1", "j2", "j3"),
        base_frame="base_link",
        tip_frames=("tcp",),
    )
    assert math.isinf(float(cont_group.lower_limits[0]))
    assert math.isinf(float(cont_group.upper_limits[0]))
    assert math.isinf(float(cont_group.lower_limits[2]))
    assert math.isinf(float(cont_group.upper_limits[2]))

    cont_solver = RobustIK(cont_group)
    seed = np.array([0.4, 0.2, -0.3], dtype=np.float64)
    goal_q = np.array([-0.8, -0.35, 0.6], dtype=np.float64)
    goal_pose = cont_group.forward(goal_q)
    solved = cont_solver.solve(goal_pose, seed, 0.002, 0.05, 2.0)
    assert solved.success is True
    assert solved.positions is not None
    assert np.all(np.isfinite(solved.positions))

    unreachable = np.eye(4, dtype=np.float64)
    unreachable[:3, 3] = np.array([10.0, 10.0, 10.0], dtype=np.float64)
    fresh_solver = RobustIK(cont_group)
    exhausted = fresh_solver.solve(unreachable, seed, 0.001, 0.01, 5.0)
    assert exhausted.status == "NO_SOLUTION"
    assert exhausted.diagnostics["attempt_count"] == 12
    solvers_tried = [row["solver"] for row in exhausted.diagnostics["attempts"]]
    assert solvers_tried[:3] == ["dls", "bounded", "dls_damped"]
    assert solvers_tried[3:] == ["bounded_seed"] * 9

    # Without SciPy, self.bounded falls back to DLS; avoid duplicating (self.bounded, base).
    monkeypatch.setattr(robust_ik_mod, "_scipy_least_squares", None)
    no_scipy_solver = RobustIK(cont_group)
    no_scipy_exhausted = no_scipy_solver.solve(unreachable, seed, 0.001, 0.01, 5.0)
    assert no_scipy_exhausted.diagnostics["attempt_count"] == 12
    no_scipy_solvers = [
        row["solver"] for row in no_scipy_exhausted.diagnostics["attempts"]
    ]
    assert no_scipy_solvers[:2] == ["dls", "dls_damped"]
    assert "bounded" not in no_scipy_solvers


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


def test_plan_cartesian_line_honours_external_config_attempt_timeout(group: Any) -> None:
    observed_timeouts: list[float] = []

    class _RecordingSolver:
        def solve(self, request: Any) -> Any:
            observed_timeouts.append(float(request.options.timeout_s))
            return SimpleNamespace(solution=None)

    external_solver = SimpleNamespace(
        config=SimpleNamespace(ik_attempt_timeout_ms=17, ik_damping=0.08),
        primary=_RecordingSolver(),
    )
    # Use a real PinocchioDlsSolver subclass check bypass via monkeypatch-free spy:
    # _local_solvers wraps primary when not PinocchioDlsSolver, so subclass it to record options.
    from forge_kinematics import DlsConfig, PinocchioDlsSolver

    class _SpyDlsSolver(PinocchioDlsSolver):
        def solve(self, request: Any) -> Any:
            observed_timeouts.append(float(request.options.timeout_s))
            return super().solve(request)

    external_solver.primary = _SpyDlsSolver(group, DlsConfig(damping=0.08))
    target = lift_target(group, height_m=0.005)
    result = plan_cartesian_line(group, external_solver, SEED, target, timeout_s=2.0)
    assert result.ok is True
    assert observed_timeouts
    assert observed_timeouts[0] == pytest.approx(0.017, abs=1e-6)
