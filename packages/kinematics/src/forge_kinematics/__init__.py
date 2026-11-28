"""Pinocchio-backed forward and inverse kinematics for Forge."""

from .bounded_least_squares import (
    BoundedLeastSquaresConfig,
    PinocchioBoundedLeastSquaresSolver,
)
from .calibrated_frames import (
    CalibratedFrameSpec,
    invert_transform,
    load_calibrated_frames,
    matrix_to_pose,
    matrix_to_quat_xyzw,
    pose_to_matrix,
    quat_xyzw_to_matrix,
    so3_angle_rad,
)
from .cartesian import CartesianLineResult, plan_cartesian_line
from .dls import DlsConfig, PinocchioDlsSolver
from .model import KinematicGroup, KinematicsContext, RobotModel, RobotState
from .protocol import KinematicsSolver
from .request import IKRequest, StateValidator
from .robust_ik import (
    FULL_RANGE_SEED_INDEX,
    RobustIK,
    RobustIKConfig,
    RobustIKResult,
    rotation_log,
)
from .tree_buffer import KinematicTreeBuffer, StaleRobotStateError
from .types import IKOptions, IKResult, IKStatus, PoseTarget

__all__ = [
    "FULL_RANGE_SEED_INDEX",
    "BoundedLeastSquaresConfig",
    "CalibratedFrameSpec",
    "CartesianLineResult",
    "DlsConfig",
    "IKOptions",
    "IKRequest",
    "IKResult",
    "IKStatus",
    "KinematicGroup",
    "KinematicTreeBuffer",
    "KinematicsContext",
    "KinematicsSolver",
    "PinocchioBoundedLeastSquaresSolver",
    "PinocchioDlsSolver",
    "PoseTarget",
    "RobotModel",
    "RobotState",
    "RobustIK",
    "RobustIKConfig",
    "RobustIKResult",
    "StaleRobotStateError",
    "StateValidator",
    "invert_transform",
    "load_calibrated_frames",
    "matrix_to_pose",
    "matrix_to_quat_xyzw",
    "plan_cartesian_line",
    "pose_to_matrix",
    "quat_xyzw_to_matrix",
    "rotation_log",
    "so3_angle_rad",
]
