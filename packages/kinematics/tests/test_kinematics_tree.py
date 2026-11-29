"""Calibrated frame specs and the dynamic kinematic tree buffer."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import pytest
from forge_kinematics import (
    CalibratedFrameSpec,
    KinematicTreeBuffer,
    StaleRobotStateError,
    invert_transform,
    load_calibrated_frames,
    matrix_to_pose,
    matrix_to_quat_xyzw,
    pose_to_matrix,
    quat_xyzw_to_matrix,
    so3_angle_rad,
)
from forge_msgs import JointState, Pose

REPO_ROOT = Path(__file__).resolve().parents[3]
JOINT_NAMES = tuple(f"joint{i}" for i in range(1, 7))
BASE_FRAME = "arm_base"
TIP_FRAME = "tcp"

# Measured arm configuration used by the motion-server IK regression test.
SEED = (
    0.44497169279595433,
    1.9481539643685906,
    -1.3274799757743672,
    0.0,
    1.0374411606779494,
    2.0162741650739293,
)

CAMERA_QUATERNION = (-0.6912, 0.7015, -0.1265, 0.1189)
CAMERA_TRANSLATION = (0.0562, 0.0171, 0.9130)


def joint_state(positions: Any, names: tuple[str, ...] = JOINT_NAMES) -> JointState:
    return JointState(name=list(names), position=[float(value) for value in positions])


def camera_delta() -> np.ndarray:
    delta = np.eye(4, dtype=np.float64)
    delta[:3, :3] = quat_xyzw_to_matrix(CAMERA_QUATERNION)
    delta[:3, 3] = np.array(CAMERA_TRANSLATION, dtype=np.float64)
    return delta


def residual_delta() -> np.ndarray:
    angle = 0.01
    delta = np.eye(4, dtype=np.float64)
    delta[:3, :3] = quat_xyzw_to_matrix(
        (0.0, 0.0, math.sin(angle / 2.0), math.cos(angle / 2.0))
    )
    delta[:3, 3] = np.array([0.001, -0.002, 0.003], dtype=np.float64)
    return delta


@pytest.fixture(scope="module")
def model(six_dof_model: Any) -> Any:
    return six_dof_model


@pytest.fixture(scope="module")
def group(six_dof_group: Any) -> Any:
    return six_dof_group


# --------------------------------------------------------------------- helpers


def test_six_dof_fixture_builds_model_and_group(model: Any, group: Any) -> None:
    assert group.base_frame == "arm_base"
    assert group.tip_frames == ("tcp",)


def test_pose_matrix_roundtrip() -> None:
    pose = Pose(x=0.1, y=-0.2, z=0.3, qx=0.0, qy=0.0, qz=math.sin(0.2), qw=math.cos(0.2))
    matrix = pose_to_matrix(pose)
    assert matrix.shape == (4, 4)
    restored = matrix_to_pose(matrix)
    assert restored.x == pytest.approx(pose.x)
    assert restored.y == pytest.approx(pose.y)
    assert restored.z == pytest.approx(pose.z)
    quaternion = matrix_to_quat_xyzw(matrix)
    assert quaternion[3] == pytest.approx(pose.qw, abs=1e-9)
    assert so3_angle_rad(matrix, matrix) == pytest.approx(0.0, abs=1e-9)


def test_so3_angle_matches_known_rotation() -> None:
    identity = np.eye(3)
    quarter = quat_xyzw_to_matrix((0.0, 0.0, math.sin(math.pi / 4), math.cos(math.pi / 4)))
    assert so3_angle_rad(identity, quarter) == pytest.approx(math.pi / 2, abs=1e-9)
    assert so3_angle_rad(identity, identity) == pytest.approx(0.0, abs=1e-12)


def test_quat_roundtrip_and_zero_norm_rejected() -> None:
    rotation = quat_xyzw_to_matrix((0.1, 0.2, 0.3, 0.927))
    restored = matrix_to_quat_xyzw(rotation)
    np.testing.assert_allclose(
        quat_xyzw_to_matrix(restored), rotation, atol=1e-12
    )
    with pytest.raises(ValueError):
        quat_xyzw_to_matrix((0.0, 0.0, 0.0, 0.0))


# ----------------------------------------------------------- CalibratedFrameSpec


def test_calibrated_frame_rejects_invalid_delta() -> None:
    scaled = np.eye(4)
    scaled[0, 0] = 2.0
    with pytest.raises(ValueError):
        CalibratedFrameSpec(
            frame_id="cam",
            parent_frame=BASE_FRAME,
            nominal_from_urdf=False,
            delta_matrix=scaled,
        )
    with pytest.raises(ValueError):
        CalibratedFrameSpec(
            frame_id="cam",
            parent_frame=BASE_FRAME,
            nominal_from_urdf=False,
            delta_matrix=np.zeros((4, 4)),
        )
    with pytest.raises(ValueError):
        CalibratedFrameSpec(
            frame_id="cam",
            parent_frame=BASE_FRAME,
            nominal_from_urdf=False,
            delta_matrix=np.eye(3),
        )


def test_calibrated_frame_defaults_delta_pose_to_identity() -> None:
    spec = CalibratedFrameSpec.from_dict(
        {"frame_id": "cam", "parent_frame": BASE_FRAME, "nominal_from_urdf": False}
    )
    np.testing.assert_allclose(spec.delta_matrix, np.eye(4))
    assert spec.residual_rms_mm is None
    assert spec.metadata is None


def test_load_calibrated_frames_yaml_and_json(tmp_path: Path) -> None:
    yaml_path = tmp_path / "camera_calib.yaml"
    yaml_path.write_text(
        "\n".join(
            [
                "calibrated_frames:",
                "  - frame_id: cam_primary_optical",
                f"    parent_frame: {BASE_FRAME}",
                "    nominal_from_urdf: false",
                "    delta_pose:",
                "      xyz_m: [0.0562, 0.0171, 0.9130]",
                "      xyzw_quat: [-0.6912, 0.7015, -0.1265, 0.1189]",
                "    metadata:",
                '      calibrated_at: "2026-11-23"',
                "      residual_rms_mm: 2.4",
                "  - frame_id: tcp",
                "    parent_frame: link6",
                "    nominal_from_urdf: true",
                "",
            ]
        ),
        encoding="utf-8",
    )
    frames = load_calibrated_frames(yaml_path)
    assert [frame.frame_id for frame in frames] == ["cam_primary_optical", "tcp"]
    camera, tip = frames
    assert camera.nominal_from_urdf is False
    assert camera.residual_rms_mm == pytest.approx(2.4)
    assert camera.metadata is not None
    assert camera.metadata["calibrated_at"] == "2026-11-23"
    np.testing.assert_allclose(camera.delta_matrix, camera_delta(), atol=1e-12)
    assert tip.nominal_from_urdf is True
    np.testing.assert_allclose(tip.delta_matrix, np.eye(4), atol=1e-12)

    json_path = tmp_path / "camera_calib.json"
    json_path.write_text(
        json.dumps(
            {
                "frames": [
                    {
                        "frame_id": "cam_primary_optical",
                        "parent_frame": BASE_FRAME,
                        "nominal_from_urdf": False,
                        "delta_pose": {
                            "xyz_m": list(CAMERA_TRANSLATION),
                            "xyzw_quat": list(CAMERA_QUATERNION),
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    from_json = load_calibrated_frames(json_path)
    assert len(from_json) == 1
    np.testing.assert_allclose(from_json[0].delta_matrix, camera_delta(), atol=1e-12)


def test_load_calibrated_frames_from_mappings() -> None:
    entry = {
        "frame_id": "cam_primary_optical",
        "parent_frame": BASE_FRAME,
        "nominal_from_urdf": False,
        "delta_matrix": camera_delta().tolist(),
    }
    from_sequence = load_calibrated_frames([entry])
    from_mapping = load_calibrated_frames({"calibrated_frames": [entry]})
    from_single = load_calibrated_frames(entry)
    assert from_sequence == from_mapping
    assert from_mapping == from_single
    with pytest.raises(ValueError):
        load_calibrated_frames([entry, dict(entry)])


def test_calibrated_frame_normalizes_negative_zero_and_freezes_metadata() -> None:
    neg_zero_delta = np.eye(4, dtype=np.float64)
    neg_zero_delta[0, 3] = -0.0
    neg_zero_delta[1, 2] = -0.0
    source_meta: dict[str, Any] = {"calibrated_at": "2026-11-28"}
    spec_neg = CalibratedFrameSpec(
        frame_id="cam",
        parent_frame=BASE_FRAME,
        nominal_from_urdf=False,
        delta_matrix=neg_zero_delta,
        residual_rms_mm=-0.0,
        metadata=source_meta,
    )
    spec_pos = CalibratedFrameSpec(
        frame_id="cam",
        parent_frame=BASE_FRAME,
        nominal_from_urdf=False,
        delta_matrix=np.eye(4, dtype=np.float64),
        residual_rms_mm=0.0,
        metadata={"calibrated_at": "2026-11-28"},
    )
    assert spec_neg == spec_pos
    assert hash(spec_neg) == hash(spec_pos)
    assert spec_neg.delta_matrix.tobytes() == spec_pos.delta_matrix.tobytes()
    assert isinstance(spec_neg.metadata, MappingProxyType)
    source_meta["calibrated_at"] = "mutated"
    assert spec_neg.metadata["calibrated_at"] == "2026-11-28"
    with pytest.raises(TypeError):
        spec_neg.metadata["extra"] = 1  # type: ignore[index]


def test_load_calibrated_frames_from_repo_config_example(model: Any) -> None:
    example_path = REPO_ROOT / "config.example.yaml"
    assert example_path.is_file()
    specs = load_calibrated_frames(example_path)
    assert [spec.frame_id for spec in specs] == [
        "cam_primary_optical",
        "tcp",
        "wrist_cam_optical",
    ]
    assert specs[0].nominal_from_urdf is False
    assert specs[1].nominal_from_urdf is True
    assert specs[2].parent_frame == "tcp"
    assert all(isinstance(spec.metadata, MappingProxyType) for spec in specs)
    buffer = KinematicTreeBuffer(model, specs)
    buffer.update(joint_state(SEED), 1_000_000)
    transform = buffer.lookup_transform(
        BASE_FRAME, "wrist_cam_optical", now_mono_ns=1_000_000
    )
    assert transform.shape == (4, 4)
    assert np.all(np.isfinite(transform))


# ------------------------------------------------------------ KinematicTreeBuffer


def test_static_frame_mounted_on_base(model: Any) -> None:
    spec = CalibratedFrameSpec(
        frame_id="cam_primary_optical",
        parent_frame=BASE_FRAME,
        nominal_from_urdf=False,
        delta_matrix=camera_delta(),
    )
    buffer = KinematicTreeBuffer(model, (spec,))
    assert buffer.update(joint_state(SEED), 1_000_000) == 1
    base_from_camera = buffer.lookup_transform(
        BASE_FRAME, "cam_primary_optical", now_mono_ns=1_000_000
    )
    np.testing.assert_allclose(base_from_camera, camera_delta(), atol=1e-12)
    camera_from_base = buffer.lookup_transform(
        "cam_primary_optical", BASE_FRAME, now_mono_ns=1_000_000
    )
    np.testing.assert_allclose(
        camera_from_base, invert_transform(camera_delta()), atol=1e-12
    )
    # A static mount on the base link cannot move with the arm.
    buffer.update(joint_state(np.array(SEED) + 0.05), 2_000_000)
    np.testing.assert_allclose(
        buffer.lookup_transform(
            BASE_FRAME, "cam_primary_optical", now_mono_ns=2_000_000
        ),
        camera_delta(),
        atol=1e-12,
    )


def test_urdf_frame_residual_chain(model: Any, group: Any) -> None:
    residual = residual_delta()
    wrist = np.eye(4, dtype=np.float64)
    wrist[:3, 3] = np.array([0.0, 0.0, 0.02])
    specs = (
        CalibratedFrameSpec(
            frame_id=TIP_FRAME,
            parent_frame="link6",
            nominal_from_urdf=True,
            delta_matrix=residual,
        ),
        CalibratedFrameSpec(
            frame_id="wrist_cam_optical",
            parent_frame=TIP_FRAME,
            nominal_from_urdf=False,
            delta_matrix=wrist,
        ),
    )
    buffer = KinematicTreeBuffer(model, specs)
    buffer.update(joint_state(SEED), 7)
    base_from_tip = group.forward(SEED) @ residual
    np.testing.assert_allclose(
        buffer.lookup_transform(BASE_FRAME, TIP_FRAME, now_mono_ns=7),
        base_from_tip,
        atol=1e-12,
    )
    np.testing.assert_allclose(
        buffer.lookup_transform(BASE_FRAME, "wrist_cam_optical", now_mono_ns=7),
        base_from_tip @ wrist,
        atol=1e-12,
    )
    np.testing.assert_allclose(
        buffer.lookup_transform("wrist_cam_optical", TIP_FRAME, now_mono_ns=7),
        invert_transform(wrist),
        atol=1e-12,
    )


def test_calibration_chain_validation(model: Any) -> None:
    with pytest.raises(ValueError):
        KinematicTreeBuffer(
            model,
            (
                CalibratedFrameSpec(
                    frame_id="a",
                    parent_frame="does_not_exist",
                    nominal_from_urdf=False,
                    delta_matrix=np.eye(4),
                ),
            ),
        )
    with pytest.raises(ValueError):
        KinematicTreeBuffer(
            model,
            (
                CalibratedFrameSpec(
                    frame_id="child",
                    parent_frame="parent",
                    nominal_from_urdf=False,
                    delta_matrix=np.eye(4),
                ),
                CalibratedFrameSpec(
                    frame_id="parent",
                    parent_frame=BASE_FRAME,
                    nominal_from_urdf=False,
                    delta_matrix=np.eye(4),
                ),
            ),
        )
    with pytest.raises(ValueError):
        KinematicTreeBuffer(
            model,
            (
                CalibratedFrameSpec(
                    frame_id="not_a_urdf_frame",
                    parent_frame=BASE_FRAME,
                    nominal_from_urdf=True,
                    delta_matrix=np.eye(4),
                ),
            ),
        )
    with pytest.raises(ValueError):
        KinematicTreeBuffer(
            model,
            (
                CalibratedFrameSpec(
                    frame_id=TIP_FRAME,
                    parent_frame=BASE_FRAME,
                    nominal_from_urdf=False,
                    delta_matrix=np.eye(4),
                ),
            ),
        )


def test_unknown_frame_raises_key_error(model: Any) -> None:
    buffer = KinematicTreeBuffer(model)
    buffer.update(joint_state(SEED), 0)
    with pytest.raises(KeyError):
        buffer.lookup_transform("missing_frame", BASE_FRAME)
    with pytest.raises(KeyError):
        buffer.lookup_transform(BASE_FRAME, "missing_frame")


def test_exact_and_interpolated_lookup(model: Any, group: Any) -> None:
    buffer = KinematicTreeBuffer(model)
    start = np.array(SEED, dtype=np.float64)
    end = start + 0.02
    buffer.update(joint_state(start), 1_000_000)
    buffer.update(joint_state(end), 2_000_000)
    exact = buffer.lookup_transform(
        BASE_FRAME, TIP_FRAME, at_mono_ns=1_000_000, now_mono_ns=2_000_000
    )
    np.testing.assert_allclose(exact, group.forward(start), atol=1e-12)
    goal = buffer.lookup_transform(
        BASE_FRAME, TIP_FRAME, at_mono_ns=2_000_000, now_mono_ns=2_000_000
    )
    np.testing.assert_allclose(goal, group.forward(end), atol=1e-12)
    middle = buffer.lookup_transform(
        BASE_FRAME, TIP_FRAME, at_mono_ns=1_500_000, now_mono_ns=2_000_000
    )
    np.testing.assert_allclose(middle, group.forward((start + end) / 2.0), atol=1e-12)
    assert not np.allclose(middle, exact)


def test_stale_state_and_interpolation_gap(model: Any) -> None:
    empty = KinematicTreeBuffer(model)
    with pytest.raises(StaleRobotStateError):
        empty.lookup_transform(BASE_FRAME, TIP_FRAME)
    with pytest.raises(StaleRobotStateError):
        empty.latest_positions(JOINT_NAMES)

    buffer = KinematicTreeBuffer(model)
    buffer.update(joint_state(SEED), 0)
    assert buffer.lookup_transform(BASE_FRAME, TIP_FRAME, now_mono_ns=0).shape == (4, 4)
    with pytest.raises(StaleRobotStateError):
        buffer.lookup_transform(BASE_FRAME, TIP_FRAME, now_mono_ns=1_000_000_000)
    with pytest.raises(StaleRobotStateError):
        buffer.lookup_transform(
            BASE_FRAME, TIP_FRAME, at_mono_ns=0, now_mono_ns=5_000_000_000
        )

    gapped = KinematicTreeBuffer(model)
    gapped.update(joint_state(SEED), 0)
    gapped.update(joint_state(np.array(SEED) + 0.01), 1_000_000_000)
    # A 1 s hole between adjacent samples must not be interpolated across.
    with pytest.raises(StaleRobotStateError):
        gapped.lookup_transform(
            BASE_FRAME,
            TIP_FRAME,
            at_mono_ns=500_000_000,
            max_age_ns=1_000_000_000,
            now_mono_ns=500_000_000,
        )


def test_default_clock_enforces_max_age_when_now_is_omitted(model: Any) -> None:
    """``now_mono_ns=None`` must never skip the freshness check."""

    clock = {"value": 0}
    buffer = KinematicTreeBuffer(model, clock_ns=lambda: clock["value"])
    buffer.update(joint_state(SEED), 0)
    assert buffer.lookup_transform(BASE_FRAME, TIP_FRAME).shape == (4, 4)
    assert buffer.latest_positions(JOINT_NAMES)[0] == pytest.approx(SEED[0])

    clock["value"] = 1_000_000_000
    with pytest.raises(StaleRobotStateError):
        buffer.lookup_transform(BASE_FRAME, TIP_FRAME)
    with pytest.raises(StaleRobotStateError):
        buffer.latest_positions(JOINT_NAMES)

    # The same clock also bounds how far back an explicit ``at_mono_ns`` may reach.
    buffer.update(joint_state(SEED), 100_000_000)
    clock["value"] = 5_000_000_000
    with pytest.raises(StaleRobotStateError):
        buffer.lookup_transform(BASE_FRAME, TIP_FRAME, at_mono_ns=100_000_000)


def test_default_clock_is_validated_and_overridable(model: Any) -> None:
    with pytest.raises(TypeError):
        KinematicTreeBuffer(model, clock_ns=None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        KinematicTreeBuffer(model, clock_ns=7)  # type: ignore[arg-type]

    # An explicit ``now_mono_ns`` still wins over the injected clock.
    buffer = KinematicTreeBuffer(model, clock_ns=lambda: 10_000_000_000)
    buffer.update(joint_state(SEED), 0)
    assert buffer.lookup_transform(BASE_FRAME, TIP_FRAME, now_mono_ns=0).shape == (4, 4)
    assert buffer.latest_positions(JOINT_NAMES, now_mono_ns=0)[0] == pytest.approx(SEED[0])


def test_boundary_clamp_within_gap(model: Any) -> None:
    buffer = KinematicTreeBuffer(model)
    buffer.update(joint_state(SEED), 1_000_000_000)
    buffer.update(joint_state(np.array(SEED) + 0.01), 1_050_000_000)
    oldest = buffer.lookup_transform(
        BASE_FRAME, TIP_FRAME, at_mono_ns=1_000_000_000, now_mono_ns=1_050_000_000
    )
    before = buffer.lookup_transform(
        BASE_FRAME,
        TIP_FRAME,
        at_mono_ns=950_000_000,
        max_age_ns=200_000_000,
        now_mono_ns=1_050_000_000,
    )
    np.testing.assert_allclose(before, oldest, atol=1e-12)
    latest = buffer.lookup_transform(
        BASE_FRAME, TIP_FRAME, now_mono_ns=1_050_000_000
    )
    after = buffer.lookup_transform(
        BASE_FRAME,
        TIP_FRAME,
        at_mono_ns=1_060_000_000,
        max_age_ns=200_000_000,
        now_mono_ns=1_060_000_000,
    )
    np.testing.assert_allclose(after, latest, atol=1e-12)
    # Outside min(max_age_ns, max_interp_gap_ns) the request must be rejected.
    with pytest.raises(StaleRobotStateError):
        buffer.lookup_transform(
            BASE_FRAME,
            TIP_FRAME,
            at_mono_ns=800_000_000,
            max_age_ns=200_000_000,
            now_mono_ns=1_050_000_000,
        )


def test_update_validation(model: Any) -> None:
    buffer = KinematicTreeBuffer(model)
    with pytest.raises(ValueError):
        buffer.update(joint_state([]), 0)
    with pytest.raises(ValueError):
        buffer.update(
            JointState(
                name=list(JOINT_NAMES),
                position=[0.0, 0.0, 0.0, 0.0, 0.0, float("nan")],
            ),
            0,
        )
    with pytest.raises(ValueError):
        buffer.update(
            JointState(
                name=list(JOINT_NAMES),
                position=[0.0] * 6,
                velocity=[0.0, 0.0, 0.0, 0.0, 0.0, float("inf")],
            ),
            0,
        )
    assert buffer.update(joint_state(SEED), 10) == 1
    assert buffer.update(joint_state(SEED), 10) == 2
    with pytest.raises(ValueError):
        buffer.update(joint_state(SEED), 5)


def test_buffer_prunes_history(model: Any) -> None:
    buffer = KinematicTreeBuffer(
        model, history_duration_ns=100_000_000, max_frames=2
    )
    buffer.update(joint_state(SEED), 0)
    buffer.update(joint_state(SEED), 50_000_000)
    buffer.update(joint_state(SEED), 200_000_000)
    assert buffer.sample_count == 1
    with pytest.raises(StaleRobotStateError):
        buffer.lookup_transform(
            BASE_FRAME,
            TIP_FRAME,
            at_mono_ns=0,
            max_age_ns=1_000_000_000,
            now_mono_ns=200_000_000,
        )


def test_latest_positions_and_stationary(model: Any) -> None:
    buffer = KinematicTreeBuffer(model)
    base = np.zeros(6, dtype=np.float64)
    increments = np.array([0.0001, 0.0002, 0.0003, 0.0004, 0.0005, 0.0006])
    buffer.update(joint_state(base), 0)
    buffer.update(joint_state(base + increments), 50_000_000)
    buffer.update(joint_state(base + 2.0 * increments), 100_000_000)

    positions = buffer.latest_positions(
        tuple(reversed(JOINT_NAMES)), now_mono_ns=100_000_000
    )
    assert positions[0] == pytest.approx(2.0 * increments[5])
    assert positions[-1] == pytest.approx(2.0 * increments[0])
    with pytest.raises(KeyError):
        buffer.latest_positions(("joint9",), now_mono_ns=100_000_000)
    with pytest.raises(StaleRobotStateError):
        buffer.latest_positions(JOINT_NAMES, now_mono_ns=1_000_000_000)

    assert (
        buffer.is_stationary(
            JOINT_NAMES, now_mono_ns=100_000_000, window_ns=60_000_000
        )
        is True
    )
    # The explicit velocity channel wins over the finite difference.
    buffer.update(
        JointState(
            name=list(JOINT_NAMES),
            position=[float(value) for value in base + 2.0 * increments],
            velocity=[1.0] * 6,
        ),
        150_000_000,
    )
    assert (
        buffer.is_stationary(
            JOINT_NAMES, now_mono_ns=150_000_000, window_ns=60_000_000
        )
        is False
    )
    # A too-short history or a single sample cannot certify stillness.
    fresh = KinematicTreeBuffer(model)
    fresh.update(joint_state(base), 0)
    assert fresh.is_stationary(JOINT_NAMES, now_mono_ns=0, window_ns=60_000_000) is False
    assert fresh.is_stationary(JOINT_NAMES, now_mono_ns=1_000_000_000) is False


def test_is_stationary_rejects_fast_motion(model: Any) -> None:
    buffer = KinematicTreeBuffer(model)
    base = np.zeros(6, dtype=np.float64)
    buffer.update(joint_state(base), 0)
    buffer.update(joint_state(base + 0.05), 50_000_000)
    buffer.update(joint_state(base + 0.1), 100_000_000)
    assert buffer.is_stationary(JOINT_NAMES, now_mono_ns=100_000_000) is False
    with pytest.raises(ValueError):
        buffer.is_stationary((), now_mono_ns=100_000_000)


def test_measured_angles_outside_urdf_limits_with_extra_proprio_joints(
    model: Any, group: Any
) -> None:
    """Real joint encoders may rest a few milliradians outside the nominal limits.

    ``can1`` reads ``joint2 = -0.0375`` and ``joint3 = +0.0265`` near home while
    the URDF declares ``joint2 >= 0`` and ``joint3 <= 0``; the proprioceptive
    state additionally carries gripper channels that are not URDF joints at all.
    """

    names = (*JOINT_NAMES, "right_gripper", "left_gripper")
    position = (
        SEED[0],
        -0.0375,  # below the nominal joint2 lower limit of 0.0
        0.03,  # above the nominal joint3 upper limit of 0.0
        SEED[3],
        SEED[4],
        SEED[5],
        0.0,
        0.0,
    )
    state = JointState(name=list(names), position=list(position))
    buffer = KinematicTreeBuffer(model)
    assert buffer.update(state, 1_000_000) == 1
    assert buffer.update(state, 61_000_000) == 2

    # Forward kinematics must use the raw measured angles, never a projection.
    transform = buffer.lookup_transform(BASE_FRAME, TIP_FRAME, now_mono_ns=61_000_000)
    assert transform.shape == (4, 4)
    assert np.all(np.isfinite(transform))
    np.testing.assert_allclose(
        transform, group.forward(position[: len(JOINT_NAMES)]), atol=1e-12
    )

    # Extra proprioceptive channels are buffered and queryable.
    latest = buffer.latest_positions(names, now_mono_ns=61_000_000)
    assert latest[1] == pytest.approx(-0.0375)
    assert latest[2] == pytest.approx(0.03)
    assert latest[6] == pytest.approx(0.0)
    assert latest[7] == pytest.approx(0.0)
    assert (
        buffer.is_stationary(names, now_mono_ns=61_000_000, window_ns=60_000_000)
        is True
    )


# ----------------------------------------------------- stationary window anchoring


def test_is_stationary_anchors_the_window_on_the_latest_sample(model: Any) -> None:
    """A fresh-but-old state must keep its whole 60 ms window.

    A sensor gateway may serialise a multi-megabyte camera frame at 15 Hz, so the newest
    proprioceptive state is legitimately 45-80 ms old while ``max_age_ns`` (200 ms) still
    certifies it as live. Anchoring the window on ``now_mono_ns`` shrinks the covered
    span to ``60 ms - age`` and rejects a completely still robot.
    """

    buffer = KinematicTreeBuffer(model)
    still = np.zeros(6, dtype=np.float64)
    for received_ns in (0, 20_000_000, 40_000_000, 60_000_000):
        buffer.update(joint_state(still), received_ns)

    assert (
        buffer.is_stationary(
            JOINT_NAMES,
            now_mono_ns=135_000_000,
            window_ns=60_000_000,
            max_age_ns=200_000_000,
        )
        is True
    )
    # 205 ms of age exceeds max_age_ns: freshness, not the anchor, must reject it.
    assert (
        buffer.is_stationary(
            JOINT_NAMES,
            now_mono_ns=265_000_000,
            window_ns=60_000_000,
            max_age_ns=200_000_000,
        )
        is False
    )


def test_is_stationary_keeps_a_sample_straddling_the_window_horizon(model: Any) -> None:
    """Samples at 0 ms and 65 ms still cover a full 60 ms window."""

    buffer = KinematicTreeBuffer(model)
    still = np.zeros(6, dtype=np.float64)
    buffer.update(joint_state(still), 0)
    buffer.update(joint_state(still), 65_000_000)
    assert (
        buffer.is_stationary(
            JOINT_NAMES,
            now_mono_ns=80_000_000,
            window_ns=60_000_000,
            max_age_ns=200_000_000,
        )
        is True
    )
    # The anchor is inspected like any other window sample.
    moving = KinematicTreeBuffer(model)
    moving.update(
        JointState(
            name=list(JOINT_NAMES),
            position=[0.0] * 6,
            velocity=[0.08, 0.0, 0.0, 0.0, 0.0, 0.0],
        ),
        0,
    )
    moving.update(joint_state(still), 65_000_000)
    assert (
        moving.is_stationary(
            JOINT_NAMES,
            now_mono_ns=80_000_000,
            window_ns=60_000_000,
            max_age_ns=200_000_000,
        )
        is False
    )
    # Freshness is still enforced on the newest sample.
    assert (
        buffer.is_stationary(
            JOINT_NAMES,
            now_mono_ns=280_000_000,
            window_ns=60_000_000,
            max_age_ns=200_000_000,
        )
        is False
    )


def test_is_stationary_ignores_dual_bus_sub_millisecond_bursts(model: Any) -> None:
    """``can0`` + ``can1`` bursts 0.2 ms apart must not read as 0.1 rad/s.

    Two 50 Hz CAN buses ticking on a 20 ms timer emit paired proprioceptive state
    messages ~0.2 ms apart every 20 ms. A one-LSB (0.001 deg)
    encoder toggle differentiated across that 0.2 ms gap is amplified 100x, so the
    estimate is always taken against a reference at least 10 ms old.
    """

    base = np.zeros(6, dtype=np.float64)
    toggle = np.zeros(6, dtype=np.float64)
    toggle[0] = 0.00002
    timestamps_ns = (
        0,
        200_000,
        20_000_000,
        20_200_000,
        40_000_000,
        40_200_000,
        60_000_000,
        60_200_000,
    )
    toggled = (
        base,
        base + toggle,
        base,
        base + toggle,
        base,
        base + toggle,
        base,
        base + toggle,
    )
    buffer = KinematicTreeBuffer(model)
    for received_ns, position in zip(timestamps_ns, toggled, strict=True):
        buffer.update(joint_state(position), received_ns)

    # Differencing consecutive samples would report 0.1 rad/s on every burst frame.
    assert (
        buffer.is_stationary(
            JOINT_NAMES,
            now_mono_ns=60_200_000,
            window_ns=40_000_000,
            max_abs_velocity=0.002,
        )
        is True
    )

    # The opening burst has no 10 ms old reference yet, so it only leaves the window
    # after the cadence fills; a flat opening burst certifies the full 60 ms window.
    opening = KinematicTreeBuffer(model)
    flat_start = (
        base,
        base,
        base,
        base + toggle,
        base,
        base + toggle,
        base,
        base + toggle,
    )
    for received_ns, position in zip(timestamps_ns, flat_start, strict=True):
        opening.update(joint_state(position), received_ns)
    assert (
        opening.is_stationary(
            JOINT_NAMES,
            now_mono_ns=60_200_000,
            window_ns=60_000_000,
            max_abs_velocity=0.002,
        )
        is True
    )


# ----------------------------------------------------- stationary_since_ns


def test_is_stationary_rejects_moving_anchor_before_late_burst(model: Any) -> None:
    """Multiple still samples clustered near ``end`` must still inspect the pre-horizon anchor."""

    buffer = KinematicTreeBuffer(model)
    buffer.update(
        JointState(name=list(JOINT_NAMES), position=[0.0] * 6, velocity=[1.5] * 6),
        0,
    )
    buffer.update(
        JointState(name=list(JOINT_NAMES), position=[0.0] * 6, velocity=[0.0] * 6),
        99_500_000,
    )
    buffer.update(
        JointState(name=list(JOINT_NAMES), position=[0.0] * 6, velocity=[0.0] * 6),
        100_000_000,
    )

    assert (
        buffer.is_stationary(
            JOINT_NAMES, now_mono_ns=100_000_000, window_ns=60_000_000
        )
        is False
    )
    assert (
        buffer.stationary_since_ns(
            JOINT_NAMES, now_mono_ns=100_000_000, window_ns=60_000_000
        )
        is None
    )

    settled = KinematicTreeBuffer(model)
    settled.update(
        JointState(name=list(JOINT_NAMES), position=[0.0] * 6, velocity=[0.0] * 6),
        0,
    )
    settled.update(
        JointState(name=list(JOINT_NAMES), position=[0.0] * 6, velocity=[0.0] * 6),
        99_500_000,
    )
    settled.update(
        JointState(name=list(JOINT_NAMES), position=[0.0] * 6, velocity=[0.0] * 6),
        100_000_000,
    )
    assert (
        settled.is_stationary(
            JOINT_NAMES, now_mono_ns=100_000_000, window_ns=60_000_000
        )
        is True
    )
    since = settled.stationary_since_ns(
        JOINT_NAMES, now_mono_ns=100_000_000, window_ns=60_000_000
    )
    assert since == 0
    assert since <= 100_000_000 - 60_000_000


def test_stationary_since_returns_the_earliest_unbroken_still_instant(model: Any) -> None:
    """A settled robot reports the first sample of its whole still run."""

    buffer = KinematicTreeBuffer(model)
    still = np.zeros(6, dtype=np.float64)
    for received_ns in (0, 20_000_000, 40_000_000, 60_000_000, 80_000_000, 100_000_000):
        buffer.update(joint_state(still), received_ns)

    start = buffer.stationary_since_ns(
        JOINT_NAMES,
        now_mono_ns=150_000_000,
        window_ns=80_000_000,
        max_abs_velocity=0.01,
        max_age_ns=200_000_000,
    )

    # The run is unbroken back to the oldest buffered sample, which is also well before
    # ``end - window`` (100 ms - 80 ms = 20 ms).
    assert start == 0
    assert start <= 100_000_000 - 80_000_000


def test_stationary_since_requires_the_certified_window(model: Any) -> None:
    """A fresh buffer, a stale buffer and a moving arm never certify an instant."""

    empty = KinematicTreeBuffer(model)
    assert (
        empty.stationary_since_ns(JOINT_NAMES, now_mono_ns=0, window_ns=80_000_000)
        is None
    )

    still = np.zeros(6, dtype=np.float64)
    fresh = KinematicTreeBuffer(model)
    fresh.update(joint_state(still), 0)
    fresh.update(joint_state(still), 20_000_000)
    # Only 20 ms of history cannot cover an 80 ms window.
    assert (
        fresh.stationary_since_ns(
            JOINT_NAMES, now_mono_ns=20_000_000, window_ns=80_000_000
        )
        is None
    )

    moving = KinematicTreeBuffer(model)
    moving.update(
        JointState(name=list(JOINT_NAMES), position=[0.0] * 6, velocity=[1.0] * 6),
        0,
    )
    moving.update(
        JointState(name=list(JOINT_NAMES), position=[0.0] * 6, velocity=[0.0] * 6),
        100_000_000,
    )
    # The newest sample is still, but the window still contains the moving one.
    assert (
        moving.stationary_since_ns(
            JOINT_NAMES, now_mono_ns=100_000_000, window_ns=80_000_000
        )
        is None
    )

    # Freshness is enforced exactly like ``is_stationary``: 300 ms of age is stale.
    assert (
        fresh.stationary_since_ns(
            JOINT_NAMES,
            now_mono_ns=320_000_000,
            window_ns=80_000_000,
            max_age_ns=200_000_000,
        )
        is None
    )


def test_stationary_since_resets_after_a_velocity_spike(model: Any) -> None:
    """A single fast frame inside the window pushes the certified instant forward."""

    buffer = KinematicTreeBuffer(model)
    still = np.zeros(6, dtype=np.float64)
    for received_ns in (0, 20_000_000, 40_000_000):
        buffer.update(joint_state(still), received_ns)
    # One 0.05 rad/s tick at 60 ms, then still again: the certified run restarts at 80 ms.
    buffer.update(
        JointState(
            name=list(JOINT_NAMES),
            position=[0.0] * 6,
            velocity=[0.05] * 6,
        ),
        60_000_000,
    )
    for received_ns in (80_000_000, 100_000_000, 120_000_000, 140_000_000, 160_000_000):
        buffer.update(joint_state(still), received_ns)

    start = buffer.stationary_since_ns(
        JOINT_NAMES,
        now_mono_ns=200_000_000,
        window_ns=80_000_000,
        max_abs_velocity=0.01,
        max_age_ns=200_000_000,
    )

    assert start == 80_000_000
    # ``t_stationary_start`` is always at or before ``end - window``.
    assert start <= 160_000_000 - 80_000_000

    # A 120 ms window anchored on the newest (160 ms) sample still contains the 60 ms
    # spike, so the whole window is not certifiable.
    assert (
        buffer.stationary_since_ns(
            JOINT_NAMES,
            now_mono_ns=200_000_000,
            window_ns=120_000_000,
            max_abs_velocity=0.01,
            max_age_ns=200_000_000,
        )
        is None
    )
    # With a 40 ms window the spike is outside the certified span, yet it still ends the
    # walk-back: the certified instant stays at the first post-spike sample.
    assert (
        buffer.stationary_since_ns(
            JOINT_NAMES,
            now_mono_ns=200_000_000,
            window_ns=40_000_000,
            max_abs_velocity=0.01,
            max_age_ns=200_000_000,
        )
        == 80_000_000
    )


def test_stationary_since_rejects_an_empty_joint_list(model: Any) -> None:
    buffer = KinematicTreeBuffer(model)
    buffer.update(joint_state(np.zeros(6, dtype=np.float64)), 0)
    buffer.update(joint_state(np.zeros(6, dtype=np.float64)), 20_000_000)
    with pytest.raises(ValueError):
        buffer.stationary_since_ns((), now_mono_ns=20_000_000)


def test_neutral_transforms_resolve_calibrated_frames(model: Any) -> None:
    """The neutral-configuration lookup resolves rigid wrist hand-eye transforms."""

    wrist = np.eye(4, dtype=np.float64)
    wrist[:3, 3] = np.array([0.02, -0.02, 0.03], dtype=np.float64)
    spec = CalibratedFrameSpec(
        frame_id="wrist_cam_optical",
        parent_frame=TIP_FRAME,
        nominal_from_urdf=False,
        delta_matrix=wrist,
    )
    buffer = KinematicTreeBuffer(model, (spec,))

    transforms = buffer.neutral_transforms()
    plain = KinematicTreeBuffer(model).neutral_transforms()

    assert set(plain).issubset(transforms)
    np.testing.assert_allclose(transforms[TIP_FRAME], plain[TIP_FRAME], atol=1e-12)
    np.testing.assert_allclose(
        transforms["wrist_cam_optical"], plain[TIP_FRAME] @ wrist, atol=1e-12
    )
    # The answer is the model neutral configuration, never the newest measured sample.
    buffer.update(joint_state(SEED), 1_000_000)
    np.testing.assert_allclose(
        buffer.neutral_transforms()[TIP_FRAME], plain[TIP_FRAME], atol=1e-12
    )
