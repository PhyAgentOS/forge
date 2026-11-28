"""Straight-line Cartesian interpolation with branch-jump protection.

Every waypoint is solved with the previous waypoint as the *only* seed, so a
singular configuration cannot silently flip the arm into a different IK branch:
the resulting joint step is measured and the plan aborts before any motion is
executed.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from numbers import Real
from typing import Any

import numpy as np

from .bounded_least_squares import (
    BoundedLeastSquaresConfig,
    PinocchioBoundedLeastSquaresSolver,
    _scipy_least_squares,
)
from .dls import DlsConfig, PinocchioDlsSolver
from .request import IKRequest
from .robust_ik import _so3_exp, rotation_log
from .types import IKOptions, PoseTarget

_IK_FAILED = "IK_FAILED"
_JOINT_JUMP_DETECTED = "JOINT_JUMP_DETECTED"
_LIMIT_VIOLATION = "LIMIT_VIOLATION"


@dataclass(frozen=True, slots=True)
class CartesianLineResult:
    """Outcome of :func:`plan_cartesian_line`."""

    ok: bool
    error_code: str | None
    waypoints_q: tuple[tuple[float, ...], ...]
    max_step_dq_rad: float
    failed_fraction: float | None = None


def _positive_float(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TypeError(f"{field} must be a real number")
    result = float(value)
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError(f"{field} must be finite and greater than zero")
    return result


def _target_matrix(value: object) -> np.ndarray:
    matrix = np.array(value, dtype=np.float64, copy=True)
    if matrix.shape != (4, 4):
        raise ValueError("target_pose_in_base must have shape (4, 4)")
    if not np.all(np.isfinite(matrix)):
        raise ValueError("target_pose_in_base must contain only finite values")
    if not np.allclose(matrix[3], np.array([0.0, 0.0, 0.0, 1.0]), rtol=0.0, atol=1e-9):
        raise ValueError("target_pose_in_base last row must be [0, 0, 0, 1]")
    rotation = matrix[:3, :3]
    if not np.allclose(rotation.T @ rotation, np.eye(3), rtol=1e-6, atol=1e-6):
        raise ValueError("target_pose_in_base rotation must be orthonormal")
    if not math.isclose(float(np.linalg.det(rotation)), 1.0, rel_tol=1e-6, abs_tol=1e-6):
        raise ValueError("target_pose_in_base rotation determinant must be 1")
    return matrix


def _solver_damping(config: object) -> float:
    raw_damping = getattr(config, "ik_damping", None)
    if raw_damping is None:
        return 0.1
    return _positive_float(raw_damping, "ik_damping")


def _solver_attempt_timeout_ms(config: object) -> float:
    raw_timeout_ms = getattr(config, "ik_attempt_timeout_ms", 80)
    if raw_timeout_ms is None:
        return 80.0
    return _positive_float(raw_timeout_ms, "ik_attempt_timeout_ms")


def _local_solvers(group: Any, solver: object, damping: float) -> tuple[Any, ...]:
    primary = getattr(solver, "primary", None)
    bounded = getattr(solver, "bounded", None)
    if not isinstance(primary, PinocchioDlsSolver):
        primary = PinocchioDlsSolver(group, DlsConfig(damping=damping))
    if isinstance(bounded, PinocchioBoundedLeastSquaresSolver):
        return (primary, bounded)
    if _scipy_least_squares is not None:
        return (
            primary,
            PinocchioBoundedLeastSquaresSolver(group, BoundedLeastSquaresConfig(max_nfev=80)),
        )
    damped = PinocchioDlsSolver(group, DlsConfig(damping=max(0.1, 2.0 * damping)))
    return (primary, damped)


def _failure(
    error_code: str,
    waypoints: list[tuple[float, ...]],
    observed_max_step: float,
    failed_fraction: float,
) -> CartesianLineResult:
    return CartesianLineResult(
        ok=False,
        error_code=error_code,
        waypoints_q=tuple(waypoints),
        max_step_dq_rad=observed_max_step,
        failed_fraction=min(1.0, max(0.0, failed_fraction)),
    )


def plan_cartesian_line(
    group: Any,
    solver: object,
    q_start: object,
    target_pose_in_base: object,
    *,
    step_m: float = 0.005,
    step_rad: float = 0.05,
    max_step_dq_rad: float = 0.15,
    pos_tol_m: float = 0.002,
    ori_tol_rad: float = 0.03,
    timeout_s: float = 0.5,
) -> CartesianLineResult:
    """Plan a straight Cartesian segment from ``q_start`` to ``target_pose_in_base``."""

    linear_step = _positive_float(step_m, "step_m")
    angular_step = _positive_float(step_rad, "step_rad")
    max_joint_step = _positive_float(max_step_dq_rad, "max_step_dq_rad")
    position_tolerance = _positive_float(pos_tol_m, "pos_tol_m")
    orientation_tolerance = _positive_float(ori_tol_rad, "ori_tol_rad")
    budget_s = _positive_float(timeout_s, "timeout_s")
    target = _target_matrix(target_pose_in_base)
    joint_count = len(group.joint_names)
    start = np.array(q_start, dtype=np.float64, copy=True)
    if start.shape != (joint_count,):
        raise ValueError(f"q_start must have shape ({joint_count},)")
    lower = np.asarray(group.lower_limits, dtype=np.float64)
    upper = np.asarray(group.upper_limits, dtype=np.float64)
    if not np.all(np.isfinite(start)) or np.any(start < lower) or np.any(start > upper):
        return CartesianLineResult(
            ok=False,
            error_code=_LIMIT_VIOLATION,
            waypoints_q=(),
            max_step_dq_rad=0.0,
            failed_fraction=0.0,
        )

    began = time.monotonic()
    start_pose = np.asarray(group.forward(start), dtype=np.float64)
    start_rot = start_pose[:3, :3]
    relative_rotvec = rotation_log(start_rot.T @ target[:3, :3])
    rotation_angle = float(np.linalg.norm(relative_rotvec))
    translation = target[:3, 3] - start_pose[:3, 3]
    distance = float(np.linalg.norm(translation))
    steps = max(1, math.ceil(max(distance / linear_step, rotation_angle / angular_step)))
    config = getattr(solver, "config", None)
    local_solvers = _local_solvers(group, solver, _solver_damping(config))
    attempt_timeout_s = _solver_attempt_timeout_ms(config) / 1000.0
    waypoints: list[tuple[float, ...]] = [tuple(float(value) for value in start)]
    previous = start
    observed_max_step = 0.0
    for step in range(1, steps + 1):
        elapsed = time.monotonic() - began
        failed_fraction = step / steps
        remaining = budget_s - elapsed
        if remaining <= 0.0:
            return _failure(_IK_FAILED, waypoints, observed_max_step, failed_fraction)
        alpha = step / steps
        step_target = np.eye(4, dtype=np.float64)
        step_target[:3, :3] = start_rot @ _so3_exp(alpha * relative_rotvec)
        step_target[:3, 3] = (1.0 - alpha) * start_pose[:3, 3] + alpha * target[:3, 3]
        solution: np.ndarray | None = None
        for local_solver in local_solvers:
            request = IKRequest(
                seed=previous,
                targets=[
                    PoseTarget(
                        tip_frame=group.tip_frames[0],
                        reference_frame=group.base_frame,
                        pose=step_target,
                        orientation_weight=min(1.0, position_tolerance / orientation_tolerance),
                    )
                ],
                options=IKOptions(
                    timeout_s=min(remaining, attempt_timeout_s),
                    position_tolerance_m=position_tolerance,
                    orientation_tolerance_rad=orientation_tolerance,
                    allow_approximate_solution=False,
                ),
            )
            result = local_solver.solve(request)
            if result.solution is None:
                continue
            candidate = np.asarray(result.solution, dtype=np.float64)
            forward = np.asarray(group.forward(candidate), dtype=np.float64)
            position_error = float(np.linalg.norm(forward[:3, 3] - step_target[:3, 3]))
            orientation_error = float(
                np.linalg.norm(rotation_log(step_target[:3, :3] @ forward[:3, :3].T))
            )
            if position_error <= position_tolerance and orientation_error <= orientation_tolerance:
                solution = candidate
                break
        if solution is None:
            return _failure(_IK_FAILED, waypoints, observed_max_step, failed_fraction)
        if (
            not np.all(np.isfinite(solution))
            or np.any(solution < lower)
            or np.any(solution > upper)
        ):
            return _failure(_LIMIT_VIOLATION, waypoints, observed_max_step, failed_fraction)
        delta = np.abs(np.asarray(group.difference(previous, solution), dtype=np.float64))
        step_delta = float(np.max(delta)) if delta.size else 0.0
        observed_max_step = (
            max(observed_max_step, step_delta) if math.isfinite(step_delta) else observed_max_step
        )
        if not math.isfinite(step_delta) or step_delta > max_joint_step:
            return _failure(_JOINT_JUMP_DETECTED, waypoints, observed_max_step, failed_fraction)
        waypoints.append(tuple(float(value) for value in solution))
        previous = solution
    return CartesianLineResult(
        ok=True,
        error_code=None,
        waypoints_q=tuple(waypoints),
        max_step_dq_rad=observed_max_step,
        failed_fraction=None,
    )


__all__ = ["CartesianLineResult", "plan_cartesian_line"]
