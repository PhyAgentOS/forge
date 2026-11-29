"""Bounded multi-seed inverse kinematics shared by planning and execution.

Retries are numerical searches only; no candidate is executed here. Every
accepted candidate is independently re-checked against the original request and
the original measured seed, including candidates produced from alternate seeds.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from numbers import Integral, Real
from typing import Any

import numpy as np

from ._solver_math import _skew, _so3_log
from .bounded_least_squares import (
    BoundedLeastSquaresConfig,
    PinocchioBoundedLeastSquaresSolver,
    _scipy_least_squares,
)
from .dls import DlsConfig, PinocchioDlsSolver
from .request import IKRequest
from .types import IKOptions, PoseTarget

FULL_RANGE_SEED_INDEX = 4


def _finite_float(value: object, field: str, *, allow_zero: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TypeError(f"{field} must be a real number")
    try:
        result = float(value)
    except OverflowError as exc:  # pragma: no cover
        raise ValueError(f"{field} must be finite") from exc
    if not math.isfinite(result):
        raise ValueError(f"{field} must be finite")
    if not allow_zero and result <= 0.0:
        raise ValueError(f"{field} must be greater than zero")
    if allow_zero and result < 0.0:
        raise ValueError(f"{field} must be non-negative")
    return result


def _positive_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise TypeError(f"{field} must be an integer")
    result = int(value)
    if result < 1:
        raise ValueError(f"{field} must be greater than zero")
    return result


def rotation_log(rotation: object) -> np.ndarray:
    """Return the principal SO(3) logarithm as a base-aligned rotation vector."""

    matrix = np.array(rotation, dtype=np.float64, copy=True)
    if matrix.shape != (3, 3):
        raise ValueError("rotation must have shape (3, 3)")
    if not np.all(np.isfinite(matrix)):
        raise ValueError("rotation must contain only finite values")
    return _so3_log(matrix)


def _so3_exp(rotation_vector: np.ndarray) -> np.ndarray:
    """Return the 3x3 rotation matrix of a base-aligned rotation vector (Rodrigues)."""

    angle_sq = float(rotation_vector @ rotation_vector)
    skew = _skew(rotation_vector)
    if angle_sq < 1e-12:
        c1 = 1.0 - angle_sq / 6.0
        c2 = 0.5 - angle_sq / 24.0
    else:
        angle = math.sqrt(angle_sq)
        c1 = math.sin(angle) / angle
        c2 = (1.0 - math.cos(angle)) / angle_sq
    return np.eye(3, dtype=np.float64) + c1 * skew + c2 * (skew @ skew)


@dataclass(frozen=True, slots=True)
class RobustIKConfig:
    """Tunables for :class:`RobustIK` multi-seed inverse kinematics."""

    ik_max_solution_joint_displacement: float | None = None
    ik_position_tolerance_scale: float = 0.5
    ik_position_tolerance_max_m: float = 0.002
    ik_orientation_weight: float = 0.01
    ik_damping: float = 0.1
    ik_max_attempts: int = 12
    ik_attempt_timeout_ms: int = 80
    ik_seed_perturbation_rad: float = 0.35

    def __post_init__(self) -> None:
        displacement: float | None = None
        if self.ik_max_solution_joint_displacement is not None:
            displacement = _finite_float(
                self.ik_max_solution_joint_displacement,
                "ik_max_solution_joint_displacement",
                allow_zero=False,
            )
        scale = _finite_float(
            self.ik_position_tolerance_scale, "ik_position_tolerance_scale", allow_zero=False
        )
        if scale > 1.0:
            raise ValueError("ik_position_tolerance_scale must not exceed one")
        max_m = _finite_float(
            self.ik_position_tolerance_max_m, "ik_position_tolerance_max_m", allow_zero=False
        )
        orientation_weight = _finite_float(
            self.ik_orientation_weight, "ik_orientation_weight", allow_zero=False
        )
        damping = _finite_float(self.ik_damping, "ik_damping", allow_zero=False)
        attempts = _positive_int(self.ik_max_attempts, "ik_max_attempts")
        attempt_timeout_ms = _positive_int(
            self.ik_attempt_timeout_ms, "ik_attempt_timeout_ms"
        )
        perturbation = _finite_float(
            self.ik_seed_perturbation_rad, "ik_seed_perturbation_rad"
        )
        object.__setattr__(self, "ik_max_solution_joint_displacement", displacement)
        object.__setattr__(self, "ik_position_tolerance_scale", scale)
        object.__setattr__(self, "ik_position_tolerance_max_m", max_m)
        object.__setattr__(self, "ik_orientation_weight", orientation_weight)
        object.__setattr__(self, "ik_damping", damping)
        object.__setattr__(self, "ik_max_attempts", attempts)
        object.__setattr__(self, "ik_attempt_timeout_ms", attempt_timeout_ms)
        object.__setattr__(self, "ik_seed_perturbation_rad", perturbation)


def _midpoint_seed(
    original: np.ndarray, lower: np.ndarray, upper: np.ndarray
) -> np.ndarray:
    """Compute a finite midpoint seed across bounded, semi-bounded, and continuous joints."""

    seed = original.copy()
    for index in range(len(original)):
        lo = float(lower[index])
        hi = float(upper[index])
        if math.isfinite(lo) and math.isfinite(hi):
            seed[index] = 0.5 * (lo + hi)
        elif math.isfinite(lo):
            seed[index] = max(float(original[index]), lo)
        elif math.isfinite(hi):
            seed[index] = min(float(original[index]), hi)
    return seed


@dataclass(slots=True)
class RobustIKResult:
    """Outcome of one bounded multi-seed IK search."""

    positions: np.ndarray | None
    status: str
    message: str
    diagnostics: dict[str, Any]

    @property
    def success(self) -> bool:
        return self.status == "SUCCESS"


class RobustIK:
    """Deterministic bounded IK search seeded from a measured configuration."""

    def __init__(self, group: Any, config: RobustIKConfig | None = None) -> None:
        if config is None:
            config = RobustIKConfig()
        elif not isinstance(config, RobustIKConfig):
            raise TypeError("config must be a RobustIKConfig or None")
        self.group = group
        self.config = config
        self.primary = PinocchioDlsSolver(group, DlsConfig(damping=config.ik_damping))
        self.damped = PinocchioDlsSolver(
            group, DlsConfig(damping=max(0.1, 2.0 * config.ik_damping))
        )
        self.bounded: Any = (
            PinocchioBoundedLeastSquaresSolver(
                group, BoundedLeastSquaresConfig(max_nfev=80)
            )
            if _scipy_least_squares is not None
            else self.damped
        )
        self.cached: np.ndarray | None = None

    def tolerances(
        self, position_tolerance_m: float, orientation_tolerance_rad: float
    ) -> tuple[float, float]:
        """Return the effective position and orientation acceptance tolerances."""

        config = self.config
        return (
            min(
                position_tolerance_m * config.ik_position_tolerance_scale,
                config.ik_position_tolerance_max_m,
            ),
            orientation_tolerance_rad,
        )

    def solve(
        self,
        target: object,
        measured_seed: object,
        position_tolerance: float,
        orientation_tolerance: float,
        timeout_s: float,
        validator: Callable[[np.ndarray], bool] | None = None,
    ) -> RobustIKResult:
        """Search for a validated IK solution without executing any motion."""

        began = time.monotonic()
        deadline = began + float(timeout_s)
        group, config = self.group, self.config
        target_matrix = np.array(target, dtype=np.float64, copy=True)
        if target_matrix.shape != (4, 4) or not np.all(np.isfinite(target_matrix)):
            raise ValueError("target must be a finite 4x4 homogeneous matrix")
        original = np.array(measured_seed, dtype=np.float64, copy=True)
        group.to_robot_state(original)
        lower = np.asarray(group.lower_limits, dtype=np.float64)
        upper = np.asarray(group.upper_limits, dtype=np.float64)
        if np.any(original < lower) or np.any(original > upper):
            raise ValueError("measured seed is outside configured joint limits")
        base = original.copy()
        candidates: list[tuple[str, Any, np.ndarray]] = [
            ("dls", self.primary, base),
        ]
        if (
            _scipy_least_squares is not None
            and self.bounded is not self.primary
            and self.bounded is not self.damped
        ):
            candidates.append(("bounded", self.bounded, base))
        candidates.append(("dls_damped", self.damped, base))
        if self.cached is not None:
            candidates.append(("bounded_cached", self.bounded, self.cached.copy()))
        rng = np.random.default_rng(2401)
        uniform_low = np.where(np.isfinite(lower), lower, original - np.pi)
        uniform_high = np.where(np.isfinite(upper), upper, original + np.pi)
        for index in range(config.ik_max_attempts):
            if index == 0:
                seed = _midpoint_seed(original, lower, upper)
            elif index < FULL_RANGE_SEED_INDEX:
                seed = original + rng.normal(
                    0.0, config.ik_seed_perturbation_rad, len(original)
                )
            else:
                seed = rng.uniform(uniform_low, uniform_high)
            candidates.append(
                (
                    "bounded_seed",
                    self.bounded,
                    np.clip(seed, lower, upper),
                )
            )
        attempts: list[dict[str, Any]] = []
        accepted: np.ndarray | None = None
        for name, solver, seed in candidates[: config.ik_max_attempts]:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            request = IKRequest(
                seed=seed,
                targets=[
                    PoseTarget(
                        tip_frame=group.tip_frames[0],
                        reference_frame=group.base_frame,
                        pose=target_matrix,
                        orientation_weight=config.ik_orientation_weight,
                    )
                ],
                options=IKOptions(
                    timeout_s=min(remaining, config.ik_attempt_timeout_ms / 1000.0),
                    position_tolerance_m=position_tolerance,
                    orientation_tolerance_rad=orientation_tolerance,
                    max_solution_joint_displacement=(
                        config.ik_max_solution_joint_displacement
                    ),
                    allow_approximate_solution=False,
                ),
            )
            result = solver.solve(request)
            row: dict[str, Any] = {
                "solver": name,
                "status": result.status.value,
                "iterations": result.iterations,
                "elapsed_s": result.elapsed_s,
                "position_error_m": result.raw_position_error_m,
                "orientation_error_rad": result.raw_orientation_error_rad,
                "minimum_singular_value": result.minimum_singular_value,
                "joint_limit_margin": result.minimum_joint_limit_margin,
                "message": result.message,
            }
            attempts.append(row)
            if result.solution is None:
                continue
            solution = np.asarray(result.solution, dtype=np.float64)
            forward = np.asarray(group.forward(solution), dtype=np.float64)
            position_error = float(np.linalg.norm(forward[:3, 3] - target_matrix[:3, 3]))
            orientation_error = float(
                np.linalg.norm(rotation_log(target_matrix[:3, :3] @ forward[:3, :3].T))
            )
            displacement = np.abs(group.difference(original, solution))
            good = bool(
                np.all(np.isfinite(solution))
                and np.all(solution >= group.lower_limits)
                and np.all(solution <= group.upper_limits)
                and position_error <= position_tolerance
                and orientation_error <= orientation_tolerance
            )
            if config.ik_max_solution_joint_displacement is not None:
                good = good and bool(
                    np.all(displacement <= config.ik_max_solution_joint_displacement)
                )
            row.update(
                position_error_m=position_error,
                orientation_error_rad=orientation_error,
                max_joint_displacement_rad=float(np.max(displacement)),
            )
            if good and validator is not None:
                good = bool(validator(solution))
                if not good:
                    row["message"] = "candidate rejected by path/state validator"
            if not good:
                row["status"] = "REJECTED_BY_VALIDATOR"
                continue
            accepted = solution.copy()
            self.cached = solution.copy()
            break
        elapsed = time.monotonic() - began
        if accepted is not None:
            status = "SUCCESS"
        elif time.monotonic() >= deadline:
            status = "TIMED_OUT"
        else:
            status = "NO_SOLUTION"
        message = (
            "validated IK candidate"
            if accepted is not None
            else "bounded IK search exhausted; global unreachability is not established"
        )
        diagnostics: dict[str, Any] = {
            "status": status,
            "elapsed_s": elapsed,
            "attempt_count": len(attempts),
            "position_tolerance_m": position_tolerance,
            "orientation_tolerance_rad": orientation_tolerance,
            "orientation_weight": config.ik_orientation_weight,
            "seed_rad": original.tolist(),
            "target_matrix": target_matrix.tolist(),
            "attempts": attempts,
        }
        return RobustIKResult(accepted, status, message, diagnostics)


__all__ = [
    "FULL_RANGE_SEED_INDEX",
    "RobustIK",
    "RobustIKConfig",
    "RobustIKResult",
    "rotation_log",
]
