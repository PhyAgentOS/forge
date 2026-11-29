"""Calibrated frame specifications and SE(3) conversion helpers.

A :class:`CalibratedFrameSpec` expresses an external sensor mount on top of a
nominal URDF tree. It is deliberately free of any task, gripper or perception
semantics: it only records *where* a frame sits relative to its parent and
*whether* the nominal URDF pose must be right-multiplied by the calibration
residual.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from numbers import Real
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import numpy.typing as npt

from ._solver_math import _so3_log

try:
    import yaml as _yaml
except ImportError:  # pragma: no cover - optional when only JSON/dicts are used.
    _yaml = None

try:
    from forge_msgs import Pose as _ForgePose
except ImportError:  # pragma: no cover - standalone kinematics install without forge-msgs.
    _ForgePose = None

Matrix4 = npt.NDArray[np.float64]
Rotation3 = npt.NDArray[np.float64]
QuaternionXYZW = tuple[float, float, float, float]

_FRAME_LIST_KEYS = ("calibrated_frames", "frames")
_IDENTITY_MATRIX = np.eye(4, dtype=np.float64)


@dataclass(frozen=True, slots=True)
class _FallbackPose:
    """Minimal Pose fallback when ``forge-msgs`` is not installed alongside kinematics."""

    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    qx: float = 0.0
    qy: float = 0.0
    qz: float = 0.0
    qw: float = 1.0


def _finite_float(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TypeError(f"{field} must be a real number")
    try:
        result = float(value)
    except OverflowError as exc:  # pragma: no cover
        raise ValueError(f"{field} must be finite") from exc
    if not math.isfinite(result):
        raise ValueError(f"{field} must be finite")
    return result


def _nonempty_name(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    if not value.strip():
        raise ValueError(f"{field} must not be empty")
    return value


def _numeric_array(value: object, field: str, shape: tuple[int, ...]) -> npt.NDArray[Any]:
    try:
        array = np.array(value, dtype=np.float64, copy=True)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} must be a numeric array") from exc
    if array.shape != shape:
        raise ValueError(f"{field} must have shape {shape}")
    if not np.all(np.isfinite(array)):
        raise ValueError(f"{field} must contain only finite values")
    return array


def _as_matrix4(value: object, field: str) -> Matrix4:
    """Validate one finite, proper 4x4 homogeneous transform."""

    matrix = _numeric_array(value, field, (4, 4))
    if not np.allclose(matrix[3], np.array([0.0, 0.0, 0.0, 1.0]), rtol=0.0, atol=1e-9):
        raise ValueError(f"{field} last row must be [0, 0, 0, 1]")
    rotation = matrix[:3, :3]
    if not np.allclose(rotation.T @ rotation, np.eye(3), rtol=1e-6, atol=1e-6):
        raise ValueError(f"{field} rotation must be orthonormal")
    determinant = float(np.linalg.det(rotation))
    if not math.isclose(determinant, 1.0, rel_tol=1e-6, abs_tol=1e-6):
        raise ValueError(f"{field} rotation determinant must be 1")
    return matrix


def _rotation_copy(value: object, field: str) -> Rotation3:
    """Accept a bare 3x3 rotation or a 4x4 homogeneous transform."""

    try:
        array = np.array(value, dtype=np.float64, copy=True)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} must be a numeric rotation matrix") from exc
    if array.shape == (4, 4):
        if not np.allclose(array[3], np.array([0.0, 0.0, 0.0, 1.0]), rtol=0.0, atol=1e-6):
            raise ValueError(f"{field} last row must be [0, 0, 0, 1]")
        array = array[:3, :3]
    elif array.shape != (3, 3):
        raise ValueError(f"{field} must have shape (3, 3) or (4, 4)")
    if not np.all(np.isfinite(array)):
        raise ValueError(f"{field} must contain only finite values")
    if not np.allclose(array.T @ array, np.eye(3), rtol=1e-5, atol=1e-5) or not math.isclose(
        float(np.linalg.det(array)), 1.0, rel_tol=1e-5, abs_tol=1e-5
    ):
        raise ValueError(f"{field} must be a proper orthonormal rotation matrix")
    return array


def quat_xyzw_to_matrix(quaternion: Sequence[float]) -> Rotation3:
    """Return the 3x3 rotation matrix of an ``(qx, qy, qz, qw)`` quaternion."""

    values = _numeric_array(quaternion, "quaternion", (4,))
    norm = float(np.linalg.norm(values))
    if norm <= 1e-12:
        raise ValueError("quaternion norm is too small")
    x, y, z, w = (float(v) for v in (values / norm))
    return np.array(
        [
            [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)],
            [2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)],
            [2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)],
        ],
        dtype=np.float64,
    )


def matrix_to_quat_xyzw(matrix: object) -> QuaternionXYZW:
    """Return the ``(qx, qy, qz, qw)`` quaternion of a rotation matrix."""

    rotation = _rotation_copy(matrix, "matrix")
    trace = float(np.trace(rotation))
    if trace > 0.0:
        scale = math.sqrt(trace + 1.0) * 2.0
        qw = 0.25 * scale
        qx = float(rotation[2, 1] - rotation[1, 2]) / scale
        qy = float(rotation[0, 2] - rotation[2, 0]) / scale
        qz = float(rotation[1, 0] - rotation[0, 1]) / scale
    else:
        index = int(np.argmax(np.diag(rotation)))
        if index == 0:
            scale = math.sqrt(1.0 + float(rotation[0, 0] - rotation[1, 1] - rotation[2, 2])) * 2.0
            qw = float(rotation[2, 1] - rotation[1, 2]) / scale
            qx = 0.25 * scale
            qy = float(rotation[0, 1] + rotation[1, 0]) / scale
            qz = float(rotation[0, 2] + rotation[2, 0]) / scale
        elif index == 1:
            scale = math.sqrt(1.0 + float(rotation[1, 1] - rotation[0, 0] - rotation[2, 2])) * 2.0
            qw = float(rotation[0, 2] - rotation[2, 0]) / scale
            qx = float(rotation[0, 1] + rotation[1, 0]) / scale
            qy = 0.25 * scale
            qz = float(rotation[1, 2] + rotation[2, 1]) / scale
        else:
            scale = math.sqrt(1.0 + float(rotation[2, 2] - rotation[0, 0] - rotation[1, 1])) * 2.0
            qw = float(rotation[1, 0] - rotation[0, 1]) / scale
            qx = float(rotation[0, 2] + rotation[2, 0]) / scale
            qy = float(rotation[1, 2] + rotation[2, 1]) / scale
            qz = 0.25 * scale
    norm = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw)
    return qx / norm, qy / norm, qz / norm, qw / norm


def pose_to_matrix(pose: Any) -> Matrix4:
    """Convert a Forge ``Pose`` into a 4x4 homogeneous matrix."""

    if _ForgePose is not None:
        if not isinstance(pose, _ForgePose):
            raise TypeError("pose must be a forge_msgs.Pose")
    elif not all(hasattr(pose, attr) for attr in ("x", "y", "z", "qx", "qy", "qz", "qw")):
        raise TypeError("pose must be a forge_msgs.Pose")
    values = (pose.x, pose.y, pose.z, pose.qx, pose.qy, pose.qz, pose.qw)
    if any(not math.isfinite(float(value)) for value in values):
        raise ValueError("pose values must be finite")
    matrix = np.eye(4, dtype=np.float64)
    matrix[:3, :3] = quat_xyzw_to_matrix((pose.qx, pose.qy, pose.qz, pose.qw))
    matrix[:3, 3] = np.array([pose.x, pose.y, pose.z], dtype=np.float64)
    return matrix


def matrix_to_pose(matrix: object) -> Any:
    """Convert a 4x4 homogeneous matrix (or 3x3 rotation) into a Forge pose."""

    transform = np.array(matrix, dtype=np.float64, copy=True)
    if transform.shape == (3, 3):
        homogeneous = np.eye(4, dtype=np.float64)
        homogeneous[:3, :3] = transform
        transform = homogeneous
    elif transform.shape != (4, 4):
        raise ValueError("matrix must have shape (3, 3) or (4, 4)")
    if not np.all(np.isfinite(transform)):
        raise ValueError("matrix must contain only finite values")
    if not np.allclose(transform[3], np.array([0.0, 0.0, 0.0, 1.0]), rtol=0.0, atol=1e-6):
        raise ValueError("matrix last row must be [0, 0, 0, 1]")
    quaternion = matrix_to_quat_xyzw(transform[:3, :3])
    pose_cls = _ForgePose if _ForgePose is not None else _FallbackPose
    return pose_cls(
        x=float(transform[0, 3]),
        y=float(transform[1, 3]),
        z=float(transform[2, 3]),
        qx=quaternion[0],
        qy=quaternion[1],
        qz=quaternion[2],
        qw=quaternion[3],
    )


def so3_angle_rad(rotation_a: object, rotation_b: object) -> float:
    """Return the principal angle in ``[0, pi]`` between two rotations."""

    first = _rotation_copy(rotation_a, "rotation_a")
    second = _rotation_copy(rotation_b, "rotation_b")
    relative = first.T @ second
    return float(np.linalg.norm(_so3_log(relative)))


def invert_transform(matrix: object) -> Matrix4:
    """Return the exact inverse of a rigid 4x4 transform."""

    transform = _as_matrix4(matrix, "matrix")
    inverse = np.eye(4, dtype=np.float64)
    rotation = transform[:3, :3]
    inverse[:3, :3] = rotation.T
    inverse[:3, 3] = -rotation.T @ transform[:3, 3]
    return inverse


def _delta_pose_matrix(delta_pose: object, frame_id: str) -> Matrix4:
    if not isinstance(delta_pose, Mapping):
        raise TypeError(f"calibrated frame {frame_id!r} 'delta_pose' must be a mapping")
    translation = _numeric_array(
        delta_pose.get("xyz_m", (0.0, 0.0, 0.0)),
        f"calibrated frame {frame_id!r} delta_pose.xyz_m",
        (3,),
    )
    quaternion = _numeric_array(
        delta_pose.get("xyzw_quat", (0.0, 0.0, 0.0, 1.0)),
        f"calibrated frame {frame_id!r} delta_pose.xyzw_quat",
        (4,),
    )
    matrix = np.eye(4, dtype=np.float64)
    matrix[:3, :3] = quat_xyzw_to_matrix(quaternion)
    matrix[:3, 3] = translation
    return matrix


@dataclass(frozen=True, slots=True, eq=False)
class CalibratedFrameSpec:
    """One calibrated frame mounted on a nominal URDF tree."""

    frame_id: str
    parent_frame: str
    nominal_from_urdf: bool
    delta_matrix: Matrix4
    residual_rms_mm: float | None = None
    metadata: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        frame_id = _nonempty_name(self.frame_id, "frame_id")
        parent_frame = _nonempty_name(self.parent_frame, "parent_frame")
        if not isinstance(self.nominal_from_urdf, bool):
            raise TypeError("nominal_from_urdf must be a bool")
        matrix = _as_matrix4(self.delta_matrix, "delta_matrix")
        matrix = np.where(matrix == 0.0, 0.0, matrix)
        matrix.setflags(write=False)
        residual: float | None = None
        if self.residual_rms_mm is not None:
            residual = _finite_float(self.residual_rms_mm, "residual_rms_mm")
            if residual < 0.0:
                raise ValueError("residual_rms_mm must be non-negative")
            if residual == 0.0:
                residual = 0.0
        metadata: Mapping[str, Any] | None = None
        if self.metadata is not None:
            if not isinstance(self.metadata, Mapping):
                raise TypeError("metadata must be a mapping or None")
            metadata = MappingProxyType(dict(self.metadata))
        object.__setattr__(self, "frame_id", frame_id)
        object.__setattr__(self, "parent_frame", parent_frame)
        object.__setattr__(self, "delta_matrix", matrix)
        object.__setattr__(self, "residual_rms_mm", residual)
        object.__setattr__(self, "metadata", metadata)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CalibratedFrameSpec:
        """Build a specification from one YAML/JSON mapping."""

        if not isinstance(data, Mapping):
            raise TypeError("calibrated frame specification must be a mapping")
        frame_id = _nonempty_name(data.get("frame_id"), "frame_id")
        parent_frame = _nonempty_name(data.get("parent_frame"), "parent_frame")
        nominal_from_urdf = data.get("nominal_from_urdf", False)
        if not isinstance(nominal_from_urdf, bool):
            raise TypeError("nominal_from_urdf must be a bool")
        metadata = data.get("metadata")
        if metadata is not None and not isinstance(metadata, Mapping):
            raise TypeError("metadata must be a mapping or None")
        delta_matrix = data.get("delta_matrix")
        delta_pose = data.get("delta_pose")
        if delta_matrix is not None:
            matrix = _as_matrix4(delta_matrix, "delta_matrix")
        elif delta_pose is not None:
            matrix = _delta_pose_matrix(delta_pose, frame_id)
        else:
            matrix = _IDENTITY_MATRIX.copy()
        residual = data.get("residual_rms_mm")
        if residual is None and metadata is not None:
            residual = metadata.get("residual_rms_mm")
        return cls(
            frame_id=frame_id,
            parent_frame=parent_frame,
            nominal_from_urdf=nominal_from_urdf,
            delta_matrix=matrix,
            residual_rms_mm=residual,
            metadata=metadata,
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CalibratedFrameSpec):
            return NotImplemented
        return (
            self.frame_id == other.frame_id
            and self.parent_frame == other.parent_frame
            and self.nominal_from_urdf == other.nominal_from_urdf
            and bool(np.array_equal(self.delta_matrix, other.delta_matrix))
            and self.residual_rms_mm == other.residual_rms_mm
            and (None if self.metadata is None else dict(self.metadata))
            == (None if other.metadata is None else dict(other.metadata))
        )

    def __hash__(self) -> int:
        return hash(
            (
                self.frame_id,
                self.parent_frame,
                self.nominal_from_urdf,
                self.delta_matrix.tobytes(),
                self.residual_rms_mm,
            )
        )


def _mapping_entries(document: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    for key in _FRAME_LIST_KEYS:
        value = document.get(key)
        if value is None:
            continue
        if isinstance(value, str | bytes) or not isinstance(value, Sequence):
            raise TypeError(f"calibration document {key!r} must be a sequence of mappings")
        return list(value)
    if "frame_id" in document:
        return [document]
    keys = ", ".join(repr(key) for key in _FRAME_LIST_KEYS)
    raise ValueError(f"calibration document must contain one of {keys}")


def _file_entries(path: Path) -> list[Mapping[str, Any]]:
    try:
        text = path.expanduser().read_text(encoding="utf-8")
    except OSError as exc:
        raise OSError(f"failed to read calibration file {path}: {exc}") from exc
    document: object
    if path.suffix.lower() == ".json":
        try:
            document = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"calibration file {path} is not valid JSON: {exc}") from exc
    else:
        if _yaml is None:  # pragma: no cover
            raise ImportError(
                "pyyaml is required to read YAML calibrated frame files; pass JSON or install pyyaml"
            )
        try:
            document = _yaml.safe_load(text)
        except _yaml.YAMLError as exc:
            raise ValueError(f"calibration file {path} is not valid YAML: {exc}") from exc
    if document is None:
        raise ValueError(f"calibration file {path} is empty")
    if isinstance(document, Mapping):
        return _mapping_entries(document)
    if isinstance(document, str | bytes) or not isinstance(document, Sequence):
        raise TypeError(f"calibration file {path} must contain an object or a sequence")
    return list(document)


def load_calibrated_frames(
    source: str | Path | Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> tuple[CalibratedFrameSpec, ...]:
    """Load calibrated frames from YAML/JSON files or in-memory mappings."""

    if isinstance(source, Mapping):
        entries = _mapping_entries(source)
    elif isinstance(source, str | Path):
        entries = _file_entries(Path(source))
    elif isinstance(source, Sequence):
        entries = list(source)
    else:
        raise TypeError("source must be a path, a mapping or a sequence of mappings")
    specs: list[CalibratedFrameSpec] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise TypeError(f"calibrated frame entry #{index} must be a mapping")
        spec = CalibratedFrameSpec.from_dict(entry)
        if spec.frame_id in seen:
            raise ValueError(f"duplicate calibrated frame_id {spec.frame_id!r}")
        seen.add(spec.frame_id)
        specs.append(spec)
    return tuple(specs)


__all__ = [
    "CalibratedFrameSpec",
    "Matrix4",
    "QuaternionXYZW",
    "Rotation3",
    "invert_transform",
    "load_calibrated_frames",
    "matrix_to_pose",
    "matrix_to_quat_xyzw",
    "pose_to_matrix",
    "quat_xyzw_to_matrix",
    "so3_angle_rad",
]
