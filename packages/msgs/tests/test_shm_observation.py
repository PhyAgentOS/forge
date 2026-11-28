"""Shared-memory observation ring roundtrip and eviction semantics."""

from __future__ import annotations

import contextlib
import json
import os
import struct
import subprocess
import sys
import uuid
from collections.abc import Iterator
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path

import numpy as np
import pytest
from forge_msgs import (
    ObservationEvictedError,
    ObservationHandle,
    ShmObservationRing,
    shm_ring,
)

SLOT_COUNT = 4
SLOT_BYTES = 64 * 1024
CRC_OFFSET = 28


def ring_name() -> str:
    return f"forge_msgs_test_{uuid.uuid4().hex[:12]}"


@pytest.fixture
def ring() -> Iterator[ShmObservationRing]:
    shared = ShmObservationRing(
        ring_name(), slot_count=SLOT_COUNT, slot_bytes=SLOT_BYTES
    )
    try:
        yield shared
    finally:
        shared.close()
        with contextlib.suppress(FileNotFoundError):
            shared.unlink()


def cloud(count: int = 5) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    points = np.array(
        [[0.1 * index, 0.2 * index, 0.3 * index] for index in range(count)],
        dtype=np.float32,
    )
    colors = np.array(
        [[index, index + 1, index + 2] for index in range(count)], dtype=np.uint8
    )
    normals = np.array(
        [[0.0, 0.0, 1.0] for _ in range(count)], dtype=np.float32
    )
    labels = np.array(
        [index % 3 for index in range(count)], dtype=np.uint8
    )
    return points, colors, normals, labels


def test_roundtrip_full_cloud(ring: ShmObservationRing) -> None:
    points, colors, normals, labels = cloud()
    handle = ring.write(
        points,
        frame_id="base_link",
        rgb_u8=colors,
        normal_xyz=normals,
        label_mask=labels,
        captured_mono_ns=1_732_356_102_918_200,
    )
    assert handle.shm_name == ring.shm_name
    assert handle.slot_index == 0
    assert handle.epoch_id == 1
    assert handle.point_count == 5
    # Bounds are published at 0.1 mm precision, so compare within half a quantum.
    np.testing.assert_allclose(handle.aabb_min_m, points.min(axis=0), atol=1e-4, rtol=0.0)
    np.testing.assert_allclose(handle.aabb_max_m, points.max(axis=0), atol=1e-4, rtol=0.0)

    data = ring.read(handle)
    assert data.point_count == 5
    assert data.xyz_m.dtype == np.float32
    assert data.rgb_u8 is not None
    assert data.rgb_u8.dtype == np.uint8
    np.testing.assert_array_equal(data.xyz_m, points)
    np.testing.assert_array_equal(data.rgb_u8, colors)
    assert data.normal_xyz is not None
    np.testing.assert_allclose(data.normal_xyz, normals)
    assert data.label_mask is not None
    np.testing.assert_array_equal(data.label_mask, labels)


def test_roundtrip_optional_columns(ring: ShmObservationRing) -> None:
    points, _, _, _ = cloud(2)
    handle = ring.write(points, frame_id="base_link")
    data = ring.read(handle)
    assert data.rgb_u8 is None
    assert data.normal_xyz is None
    assert data.label_mask is None
    np.testing.assert_array_equal(data.xyz_m, points)


def test_roundtrip_empty_cloud(ring: ShmObservationRing) -> None:
    empty = np.zeros((0, 3), dtype=np.float32)
    handle = ring.write(empty, frame_id="base_link", captured_mono_ns=1)
    assert handle.point_count == 0
    assert handle.aabb_min_m == (0.0, 0.0, 0.0)
    assert handle.aabb_max_m == (0.0, 0.0, 0.0)
    data = ring.read(handle)
    assert data.xyz_m.shape == (0, 3)
    assert data.point_count == 0


def test_wrap_around_evicts_old_handle(ring: ShmObservationRing) -> None:
    points, _, _, _ = cloud(3)
    first = ring.write(points, frame_id="base_link", captured_mono_ns=10)
    assert first.slot_index == 0
    for epoch in range(2, SLOT_COUNT + 2):
        ring.write(points, frame_id="base_link", captured_mono_ns=epoch)
    with pytest.raises(ObservationEvictedError):
        ring.read(first)
    assert ObservationEvictedError.retryable is True


def test_mid_write_odd_sequence_evicted(ring: ShmObservationRing) -> None:
    points, _, _, _ = cloud(4)
    handle = ring.write(points, frame_id="base_link", captured_mono_ns=5)
    offset = handle.slot_index * ring.slot_bytes
    sequence = struct.unpack_from("<Q", ring.shm.buf, offset)[0]
    assert sequence % 2 == 0
    struct.pack_into("<Q", ring.shm.buf, offset, sequence | 1)
    with pytest.raises(ObservationEvictedError):
        ring.read(handle)
    struct.pack_into("<Q", ring.shm.buf, offset, sequence)
    assert ring.read(handle).point_count == 4


def test_corrupt_header_evicted(ring: ShmObservationRing) -> None:
    points, _, _, _ = cloud(4)
    handle = ring.write(points, frame_id="base_link", captured_mono_ns=5)
    offset = handle.slot_index * ring.slot_bytes
    struct.pack_into("<I", ring.shm.buf, offset + CRC_OFFSET, 0xDEADBEEF)
    with pytest.raises(ObservationEvictedError):
        ring.read(handle)


def test_read_buffers_are_owned() -> None:
    shared = ShmObservationRing(ring_name(), slot_count=1, slot_bytes=SLOT_BYTES)
    try:
        first_points, _, _, _ = cloud(3)
        handle = shared.write(first_points, frame_id="base_link", captured_mono_ns=1)
        snapshot = shared.read(handle)
        second_points = np.full((3, 3), 123.0, dtype=np.float32)
        shared.write(second_points, frame_id="base_link", captured_mono_ns=2)
        # The slot was rewritten in place; the previously returned copy is intact.
        np.testing.assert_array_equal(snapshot.xyz_m, first_points)
        assert snapshot.xyz_m.flags["C_CONTIGUOUS"]
    finally:
        shared.close()
        with contextlib.suppress(FileNotFoundError):
            shared.unlink()


def test_handle_json_roundtrip(ring: ShmObservationRing) -> None:
    points, _, _, _ = cloud(3)
    handle = ring.write(
        points,
        frame_id="base_link",
        captured_mono_ns=42,
        support_plane_z_m=0.011,
    )
    payload = json.loads(json.dumps(handle.to_dict()))
    assert payload["frame_id"] == "base_link"
    restored = ObservationHandle.from_dict(payload)
    assert restored == handle
    assert restored.support_plane_z_m == pytest.approx(0.011, abs=1e-4)


def _compact_json(handle: ObservationHandle) -> str:
    return json.dumps(handle.to_dict(), separators=(",", ":"))


def test_handle_metric_fields_are_quantized_to_a_tenth_of_a_millimetre() -> None:
    handle = ObservationHandle(
        shm_name="forge_obs_dual_arm_0001",
        slot_index=3,
        epoch_id=1042,
        frame_id="base_link",
        captured_mono_ns=1_732_356_102_918_200,
        point_count=18_432,
        aabb_min_m=(-0.197_928_458_452_224_73, 0.100_049_999, -0.0),
        aabb_max_m=(0.342_123_456_789, 0.100_000_001, 0.095_999_999),
        support_plane_z_m=-0.011_234_567_89,
    )

    assert handle.aabb_min_m == (-0.1979, 0.1, 0.0)
    assert handle.aabb_max_m == (0.3421, 0.1, 0.096)
    assert handle.support_plane_z_m == -0.0112
    assert handle.to_dict()["aabb_min_m"] == [-0.1979, 0.1, 0.0]
    # Quantization is idempotent, so the documented round trip is exact.
    assert ObservationHandle.from_dict(handle.to_dict()) == handle


def test_handle_signed_zero_is_normalized() -> None:
    handle = ObservationHandle(
        shm_name="forge_obs",
        slot_index=0,
        epoch_id=1,
        frame_id="base_link",
        captured_mono_ns=1,
        point_count=0,
        aabb_min_m=(-0.0, -0.0, -0.000_04),
        aabb_max_m=(-0.0, 0.0, 0.000_04),
        support_plane_z_m=-0.0,
    )

    assert repr(handle.aabb_min_m) == "(0.0, 0.0, 0.0)"
    assert repr(handle.aabb_max_m) == "(0.0, 0.0, 0.0)"
    assert str(handle.support_plane_z_m) == "0.0"
    payload = _compact_json(handle)
    assert "-0.0" not in payload
    assert ObservationHandle.from_dict(json.loads(payload)) == handle


def test_documented_handle_payload_is_compact() -> None:
    handle = ObservationHandle(
        shm_name="forge_obs_dual_arm_0001",
        slot_index=3,
        epoch_id=1042,
        frame_id="base_link",
        captured_mono_ns=1_732_356_102_918_200,
        point_count=18_432,
        aabb_min_m=(0.281, -0.062, 0.012),
        aabb_max_m=(0.342, 0.018, 0.095),
        support_plane_z_m=0.011,
    )

    assert handle.aabb_min_m == (0.281, -0.062, 0.012)
    assert handle.aabb_max_m == (0.342, 0.018, 0.095)
    assert handle.support_plane_z_m == 0.011
    payload = _compact_json(handle)
    assert len(payload.encode("utf-8")) < 250
    assert ObservationHandle.from_dict(json.loads(payload)) == handle


def test_handle_compact_json_stays_below_the_250_byte_budget() -> None:
    """A real ring write must keep the control-plane credential under 250 bytes."""

    shared = ShmObservationRing(
        f"forge_obs_{uuid.uuid4().hex[:12]}", slot_count=16, slot_bytes=SLOT_BYTES
    )
    support_planes: tuple[float | None, ...] = (
        None,
        float(np.float32(0.011_234_567)),
        float(np.float32(-0.011_234_567)),
    )
    rng = np.random.default_rng(2026_11_23)
    try:
        assert len(shared.shm_name) <= 24
        for index in range(32):
            sample = rng.uniform(-0.75, 0.75, size=(128, 3)).astype(np.float32)
            handle = shared.write(
                sample,
                frame_id="base_link",
                support_plane_z_m=support_planes[index % len(support_planes)],
            )
            assert handle.point_count == 128

            payload = json.dumps(handle.to_dict(), separators=(",", ":"))
            assert len(payload.encode("utf-8")) < 250, payload
            assert ObservationHandle.from_dict(json.loads(payload)) == handle
    finally:
        shared.close()
        with contextlib.suppress(FileNotFoundError):
            shared.unlink()


def test_handle_rejects_inverted_bounds() -> None:
    with pytest.raises(ValueError, match="must not exceed"):
        ObservationHandle(
            shm_name="forge_obs",
            slot_index=0,
            epoch_id=1,
            frame_id="base_link",
            captured_mono_ns=1,
            point_count=1,
            aabb_min_m=(0.0, 0.0, 0.001),
            aabb_max_m=(0.0, 0.0, 0.0004),
        )


def test_payload_larger_than_slot_rejected() -> None:
    shared = ShmObservationRing(ring_name(), slot_count=1, slot_bytes=128)
    try:
        points, _, _, _ = cloud(64)
        with pytest.raises(ValueError):
            shared.write(points, frame_id="base_link")
    finally:
        shared.close()
        with contextlib.suppress(FileNotFoundError):
            shared.unlink()


def test_foreign_handle_rejected(ring: ShmObservationRing) -> None:
    points, _, _, _ = cloud(2)
    handle = ring.write(points, frame_id="base_link", captured_mono_ns=1)
    foreign = ObservationHandle(
        shm_name="some_other_ring",
        slot_index=handle.slot_index,
        epoch_id=handle.epoch_id,
        frame_id=handle.frame_id,
        captured_mono_ns=handle.captured_mono_ns,
        point_count=handle.point_count,
        aabb_min_m=handle.aabb_min_m,
        aabb_max_m=handle.aabb_max_m,
    )
    with pytest.raises(ValueError):
        ring.read(foreign)


def test_attach_to_existing_segment() -> None:
    name = ring_name()
    writer = ShmObservationRing(name, slot_count=2, slot_bytes=SLOT_BYTES)
    try:
        points, _, _, _ = cloud(3)
        handle = writer.write(points, frame_id="base_link", captured_mono_ns=9)
        reader = ShmObservationRing(name, slot_count=2, slot_bytes=SLOT_BYTES)
        try:
            data = reader.read(handle)
            np.testing.assert_array_equal(data.xyz_m, points)
            assert reader.epoch == writer.epoch == 1
        finally:
            reader.close()
    finally:
        writer.close()
        with contextlib.suppress(FileNotFoundError):
            writer.unlink()


# ---------------------------------------------------------------------------
# Reader ownership of the multiprocessing resource tracker
# ---------------------------------------------------------------------------
class _UnregisterRecorder:
    """A ``multiprocessing.resource_tracker`` stand-in that records ``unregister`` calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def unregister(self, name: str, rtype: str) -> None:
        self.calls.append((name, rtype))


def test_reader_attach_releases_the_producers_tracker_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the creating handle may keep the exit-hook registration.

    ``SharedMemory`` registers *every* attach with ``multiprocessing.resource_tracker``,
    whose shutdown hook ``shm_unlink``s whatever is still registered.  A short-lived reader
    (a downstream consumer attaching with ``create=False``) would therefore delete the
    running producer ring -- and report ``There appear to be 1 leaked
    shared_memory objects`` -- when it exits.  Forgetting the registration is what makes a
    reader side-effect free.
    """

    recorder = _UnregisterRecorder()
    monkeypatch.setattr(shm_ring, "resource_tracker", recorder)

    # A producer in another process: this module never recorded the name as locally owned.
    name = ring_name()
    producer = SharedMemory(name=name, create=True, size=2 * SLOT_BYTES)
    try:
        reader = ShmObservationRing(
            name, slot_count=2, slot_bytes=SLOT_BYTES, create=False
        )
        reader.close()
        assert [rtype for _name, rtype in recorder.calls] == ["shared_memory"]
        assert recorder.calls[0][0].lstrip("/") == name

        # An implicit attach (``create=True`` on a live segment) is a reader as well.
        recorder.calls.clear()
        attached = ShmObservationRing(name, slot_count=2, slot_bytes=SLOT_BYTES)
        attached.close()
        assert [rtype for _name, rtype in recorder.calls] == ["shared_memory"]
        assert recorder.calls[0][0].lstrip("/") == name
    finally:
        producer.close()
        with contextlib.suppress(FileNotFoundError):
            producer.unlink()


def test_attach_keeps_the_registration_of_a_segment_this_process_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-process reader must not steal the owner's single tracker registration.

    ``resource_tracker`` holds one registration per name, so unregistering a name this
    process created would take the owner's registration with it: the writer would then leak
    the segment at exit, and its own ``SharedMemory.unlink`` would send a second
    ``UNREGISTER`` that the tracker cannot match.
    """

    recorder = _UnregisterRecorder()
    monkeypatch.setattr(shm_ring, "resource_tracker", recorder)

    name = ring_name()
    writer = ShmObservationRing(name, slot_count=2, slot_bytes=SLOT_BYTES)
    try:
        reader = ShmObservationRing(
            name, slot_count=2, slot_bytes=SLOT_BYTES, create=False
        )
        reader.close()
        attached = ShmObservationRing(name, slot_count=2, slot_bytes=SLOT_BYTES)
        attached.close()
        assert recorder.calls == []
    finally:
        writer.close()
        writer.unlink()

    # The owner's unlink removed the name it created.
    with pytest.raises(FileNotFoundError):
        SharedMemory(name=name, create=False)


def _run_isolated(script: str) -> subprocess.CompletedProcess[str]:
    """Run ``script`` in a fresh interpreter that imports *this* checkout's ``forge_msgs``."""

    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


def test_owner_and_reader_share_one_tracker_registration() -> None:
    """Creating, attaching and unlinking in one process leaves the tracker consistent.

    The tracker keeps one registration per name, so a reader that unregisters would leave the
    owner's ``unlink`` sending an unmatched ``UNREGISTER`` (a ``KeyError`` traceback from the
    tracker) and the segment registered for the exit hook (a leaked-object warning).
    """

    name = ring_name()
    script = "\n".join(
        [
            "from forge_msgs import ShmObservationRing",
            f"name = {name!r}",
            f"writer = ShmObservationRing(name, slot_count=2, slot_bytes={SLOT_BYTES})",
            f"reader = ShmObservationRing({name!r}, slot_count=2,",
            f"    slot_bytes={SLOT_BYTES}, create=False)",
            "reader.close()",
            "writer.close()",
            "writer.unlink()",
            "print('ok')",
        ]
    )
    completed = _run_isolated(script)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "ok"
    assert "KeyError" not in completed.stderr, completed.stderr
    assert "leaked shared_memory" not in completed.stderr, completed.stderr


def test_reader_process_leaves_the_producer_segment_alive() -> None:
    """The same guarantee across a real process exit: no unlink and no leaked-object warning.

    A read-only consumer process attaches with ``create=False`` and exits without unlinking
    the producer's shared-memory segment.
    """

    name = ring_name()
    writer = ShmObservationRing(name, slot_count=2, slot_bytes=SLOT_BYTES)
    try:
        points, _, _, _ = cloud(3)
        handle = writer.write(points, frame_id="base_link", captured_mono_ns=1)
        script = "\n".join(
            [
                "from forge_msgs import ShmObservationRing",
                f"ring = ShmObservationRing({name!r}, slot_count=2,",
                f"    slot_bytes={SLOT_BYTES}, create=False)",
                "ring.close()",
            ]
        )
        completed = _run_isolated(script)
        assert completed.returncode == 0, completed.stderr
        assert "leaked shared_memory" not in completed.stderr, completed.stderr

        # The producer's segment still resolves: a reader exit must not have unlinked it.
        probe = ShmObservationRing(
            name, slot_count=2, slot_bytes=SLOT_BYTES, create=False
        )
        try:
            data = probe.read(handle)
            np.testing.assert_array_equal(data.xyz_m, points)
        finally:
            probe.close()
    finally:
        writer.close()
        with contextlib.suppress(FileNotFoundError):
            writer.unlink()


def test_torn_write_nan_payload_raises_evicted_before_decode(
    ring: ShmObservationRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seqlock header re-validation must reject a torn NaN payload before ``_decode``."""

    sentinel = np.array(
        [[1.25, -2.5, 3.75], [4.5, -5.25, 6.125]], dtype=np.float32
    )
    handle = ring.write(sentinel, frame_id="base_link", captured_mono_ns=77)
    offset = handle.slot_index * ring.slot_bytes
    body = offset + shm_ring._HEADER_SIZE
    sequence, _epoch, _captured, length, _checksum = shm_ring._HEADER.unpack_from(
        ring.shm.buf, offset
    )
    raw_payload = bytes(ring.shm.buf[body : body + length])
    float_bytes = struct.pack("<f", 3.75)
    value_pos = raw_payload.find(float_bytes)
    assert value_pos >= 0

    original_validate = ring._validate_header

    def simulate_concurrent_torn_write(*args: object) -> None:
        original_validate(*args)  # type: ignore[arg-type]
        # Simulate a concurrent writer starting an overwrite after header validation:
        # sequence turns odd and a float32 inside the Arrow IPC body becomes NaN.
        struct.pack_into("<f", ring.shm.buf, body + value_pos, float("nan"))
        struct.pack_into("<Q", ring.shm.buf, offset, sequence + 1)

    monkeypatch.setattr(ring, "_validate_header", simulate_concurrent_torn_write)
    with pytest.raises(ObservationEvictedError):
        ring.read(handle)
