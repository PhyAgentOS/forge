"""Time-interpolating joint-state buffer with calibrated frame resolution.

The buffer keeps a short ring of globally stamped :class:`forge_msgs.JointState`
samples. A lookup re-runs whole-body Pinocchio forward kinematics at the
requested capture instant (optionally interpolating between two adjacent
samples) and then resolves the configured :class:`CalibratedFrameSpec` chain, so
a point cloud captured mid-motion is never resolved against a mismatched,
"latest" joint configuration.
"""

from __future__ import annotations

import bisect
import importlib
import itertools
import math
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from numbers import Real
from typing import Any

import numpy as np

from .calibrated_frames import CalibratedFrameSpec

try:
    from forge_msgs import JointState as _ForgeJointState
except ImportError:  # pragma: no cover
    _ForgeJointState = None

try:  # pragma: no cover - exercised only when the Pinocchio backend is absent.
    pin: Any = importlib.import_module("pinocchio")
except ImportError:  # pragma: no cover
    pin = None

_NS_PER_S = 1_000_000_000
# A dual-bus controller gateway may forward two 50 Hz CAN buses (``can0`` + ``can1``,
# each ticking on a 20 ms timer) as two proprioceptive state messages only a few hundred
# microseconds apart. Differencing across that sub-millisecond gap amplifies a one-LSB
# encoder toggle by ~100x, so a finite difference is always taken against a reference
# sample at least half a servo period old.
_MIN_VELOCITY_DIFF_NS = 10_000_000
_MAX_VELOCITY_DIFF_NS = 500_000_000
_MIN_HISTORY_NS = 1
_MIN_MAX_FRAMES = 2


class StaleRobotStateError(RuntimeError):
    """No buffered joint state can answer the request with the required freshness."""


def _as_ns(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field} must be an integer nanosecond timestamp")
    if value < 0:
        raise ValueError(f"{field} must be non-negative")
    return value


def _wrap_angle(angle: float) -> float:
    return (angle + math.pi) % (2.0 * math.pi) - math.pi


def _mimic_joint_names(model: Any) -> frozenset[str]:
    """Return URDF mimic joint names, when the model exposes its joint table."""

    joints = getattr(model, "_joints", None)
    if not isinstance(joints, dict):
        return frozenset()
    return frozenset(
        str(name)
        for name, joint in joints.items()
        if getattr(joint, "mimic_joint", None) is not None
    )


def _is_mimic_joint(name: str, joint: Any, mimic_names: frozenset[str]) -> bool:
    if name in mimic_names:
        return True
    shortname = getattr(joint, "shortname", None)
    return callable(shortname) and "mimic" in str(shortname()).lower()


@dataclass(frozen=True, slots=True)
class _Sample:
    """One immutable buffered joint state."""

    received_mono_ns: int
    configuration: np.ndarray
    positions: dict[str, float]
    velocities: dict[str, float]


class KinematicTreeBuffer:
    """Bounded joint-state history that resolves ``T_target_source`` on demand.

    Freshness is enforced against an injectable monotonic clock (default
    :func:`time.monotonic_ns`), never against an implicit "no timestamp" path: a caller
    that omits ``now_mono_ns`` still gets ``max_age_ns`` enforced, so a stale cache can
    never be mistaken for a live robot state.
    """

    def __init__(
        self,
        model: Any,
        calibrated_frames: Sequence[CalibratedFrameSpec] = (),
        *,
        history_duration_ns: int = 2_000_000_000,
        max_frames: int = 256,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        if pin is None:
            raise ImportError("pinocchio is required to construct a KinematicTreeBuffer")
        pin_model = getattr(model, "_model", None)
        if pin_model is None:
            raise TypeError("model must be a forge_kinematics.RobotModel")
        if not callable(clock_ns):
            raise TypeError("clock_ns must be callable")
        history_duration_ns = _as_ns(history_duration_ns, "history_duration_ns")
        if history_duration_ns < _MIN_HISTORY_NS:
            raise ValueError("history_duration_ns must be greater than zero")
        if isinstance(max_frames, bool) or not isinstance(max_frames, int):
            raise TypeError("max_frames must be an integer")
        if max_frames < _MIN_MAX_FRAMES:
            raise ValueError(f"max_frames must be at least {_MIN_MAX_FRAMES}")
        frames = tuple(calibrated_frames)
        for frame in frames:
            if not isinstance(frame, CalibratedFrameSpec):
                raise TypeError("calibrated_frames must contain CalibratedFrameSpec values")
        self._model = model
        self._pin_model = pin_model
        self._data = pin_model.createData()
        self._frame_ids = {
            frame.name: index for index, frame in enumerate(pin_model.frames)
        }
        self._specs = self._validated_specs(frames)
        self._known_frames = frozenset(self._frame_ids).union(
            spec.frame_id for spec in self._specs
        )
        # Precompute the Pinocchio configuration slot of every independent joint
        # (1-DoF scalars and 2-parameter S^1 cos/sin pairs). Extra proprioceptive
        # joints that are not part of the URDF (for example gripper encoders) are
        # kept in the samples but never enter whole-body forward kinematics.
        mimic_names = _mimic_joint_names(model)
        slots: dict[str, tuple[int, int]] = {}
        continuous: set[str] = set()
        for name in pin_model.names:
            label = str(name)
            if label == "universe":  # the fixed-base root carries no state.
                continue
            joint = pin_model.joints[pin_model.getJointId(label)]
            nq = int(joint.nq)
            if nq not in (1, 2) or _is_mimic_joint(label, joint, mimic_names):
                continue
            slots[label] = (int(joint.idx_q), nq)
            if nq == 2:
                continuous.add(label)
        self._joint_slots = slots
        self._continuous_joints = frozenset(continuous)
        self._so2_offsets = tuple(sorted(idx_q for idx_q, nq in slots.values() if nq == 2))
        neutral = getattr(model, "_neutral_q", None)
        self._neutral_configuration = np.array(
            pin.neutral(pin_model) if neutral is None else neutral,
            dtype=np.float64,
            copy=True,
        )
        if self._neutral_configuration.shape != (int(pin_model.nq),) or not np.all(
            np.isfinite(self._neutral_configuration)
        ):
            raise ValueError("model neutral configuration is invalid")
        self._history_duration_ns = history_duration_ns
        self._max_frames = max_frames
        self._clock_ns = clock_ns
        self._samples: deque[_Sample] = deque()
        self._version = 0

    # ------------------------------------------------------------------ setup

    def _validated_specs(
        self, specs: tuple[CalibratedFrameSpec, ...]
    ) -> tuple[CalibratedFrameSpec, ...]:
        known = set(self._frame_ids)
        calibrated: set[str] = set()
        for index, spec in enumerate(specs):
            if spec.frame_id in calibrated:
                raise ValueError(f"duplicate calibrated frame_id {spec.frame_id!r}")
            if spec.parent_frame == spec.frame_id:
                raise ValueError(
                    f"calibrated frame {spec.frame_id!r} cannot be its own parent"
                )
            if spec.parent_frame not in known:
                reserved_later = any(
                    other.frame_id == spec.parent_frame for other in specs[index + 1 :]
                )
                if reserved_later:
                    raise ValueError(
                        f"calibrated frame {spec.frame_id!r} references later frame "
                        f"{spec.parent_frame!r}; order the chain parent-first to keep "
                        "it acyclic"
                    )
                raise ValueError(
                    f"calibrated frame {spec.frame_id!r} has unknown parent_frame "
                    f"{spec.parent_frame!r}"
                )
            if spec.nominal_from_urdf and spec.frame_id not in self._frame_ids:
                raise ValueError(
                    f"calibrated frame {spec.frame_id!r} is not a URDF frame; "
                    "nominal_from_urdf=True requires an existing frame"
                )
            if not spec.nominal_from_urdf and spec.frame_id in self._frame_ids:
                raise ValueError(
                    f"calibrated frame {spec.frame_id!r} collides with a URDF frame; "
                    "set nominal_from_urdf=True to apply a residual instead"
                )
            calibrated.add(spec.frame_id)
            known.add(spec.frame_id)
        return specs

    # -------------------------------------------------------------- properties

    @property
    def model(self) -> Any:
        """The ``forge_kinematics`` model this buffer is bound to."""

        return self._model

    @property
    def version(self) -> int:
        """Monotonically increasing count of successfully buffered samples."""

        return self._version

    @property
    def sample_count(self) -> int:
        return len(self._samples)

    @property
    def history_duration_ns(self) -> int:
        return self._history_duration_ns

    @property
    def max_frames(self) -> int:
        return self._max_frames

    def frame_names(self) -> tuple[str, ...]:
        """Every frame name resolvable through :meth:`lookup_transform`."""

        return tuple(sorted(self._known_frames))

    # ------------------------------------------------------------------ update

    def update(self, state: Any, received_mono_ns: int) -> int:
        """Buffer one joint state and return the new monotonic version."""

        if _ForgeJointState is not None:
            if not isinstance(state, _ForgeJointState):
                raise TypeError("state must be a forge_msgs.JointState")
        elif not all(hasattr(state, attr) for attr in ("name", "position", "velocity")):
            raise TypeError("state must be a forge_msgs.JointState")
        received = _as_ns(received_mono_ns, "received_mono_ns")
        names = tuple(state.name)
        if len(set(names)) != len(names):
            raise ValueError("joint state names must be unique")
        positions = np.asarray(state.position, dtype=np.float64)
        if positions.ndim != 1 or positions.shape != (len(names),):
            raise ValueError("joint state position must match the joint name count")
        if positions.size == 0:
            raise ValueError("joint state position must not be empty")
        if not np.all(np.isfinite(positions)):
            raise ValueError("joint state position must be finite")
        velocities = np.asarray(state.velocity, dtype=np.float64)
        if velocities.size > 0:
            if velocities.ndim != 1 or velocities.shape != (len(names),):
                raise ValueError("joint state velocity must match the joint name count")
            if not np.all(np.isfinite(velocities)):
                raise ValueError("joint state velocity must be finite")
        if self._samples and received < self._samples[-1].received_mono_ns:
            raise ValueError("received_mono_ns must be monotonically non-decreasing")
        position_by_name = {
            name: float(value)
            for name, value in zip(names, positions, strict=True)
        }
        configuration = self._configuration(position_by_name)
        if velocities.size > 0:
            velocity_by_name = {
                name: float(value)
                for name, value in zip(names, velocities, strict=True)
            }
        else:
            velocity_by_name = self._finite_difference(position_by_name, received)
        self._samples.append(
            _Sample(
                received_mono_ns=received,
                configuration=configuration,
                positions=position_by_name,
                velocities=velocity_by_name,
            )
        )
        self._prune(received)
        self._version += 1
        return self._version

    def _configuration(self, positions: dict[str, float]) -> np.ndarray:
        """Write measured joint angles into the model neutral configuration.

        Nominal URDF limits are deliberately *not* enforced here: real encoders
        legitimately read a few milliradians outside the vendor soft limits, and
        projecting those readings would silently corrupt every point cloud
        lookup. Joints that are not part of ``Pinocchio`` (extra proprioceptive
        channels such as gripper encoders) stay in the sample dictionaries and
        are ignored for forward kinematics.
        """

        configuration = self._neutral_configuration.copy()
        for name, value in positions.items():
            slot = self._joint_slots.get(name)
            if slot is None:
                continue
            idx_q, nq = slot
            if nq == 2:
                configuration[idx_q] = math.cos(value)
                configuration[idx_q + 1] = math.sin(value)
            else:
                configuration[idx_q] = value
        if not np.all(np.isfinite(configuration)):
            raise ValueError("joint state produced a non-finite configuration")
        return configuration

    def _finite_difference(
        self, positions: dict[str, float], received_mono_ns: int
    ) -> dict[str, float]:
        """Estimate velocities against a buffered reference at least 10 ms older.

        The newest sample is skipped whenever it is younger than
        :data:`_MIN_VELOCITY_DIFF_NS`: the two CAN buses of a dual-arm cell arrive a
        few hundred microseconds apart and differencing across that gap amplifies a
        one-LSB encoder toggle by two orders of magnitude. While the buffer is still
        filling, or when every sample is younger than the floor, the newest sample is
        used; a non-positive or absurdly wide interval yields a still estimate.
        """

        zeros = dict.fromkeys(positions, 0.0)
        if not self._samples:
            return zeros
        reference = self._velocity_reference(received_mono_ns)
        dt_ns = received_mono_ns - reference.received_mono_ns
        if dt_ns <= 0 or dt_ns > _MAX_VELOCITY_DIFF_NS:
            return zeros
        dt_s = dt_ns / _NS_PER_S
        velocities: dict[str, float] = {}
        for name, value in positions.items():
            prior = reference.positions.get(name)
            if prior is None:
                velocities[name] = 0.0
                continue
            delta = value - prior
            if name in self._continuous_joints:
                delta = _wrap_angle(delta)
            velocities[name] = delta / dt_s
        return velocities

    def _velocity_reference(self, received_mono_ns: int) -> _Sample:
        """Newest buffered sample at least :data:`_MIN_VELOCITY_DIFF_NS` older."""

        for sample in reversed(self._samples):
            if received_mono_ns - sample.received_mono_ns >= _MIN_VELOCITY_DIFF_NS:
                return sample
        return self._samples[-1]

    def _prune(self, received_mono_ns: int) -> None:
        horizon = received_mono_ns - self._history_duration_ns
        while self._samples and self._samples[0].received_mono_ns < horizon:
            self._samples.popleft()
        while len(self._samples) > self._max_frames:
            self._samples.popleft()

    # ------------------------------------------------------------------ lookup

    def lookup_transform(
        self,
        target_frame: str,
        source_frame: str,
        *,
        at_mono_ns: int | None = None,
        max_age_ns: int = 200_000_000,
        max_interp_gap_ns: int = 100_000_000,
        now_mono_ns: int | None = None,
    ) -> np.ndarray:
        """Return ``T_target_source`` as a 4x4 ``float64`` matrix.

        ``now_mono_ns=None`` falls back to the injected monotonic clock, so
        ``max_age_ns`` is still enforced for callers that never pass a timestamp.
        """

        self._require_frame(target_frame)
        self._require_frame(source_frame)
        max_age = _as_ns(max_age_ns, "max_age_ns")
        max_gap = _as_ns(max_interp_gap_ns, "max_interp_gap_ns")
        now = self._now_ns(now_mono_ns)
        at = None if at_mono_ns is None else _as_ns(at_mono_ns, "at_mono_ns")
        configuration = self._configuration_at(at, now, max_age, max_gap)
        transforms = self._root_transforms(configuration)
        target = transforms[target_frame]
        source = transforms[source_frame]
        relative = np.eye(4, dtype=np.float64)
        target_rotation = target[:3, :3]
        relative[:3, :3] = target_rotation.T @ source[:3, :3]
        relative[:3, 3] = target_rotation.T @ (source[:3, 3] - target[:3, 3])
        return relative

    def _require_frame(self, name: object) -> str:
        if not isinstance(name, str):
            raise TypeError("frame names must be strings")
        if name not in self._known_frames:
            raise KeyError(f"unknown frame {name!r}; known frames: {len(self._known_frames)}")
        return name

    def _now_ns(self, now_mono_ns: int | None) -> int:
        """Return the reference instant, defaulting to the injected monotonic clock.

        The default is deliberately *not* "no timestamp": freshness must be enforced even
        when the caller omits the reference instant, otherwise a stale cache reads as live.
        """

        if now_mono_ns is None:
            return _as_ns(self._clock_ns(), "clock_ns()")
        return _as_ns(now_mono_ns, "now_mono_ns")

    def _configuration_at(
        self,
        at_mono_ns: int | None,
        now_mono_ns: int,
        max_age_ns: int,
        max_interp_gap_ns: int,
    ) -> np.ndarray:
        if not self._samples:
            raise StaleRobotStateError("no joint state has been buffered yet")
        if at_mono_ns is None:
            latest = self._samples[-1]
            age = now_mono_ns - latest.received_mono_ns
            if age > max_age_ns or age < -max_age_ns:
                raise StaleRobotStateError(
                    f"latest joint state is {age} ns away from now, "
                    f"tolerance is {max_age_ns} ns"
                )
            return latest.configuration
        if now_mono_ns - at_mono_ns > self._history_duration_ns:
            raise StaleRobotStateError(
                f"at_mono_ns is older than the {self._history_duration_ns} ns history window"
            )
        samples = list(self._samples)
        times = [sample.received_mono_ns for sample in samples]
        index = bisect.bisect_left(times, at_mono_ns)
        if index < len(samples) and times[index] == at_mono_ns:
            return samples[index].configuration
        lower = None if index == 0 else samples[index - 1]
        upper = None if index >= len(samples) else samples[index]
        if lower is None:
            assert upper is not None
            distance = upper.received_mono_ns - at_mono_ns
            if distance > min(max_age_ns, max_interp_gap_ns):
                raise StaleRobotStateError(
                    f"at_mono_ns is {distance} ns before the oldest buffered sample"
                )
            return upper.configuration
        if upper is None:
            distance = at_mono_ns - lower.received_mono_ns
            if distance > min(max_age_ns, max_interp_gap_ns):
                raise StaleRobotStateError(
                    f"at_mono_ns is {distance} ns after the latest buffered sample"
                )
            return lower.configuration
        nearest = min(at_mono_ns - lower.received_mono_ns, upper.received_mono_ns - at_mono_ns)
        if nearest > max_age_ns:
            raise StaleRobotStateError(
                f"nearest buffered sample is {nearest} ns away, tolerance is {max_age_ns} ns"
            )
        gap = upper.received_mono_ns - lower.received_mono_ns
        if gap > max_interp_gap_ns:
            raise StaleRobotStateError(
                f"adjacent samples are {gap} ns apart, interpolation limit is "
                f"{max_interp_gap_ns} ns"
            )
        alpha = (at_mono_ns - lower.received_mono_ns) / gap
        return self._interpolate(lower.configuration, upper.configuration, alpha)

    def _interpolate(
        self, start: np.ndarray, end: np.ndarray, alpha: float
    ) -> np.ndarray:
        configuration = (1.0 - alpha) * start + alpha * end
        for offset in self._so2_offsets:
            start_angle = math.atan2(float(start[offset + 1]), float(start[offset]))
            end_angle = math.atan2(float(end[offset + 1]), float(end[offset]))
            angle = start_angle + alpha * _wrap_angle(end_angle - start_angle)
            configuration[offset] = math.cos(angle)
            configuration[offset + 1] = math.sin(angle)
        return configuration

    def neutral_transforms(self) -> dict[str, np.ndarray]:
        """Return every resolvable frame transform at the model neutral configuration.

        A wrist camera and the TCP are both rigidly mounted on the last arm link, so the
        hand-eye transform ``T_tcp_wrist`` between them is independent of the measured joint
        state and can be resolved once from the neutral configuration.
        """

        return self._root_transforms(self._neutral_configuration.copy())

    def _root_transforms(self, configuration: np.ndarray) -> dict[str, np.ndarray]:
        pin.framesForwardKinematics(self._pin_model, self._data, configuration)
        pin.updateFramePlacements(self._pin_model, self._data)
        transforms = {
            name: np.array(self._data.oMf[index].homogeneous, dtype=np.float64, copy=True)
            for name, index in self._frame_ids.items()
        }
        for spec in self._specs:
            parent = spec.frame_id if spec.nominal_from_urdf else spec.parent_frame
            transforms[spec.frame_id] = transforms[parent] @ spec.delta_matrix
        return transforms

    # --------------------------------------------------------- scalar readings

    def latest_positions(
        self,
        joint_names: Sequence[str],
        *,
        now_mono_ns: int | None = None,
        max_age_ns: int = 200_000_000,
    ) -> tuple[float, ...]:
        """Return fresh ordered joint positions for ``joint_names``.

        ``now_mono_ns=None`` falls back to the injected monotonic clock, so
        ``max_age_ns`` is still enforced for callers that never pass a timestamp.
        """

        names = tuple(joint_names)
        if not names:
            raise ValueError("joint_names must not be empty")
        max_age = _as_ns(max_age_ns, "max_age_ns")
        now = self._now_ns(now_mono_ns)
        if not self._samples:
            raise StaleRobotStateError("no joint state has been buffered yet")
        latest = self._samples[-1]
        age = now - latest.received_mono_ns
        if age > max_age or age < -max_age:
            raise StaleRobotStateError(
                f"latest joint state is {age} ns away from now, tolerance is {max_age} ns"
            )
        return tuple(self._position(latest, name) for name in names)

    def _position(self, sample: _Sample, name: object) -> float:
        if not isinstance(name, str):
            raise TypeError("joint names must be strings")
        value = sample.positions.get(name)
        if value is None:
            raise KeyError(f"joint {name!r} is not present in the buffered joint state")
        return value

    def is_stationary(
        self,
        joint_names: Sequence[str],
        *,
        now_mono_ns: int,
        window_ns: int = 60_000_000,
        max_abs_velocity: float = 0.02,
        max_age_ns: int = 200_000_000,
    ) -> bool:
        """Return whether every listed joint stayed still across the whole window.

        The window is anchored on the newest buffered sample, never on ``now_mono_ns``:
        while a sensor gateway serialises a multi-megabyte camera frame, the freshest
        proprioceptive state is legitimately 45-80 ms old under a 200 ms ``max_age_ns``,
        and slicing ``[now - window, now]`` shrinks the covered span to ``60 ms - age``
        and would reject a completely still robot for want of samples.
        """

        names = tuple(joint_names)
        if not names:
            raise ValueError("joint_names must not be empty")
        now = _as_ns(now_mono_ns, "now_mono_ns")
        window = _as_ns(window_ns, "window_ns")
        if window <= 0:
            raise ValueError("window_ns must be greater than zero")
        max_age = _as_ns(max_age_ns, "max_age_ns")
        if isinstance(max_abs_velocity, bool) or not isinstance(max_abs_velocity, Real):
            raise TypeError("max_abs_velocity must be a real number")
        threshold = float(max_abs_velocity)
        if not math.isfinite(threshold) or threshold < 0.0:
            raise ValueError("max_abs_velocity must be finite and non-negative")
        if not self._samples:
            return False
        end = self._samples[-1].received_mono_ns
        age = now - end
        if age < 0 or age > max_age:
            return False
        horizon = end - window
        if self._samples[0].received_mono_ns > horizon:
            return False
        overlapping = tuple(
            sample
            for sample in self._samples
            if horizon <= sample.received_mono_ns <= end
        )
        # A hole wider than both the freshness tolerance and the certified window
        # itself would mean the span was never observed continuously. Gaps inside the
        # window are always narrower than the window, so this guard never rejects the
        # denser cadence that a tighter ``max_age_ns`` legitimately permits.
        cadence_limit = max(max_age, window)
        if overlapping and overlapping[0].received_mono_ns > horizon:
            # Whenever the earliest sample inside ``[horizon, end]`` landed strictly
            # after ``horizon`` (regardless of how many burst samples arrived near
            # ``end``), prepend the newest sample just before ``horizon`` so the full
            # ``window_ns`` span is certified and ``stationary_since_ns`` is bounded by
            # ``end - window_ns``.
            anchor = next(
                (
                    sample
                    for sample in reversed(self._samples)
                    if sample.received_mono_ns < horizon
                ),
                None,
            )
            if (
                anchor is None
                or overlapping[0].received_mono_ns - anchor.received_mono_ns > cadence_limit
            ):
                return False
            overlapping = (anchor, *overlapping)
        if len(overlapping) < 2:
            return False
        if any(
            later.received_mono_ns - earlier.received_mono_ns > cadence_limit
            for earlier, later in itertools.pairwise(overlapping)
        ):
            return False
        return all(
            self._sample_is_still(sample, names, threshold) for sample in overlapping
        )

    @staticmethod
    def _sample_is_still(
        sample: _Sample, names: tuple[str, ...], threshold: float
    ) -> bool:
        """Report whether one buffered sample certifies every listed joint as still."""

        for name in names:
            velocity = sample.velocities.get(name)
            if velocity is None or not math.isfinite(velocity):
                return False
            if abs(velocity) > threshold:
                return False
        return True

    def stationary_since_ns(
        self,
        joint_names: Sequence[str],
        *,
        now_mono_ns: int,
        window_ns: int = 80_000_000,
        max_abs_velocity: float = 0.01,
        max_age_ns: int = 200_000_000,
    ) -> int | None:
        """Return the monotonic instant since which every listed joint has been still.

        The stillness window is certified first by :meth:`is_stationary` with exactly the
        same arguments, so a robot that is not provably at rest inside the window answers
        ``None`` rather than a bogus instant. The certified run is then extended backwards
        from the newest buffered sample across contiguous samples (a gap wider than
        ``max(max_age_ns, window_ns)`` ends the run) while every joint stays below
        ``max_abs_velocity``, and the earliest unbroken instant is returned.

        The result is always ``<= end - window_ns`` (``end`` is the newest buffered
        sample), which is what lets a wrist depth frame captured *before* it be rejected as
        a leftover, motion-blurred exposure from the braking phase rather than a clean
        post-stop observation.
        """

        if not self.is_stationary(
            joint_names,
            now_mono_ns=now_mono_ns,
            window_ns=window_ns,
            max_abs_velocity=max_abs_velocity,
            max_age_ns=max_age_ns,
        ):
            return None
        names = tuple(joint_names)
        threshold = float(max_abs_velocity)
        gap_limit = max(_as_ns(max_age_ns, "max_age_ns"), _as_ns(window_ns, "window_ns"))
        samples = list(self._samples)
        start = samples[-1].received_mono_ns
        for index in range(len(samples) - 1, -1, -1):
            sample = samples[index]
            if index < len(samples) - 1:
                newer = samples[index + 1]
                if newer.received_mono_ns - sample.received_mono_ns > gap_limit:
                    break
            if not self._sample_is_still(sample, names, threshold):
                break
            start = sample.received_mono_ns
        return start


__all__ = ["KinematicTreeBuffer", "StaleRobotStateError"]
