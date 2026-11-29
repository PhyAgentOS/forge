"""Shared-memory 3D observation ring with an optimistic lock-free seqlock.

Control-plane messages only carry a small :class:`ObservationHandle`; the point
cloud itself lives in a fixed-size ``/dev/shm`` ring of Arrow IPC record
batches. The writer uses the classic seqlock protocol (odd sequence while
writing, even sequence when committed). Python :meth:`ShmObservationRing.read`
copies the slot bytes, re-validates the seqlock header before decoding, and
materializes standalone owned NumPy arrays rather than zero-copy shared-memory
views, so a torn frame or a wrapped-around slot can never be decoded or returned
as valid data.
"""

from __future__ import annotations

import contextlib
import math
import struct
import time
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from multiprocessing import resource_tracker
from multiprocessing.shared_memory import SharedMemory
from numbers import Integral, Real
from typing import Any, Self

import numpy as np
import pyarrow as pa

_HEADER = struct.Struct("<QQQII32x")
_HEADER_SIZE = _HEADER.size
_CRC_OFFSET = 28
_UINT32_MASK = 0xFFFF_FFFF
_MIN_SLOT_BYTES = _HEADER_SIZE + 64
_DEFAULT_SLOT_BYTES = 4 * 1024 * 1024
# Control-plane credentials travel inside Gateway ToolMessages, which are capped at a
# few hundred bytes. Metric fields are therefore published at 0.1 mm precision: float32
# extrema otherwise print ~20 decimal digits in JSON and blow the budget.
_METRIC_DECIMALS = 4

_XYZ_COLUMN = "xyz_m"
_RGB_COLUMN = "rgb_u8"
_NORMAL_COLUMN = "normal_xyz"
_LABEL_COLUMN = "label_mask"

#: Shared-memory names *this process* created. ``resource_tracker`` keeps one registration
#: per name, so a second attach never adds another: unregistering a name this process owns
#: would steal the owner's exit-hook registration, and the owner's own ``SharedMemory.unlink``
#: then sends a second ``UNREGISTER`` that the tracker cannot match.
_OWNED_SEGMENTS: set[str] = set()


class ObservationEvictedError(RuntimeError):
    """The referenced ring slot was overwritten, torn, or never committed."""

    retryable = True


def _nonempty(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    if not value.strip():
        raise ValueError(f"{field} must not be empty")
    return value


def _as_int(value: object, field: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise TypeError(f"{field} must be an integer")
    result = int(value)
    if result < minimum:
        raise ValueError(f"{field} must be at least {minimum}")
    return result


def _finite_float(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TypeError(f"{field} must be a real number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{field} must be finite")
    return result


def _triple(value: object, field: str) -> tuple[float, float, float]:
    try:
        array = np.array(value, dtype=np.float64, copy=True)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} must be a numeric 3-vector") from exc
    if array.shape != (3,):
        raise ValueError(f"{field} must have shape (3,)")
    if not np.all(np.isfinite(array)):
        raise ValueError(f"{field} must contain only finite values")
    return float(array[0]), float(array[1]), float(array[2])


def _metric(value: object, field: str) -> float:
    """Validate and quantize one metric value to ``0.1 mm`` without signed zero.

    Rounding is monotonic, so equal-valued bounds keep their ordering, and ``-0.0`` is
    collapsed onto ``0.0`` so the wire payload never contains the longer ``-0.0`` form.
    """

    rounded = round(_finite_float(value, field), _METRIC_DECIMALS)
    return 0.0 if rounded == 0.0 else rounded


def _metric_triple(value: object, field: str) -> tuple[float, float, float]:
    first, second, third = _triple(value, field)
    return _metric(first, field), _metric(second, field), _metric(third, field)


def _points(
    value: object,
    field: str,
    dtype: Any,
    *,
    count: int | None = None,
    finite: bool = True,
) -> np.ndarray:
    array = np.array(value, dtype=dtype, order="C", copy=True)
    if array.ndim != 2 or array.shape[1] != 3:
        raise ValueError(f"{field} must have shape (N, 3)")
    if count is not None and array.shape[0] != count:
        raise ValueError(f"{field} must have the same length as xyz_m")
    if finite and not np.all(np.isfinite(array)):
        raise ValueError(f"{field} must contain only finite values")
    return array


def _labels(value: object, count: int) -> np.ndarray:
    array = np.array(value, dtype=np.uint8, order="C", copy=True)
    if array.ndim != 1 or array.shape[0] != count:
        raise ValueError("label_mask must have shape (N,)")
    return array


@dataclass(frozen=True, slots=True)
class ObservationHandle:
    """Lightweight control-plane credential for one shared-memory observation.

    Metric fields are quantized to ``0.1 mm`` so the compact JSON form of a standard
    handle stays far below the ``< 250 Bytes`` control-plane budget; every construction
    path (direct, :meth:`from_dict`, and ring writes) is normalized identically.
    """

    shm_name: str
    slot_index: int
    epoch_id: int
    frame_id: str
    captured_mono_ns: int
    point_count: int
    aabb_min_m: tuple[float, float, float]
    aabb_max_m: tuple[float, float, float]
    support_plane_z_m: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "shm_name", _nonempty(self.shm_name, "shm_name"))
        object.__setattr__(self, "frame_id", _nonempty(self.frame_id, "frame_id"))
        object.__setattr__(self, "slot_index", _as_int(self.slot_index, "slot_index"))
        object.__setattr__(self, "epoch_id", _as_int(self.epoch_id, "epoch_id", minimum=1))
        object.__setattr__(
            self, "captured_mono_ns", _as_int(self.captured_mono_ns, "captured_mono_ns")
        )
        object.__setattr__(self, "point_count", _as_int(self.point_count, "point_count"))
        aabb_min = _metric_triple(self.aabb_min_m, "aabb_min_m")
        aabb_max = _metric_triple(self.aabb_max_m, "aabb_max_m")
        if any(low > high for low, high in zip(aabb_min, aabb_max, strict=True)):
            raise ValueError("aabb_min_m must not exceed aabb_max_m")
        object.__setattr__(self, "aabb_min_m", aabb_min)
        object.__setattr__(self, "aabb_max_m", aabb_max)
        if self.support_plane_z_m is not None:
            object.__setattr__(
                self,
                "support_plane_z_m",
                _metric(self.support_plane_z_m, "support_plane_z_m"),
            )

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-ready control-plane credential."""

        return {
            "shm_name": self.shm_name,
            "slot_index": self.slot_index,
            "epoch_id": self.epoch_id,
            "frame_id": self.frame_id,
            "captured_mono_ns": self.captured_mono_ns,
            "point_count": self.point_count,
            "aabb_min_m": list(self.aabb_min_m),
            "aabb_max_m": list(self.aabb_max_m),
            "support_plane_z_m": self.support_plane_z_m,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ObservationHandle:
        """Rebuild a credential received over a Gateway ``ToolMessage``."""

        if not isinstance(data, Mapping):
            raise TypeError("observation handle must be a mapping")
        return cls(
            shm_name=data.get("shm_name"),
            slot_index=data.get("slot_index"),
            epoch_id=data.get("epoch_id"),
            frame_id=data.get("frame_id"),
            captured_mono_ns=data.get("captured_mono_ns"),
            point_count=data.get("point_count"),
            aabb_min_m=data.get("aabb_min_m"),
            aabb_max_m=data.get("aabb_max_m"),
            support_plane_z_m=data.get("support_plane_z_m"),
        )


@dataclass(frozen=True, slots=True, eq=False)
class ObservationData:
    """Decoded 3D observation with standalone, exclusively owned numpy buffers."""

    xyz_m: np.ndarray
    rgb_u8: np.ndarray | None = None
    normal_xyz: np.ndarray | None = None
    label_mask: np.ndarray | None = None

    def __post_init__(self) -> None:
        points = _points(self.xyz_m, "xyz_m", np.float32)
        count = int(points.shape[0])
        rgb = (
            None
            if self.rgb_u8 is None
            else _points(self.rgb_u8, "rgb_u8", np.uint8, count=count, finite=False)
        )
        normal = (
            None
            if self.normal_xyz is None
            else _points(self.normal_xyz, "normal_xyz", np.float32, count=count)
        )
        labels = None if self.label_mask is None else _labels(self.label_mask, count)
        object.__setattr__(self, "xyz_m", points)
        object.__setattr__(self, "rgb_u8", rgb)
        object.__setattr__(self, "normal_xyz", normal)
        object.__setattr__(self, "label_mask", labels)

    def __len__(self) -> int:
        return int(self.xyz_m.shape[0])

    @property
    def point_count(self) -> int:
        return int(self.xyz_m.shape[0])


def _fixed_list(array: np.ndarray, value_type: pa.DataType) -> pa.Array:
    flat = np.ascontiguousarray(array).reshape(-1)
    values = pa.array(flat, type=value_type)
    return pa.FixedSizeListArray.from_arrays(values, 3)


def _encode(observation: ObservationData) -> bytes:
    fields = [pa.field(_XYZ_COLUMN, pa.list_(pa.float32(), 3), nullable=False)]
    columns = [_fixed_list(observation.xyz_m, pa.float32())]
    if observation.rgb_u8 is not None:
        fields.append(pa.field(_RGB_COLUMN, pa.list_(pa.uint8(), 3), nullable=False))
        columns.append(_fixed_list(observation.rgb_u8, pa.uint8()))
    if observation.normal_xyz is not None:
        fields.append(pa.field(_NORMAL_COLUMN, pa.list_(pa.float32(), 3), nullable=False))
        columns.append(_fixed_list(observation.normal_xyz, pa.float32()))
    if observation.label_mask is not None:
        fields.append(pa.field(_LABEL_COLUMN, pa.uint8(), nullable=False))
        columns.append(pa.array(observation.label_mask, type=pa.uint8()))
    schema = pa.schema(fields)
    batch = pa.RecordBatch.from_arrays(columns, schema=schema)
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, schema) as writer:
        writer.write_batch(batch)
    return sink.getvalue().to_pybytes()


def _owned(values: Any, dtype: Any) -> np.ndarray:
    return np.array(values, dtype=dtype, order="C", copy=True)


def _decode_points(table: pa.Table, column_name: str, dtype: Any) -> np.ndarray:
    column = table.column(column_name).combine_chunks()
    values = column.flatten().to_numpy(zero_copy_only=False)
    return _owned(values, dtype).reshape(-1, 3)


def _decode(payload: bytes) -> ObservationData:
    try:
        table = pa.ipc.open_stream(pa.py_buffer(payload)).read_all()
    except (ValueError, TypeError, OSError) as exc:
        raise ObservationEvictedError(
            f"shared-memory payload is not a readable Arrow IPC stream: {exc}"
        ) from exc
    names = set(table.schema.names)
    if _XYZ_COLUMN not in names:
        raise ObservationEvictedError("shared-memory payload has no xyz_m column")
    xyz = _decode_points(table, _XYZ_COLUMN, np.float32)
    rgb = _decode_points(table, _RGB_COLUMN, np.uint8) if _RGB_COLUMN in names else None
    normal = (
        _decode_points(table, _NORMAL_COLUMN, np.float32)
        if _NORMAL_COLUMN in names
        else None
    )
    labels = None
    if _LABEL_COLUMN in names:
        column = table.column(_LABEL_COLUMN).combine_chunks()
        labels = _owned(column.to_numpy(zero_copy_only=False), np.uint8).reshape(-1)
    return ObservationData(xyz_m=xyz, rgb_u8=rgb, normal_xyz=normal, label_mask=labels)


def _bounds(points: np.ndarray) -> tuple[tuple[float, float, float], ...]:
    if points.shape[0] == 0:
        zero = (0.0, 0.0, 0.0)
        return zero, zero
    minimum = points.min(axis=0)
    maximum = points.max(axis=0)
    return (
        (float(minimum[0]), float(minimum[1]), float(minimum[2])),
        (float(maximum[0]), float(maximum[1]), float(maximum[2])),
    )


class ShmObservationRing:
    """Fixed-size ``/dev/shm`` ring of Arrow IPC 3D observation slots."""

    def __init__(
        self,
        shm_name: str,
        *,
        slot_count: int = 16,
        slot_bytes: int = _DEFAULT_SLOT_BYTES,
        create: bool = True,
    ) -> None:
        name = _nonempty(shm_name, "shm_name")
        if "/" in name:
            raise ValueError("shm_name must not contain '/'")
        self._slot_count = _as_int(slot_count, "slot_count", minimum=1)
        self._slot_bytes = _as_int(slot_bytes, "slot_bytes", minimum=_MIN_SLOT_BYTES)
        self._slot_capacity = self._slot_bytes - _HEADER_SIZE
        requested = self._slot_count * self._slot_bytes
        # A reader attaches to a segment somebody else owns. The attach still registers that
        # name with ``multiprocessing.resource_tracker``, whose exit hook unlinks every
        # registration it is still holding: a short-lived reader (for example a downstream
        # consumer attaching with ``create=False``) would therefore delete the running writer's
        # ring and print ``There appear to be 1 leaked shared_memory objects`` at shutdown.
        # Forgetting the registration for every non-owning handle is what keeps a reader
        # side-effect free. The one exception is a name this same process created: the
        # tracker holds a single registration per name, so dropping it here would take the
        # owner's registration with it.
        #
        # ``_tracker_unregistered`` tells a reader-side ``release_ring`` whether the single
        # tracker registration for this name is still this handle's to drop. It is True when
        # the constructor just forgot it, and also when *this process* owns the segment: that
        # owner's own ``unlink()`` drops the one registration, so a reader handle taking it
        # early is what makes the tracker subprocess answer ``KeyError`` on stderr.
        owns_segment = bool(create)
        self._tracker_unregistered = False
        try:
            memory = SharedMemory(name=name, create=bool(create), size=requested)
        except FileExistsError:
            memory = SharedMemory(name=name, create=False)
            owns_segment = False
        if owns_segment:
            _OWNED_SEGMENTS.add(name)
        if owns_segment or name in _OWNED_SEGMENTS:
            self._tracker_unregistered = True
        else:
            with contextlib.suppress(KeyError, AttributeError):
                resource_tracker.unregister(memory._name, "shared_memory")
                self._tracker_unregistered = True
        if len(memory.buf) < requested:
            memory.close()
            raise ValueError(
                f"existing shared memory {name!r} is smaller than the requested "
                f"{requested} bytes"
            )
        self._shm = memory
        self._shm_name = name
        highest_epoch = 0
        highest_sequence = 0
        for index in range(self._slot_count):
            sequence, epoch = _HEADER.unpack_from(memory.buf, index * self._slot_bytes)[:2]
            highest_epoch = max(highest_epoch, int(epoch))
            highest_sequence = max(highest_sequence, int(sequence))
        self._epoch = highest_epoch
        self._counter = highest_sequence // 2

    # --------------------------------------------------------------- metadata

    @property
    def shm_name(self) -> str:
        return self._shm_name

    @property
    def slot_count(self) -> int:
        return self._slot_count

    @property
    def slot_bytes(self) -> int:
        return self._slot_bytes

    @property
    def slot_capacity(self) -> int:
        """Maximum Arrow IPC payload size of one slot."""

        return self._slot_capacity

    @property
    def epoch(self) -> int:
        """Highest committed global frame generation."""

        return self._epoch

    @property
    def shm(self) -> SharedMemory:
        """Low-level segment handle, exposed for diagnostics and tests."""

        return self._shm

    # ------------------------------------------------------------------ write

    def write(
        self,
        xyz_m: object,
        *,
        frame_id: str,
        rgb_u8: object | None = None,
        normal_xyz: object | None = None,
        label_mask: object | None = None,
        captured_mono_ns: int | None = None,
        support_plane_z_m: float | None = None,
    ) -> ObservationHandle:
        """Encode and publish one observation; returns its control-plane handle."""

        observation = ObservationData(
            xyz_m=xyz_m,
            rgb_u8=rgb_u8,
            normal_xyz=normal_xyz,
            label_mask=label_mask,
        )
        return self.write_observation(
            observation,
            frame_id=frame_id,
            captured_mono_ns=captured_mono_ns,
            support_plane_z_m=support_plane_z_m,
        )

    def write_observation(
        self,
        observation: ObservationData,
        *,
        frame_id: str,
        captured_mono_ns: int | None = None,
        support_plane_z_m: float | None = None,
    ) -> ObservationHandle:
        """Publish an already validated :class:`ObservationData`."""

        if not isinstance(observation, ObservationData):
            raise TypeError("observation must be an ObservationData")
        frame = _nonempty(frame_id, "frame_id")
        captured = (
            time.monotonic_ns()
            if captured_mono_ns is None
            else _as_int(captured_mono_ns, "captured_mono_ns")
        )
        if support_plane_z_m is not None:
            support_plane_z_m = _finite_float(support_plane_z_m, "support_plane_z_m")
        payload = _encode(observation)
        if len(payload) > self._slot_capacity:
            raise ValueError(
                f"observation payload of {len(payload)} bytes exceeds the slot "
                f"capacity of {self._slot_capacity} bytes"
            )
        self._counter += 1
        self._epoch += 1
        epoch = self._epoch
        sequence_odd = 2 * self._counter - 1
        sequence_even = 2 * self._counter
        slot_index = (epoch - 1) % self._slot_count
        offset = slot_index * self._slot_bytes
        body = offset + _HEADER_SIZE
        buffer = self._shm.buf
        committed = _HEADER.pack(sequence_even, epoch, captured, len(payload), 0)
        checksum = zlib.crc32(committed[:_CRC_OFFSET]) & _UINT32_MASK
        _HEADER.pack_into(buffer, offset, sequence_odd, epoch, captured, len(payload), 0)
        buffer[body : body + len(payload)] = payload
        struct.pack_into("<I", buffer, offset + _CRC_OFFSET, checksum)
        # Publishing the even sequence is the single commit point of the seqlock.
        struct.pack_into("<Q", buffer, offset, sequence_even)
        minimum, maximum = _bounds(observation.xyz_m)
        return ObservationHandle(
            shm_name=self._shm_name,
            slot_index=slot_index,
            epoch_id=epoch,
            frame_id=frame,
            captured_mono_ns=captured,
            point_count=observation.point_count,
            aabb_min_m=minimum,
            aabb_max_m=maximum,
            support_plane_z_m=support_plane_z_m,
        )

    # ------------------------------------------------------------------- read

    def read(self, handle: ObservationHandle) -> ObservationData:
        """Snapshot, seqlock-verify, and decode an owned copy of the referenced observation."""

        if not isinstance(handle, ObservationHandle):
            raise TypeError("handle must be an ObservationHandle")
        if handle.shm_name != self._shm_name:
            raise ValueError(
                f"handle refers to shared memory {handle.shm_name!r}, not "
                f"{self._shm_name!r}"
            )
        if not 0 <= handle.slot_index < self._slot_count:
            raise ValueError(f"slot_index {handle.slot_index} is outside the ring")
        offset = handle.slot_index * self._slot_bytes
        buffer = self._shm.buf
        sequence, epoch, captured, length, checksum = _HEADER.unpack_from(buffer, offset)
        self._validate_header(handle, offset, sequence, epoch, captured, length, checksum)
        body = offset + _HEADER_SIZE
        payload = bytes(buffer[body : body + length])
        sequence_after, epoch_after = _HEADER.unpack_from(buffer, offset)[:2]
        if sequence_after != sequence or epoch_after != epoch:
            raise ObservationEvictedError(
                f"slot {handle.slot_index} was overwritten while it was being read"
            )
        observation = _decode(payload)
        if observation.point_count != handle.point_count:
            raise ObservationEvictedError(
                f"slot {handle.slot_index} holds {observation.point_count} points, "
                f"handle declared {handle.point_count}"
            )
        return observation

    def _validate_header(
        self,
        handle: ObservationHandle,
        offset: int,
        sequence: int,
        epoch: int,
        captured: int,
        length: int,
        checksum: int,
    ) -> None:
        if sequence == 0:
            raise ObservationEvictedError(
                f"slot {handle.slot_index} has not been committed yet"
            )
        if sequence % 2 == 1:
            raise ObservationEvictedError(
                f"slot {handle.slot_index} is being written right now"
            )
        if epoch != handle.epoch_id:
            raise ObservationEvictedError(
                f"slot {handle.slot_index} now holds epoch {epoch}, handle referenced "
                f"epoch {handle.epoch_id}"
            )
        if length > self._slot_capacity:
            raise ObservationEvictedError(
                f"slot {handle.slot_index} declares {length} bytes, beyond the slot "
                f"capacity of {self._slot_capacity} bytes"
            )
        expected = zlib.crc32(self._shm.buf[offset : offset + _CRC_OFFSET]) & _UINT32_MASK
        if checksum != expected:
            raise ObservationEvictedError(
                f"slot {handle.slot_index} header checksum mismatch"
            )
        if captured != handle.captured_mono_ns:
            raise ObservationEvictedError(
                f"slot {handle.slot_index} captured at {captured} ns, handle declared "
                f"{handle.captured_mono_ns} ns"
            )

    # --------------------------------------------------------------- lifetime

    def close(self) -> None:
        self._shm.close()

    def unlink(self) -> None:
        try:
            self._shm.unlink()
        finally:
            _OWNED_SEGMENTS.discard(self._shm_name)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


__all__ = [
    "ObservationData",
    "ObservationEvictedError",
    "ObservationHandle",
    "ShmObservationRing",
]
