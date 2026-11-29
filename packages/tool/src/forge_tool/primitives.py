"""Standard primitive error codes and cross-repository recovery conventions.

The table below is the single source of truth used by primitive nodes, the PAOS
agent and Code-as-Policies sandboxes. ``OUTCOME_UNKNOWN`` is deliberately not
retryable: a dispatched physical action whose transport failed must be
reconciled with read-only state and perception before anything is re-sent.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .endpoint import ToolError


class PrimitiveErrorCode(StrEnum):
    """Machine-readable failure reasons of one manipulation or navigation primitive."""

    TARGET_NOT_FOUND = "TARGET_NOT_FOUND"
    TARGET_OUT_OF_REACH = "TARGET_OUT_OF_REACH"
    COLLISION_BLOCKED = "COLLISION_BLOCKED"
    GRASP_SLIPPED_OR_EMPTY = "GRASP_SLIPPED_OR_EMPTY"
    RESOURCE_BUSY = "RESOURCE_BUSY"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"


@dataclass(frozen=True, slots=True)
class PrimitiveErrorSpec:
    """Physical meaning and the standard upper-layer recovery action of one code."""

    code: PrimitiveErrorCode
    retryable: bool
    physical_meaning: str
    standard_recovery: str
    requires_reconcile: bool = False


_SPECS: tuple[PrimitiveErrorSpec, ...] = (
    PrimitiveErrorSpec(
        code=PrimitiveErrorCode.TARGET_NOT_FOUND,
        retryable=True,
        physical_meaning=(
            "The target instance was not detected in the primary field of view, even "
            "after an active look-around."
        ),
        standard_recovery=(
            "Look around again, move the base for a different viewpoint, or ask the "
            "operator to confirm the target name."
        ),
    ),
    PrimitiveErrorSpec(
        code=PrimitiveErrorCode.TARGET_OUT_OF_REACH,
        retryable=False,
        physical_meaning=(
            "The target pose is outside the workspace of the available motion groups "
            "or of the straight entry segment."
        ),
        standard_recovery=(
            "Re-plan through a staging zone, hand the object over to the other arm, or "
            "approach with a locomotion step / dock first."
        ),
    ),
    PrimitiveErrorSpec(
        code=PrimitiveErrorCode.COLLISION_BLOCKED,
        retryable=False,
        physical_meaning=(
            "Every candidate contact pose collides with a nearby obstacle envelope."
        ),
        standard_recovery=(
            "Move the occluding object to a free area first, then perceive and plan the "
            "target again."
        ),
    ),
    PrimitiveErrorSpec(
        code=PrimitiveErrorCode.GRASP_SLIPPED_OR_EMPTY,
        retryable=True,
        physical_meaning=(
            "The end effector closed completely or the lift check confirmed that no "
            "object is held, with the arm already parked at a collision-free height."
        ),
        standard_recovery="Perceive again and retry with a different candidate pose.",
    ),
    PrimitiveErrorSpec(
        code=PrimitiveErrorCode.RESOURCE_BUSY,
        retryable=True,
        physical_meaning=(
            "The target motion group or the base arbitration lock is held by another "
            "action."
        ),
        standard_recovery=(
            "Wait for the in-flight action to finish, or cancel the previous action "
            "explicitly."
        ),
    ),
    PrimitiveErrorSpec(
        code=PrimitiveErrorCode.OUTCOME_UNKNOWN,
        retryable=False,
        physical_meaning=(
            "A physical action was dispatched but the transport timed out or the node "
            "exited, so the real mechanical state is unknown."
        ),
        standard_recovery=(
            "Never re-send a motion command blindly; run a read-only state and visual "
            "reconcile first and only continue once the state is confirmed safe."
        ),
        requires_reconcile=True,
    ),
)

PRIMITIVE_ERROR_SPECS: Mapping[PrimitiveErrorCode, PrimitiveErrorSpec] = MappingProxyType(
    {spec.code: spec for spec in _SPECS}
)

_RETRYABLE_CODES = frozenset(spec.code.value for spec in _SPECS if spec.retryable)
_RECONCILE_CODES = frozenset(spec.code.value for spec in _SPECS if spec.requires_reconcile)

PRIMITIVE_CONVENTIONS: Mapping[str, Any] = MappingProxyType(
    {
        "error_code_field": "error_code",
        "message_field": "message",
        "retryable_field": "retryable",
        "details_field": "details",
        "retryable_error_codes": _RETRYABLE_CODES,
        "non_retryable_error_codes": frozenset(
            spec.code.value for spec in _SPECS if not spec.retryable
        ),
        "reconcile_required_error_codes": _RECONCILE_CODES,
        "unknown_outcome_requires_reconcile": True,
        "blind_retry_after_unknown_forbidden": True,
        "terminal_state_requires_physical_confirmation": True,
        "suggested_staging_zone_field": "suggested_staging_zone",
        "suggested_base_delta_field": "suggested_base_delta_m",
        "obstacle_envelope_field": "obstacle_envelopes",
    }
)


def primitive_error_spec(code: PrimitiveErrorCode | str) -> PrimitiveErrorSpec:
    """Return the specification of one primitive error code."""

    try:
        key = PrimitiveErrorCode(code)
    except ValueError as exc:
        raise KeyError(f"unknown primitive error code {code!r}") from exc
    return PRIMITIVE_ERROR_SPECS[key]


def is_retryable(code: PrimitiveErrorCode | str) -> bool:
    """Return whether the standard recovery action for ``code`` is a retry."""

    return primitive_error_spec(code).retryable


def to_tool_error(
    code: PrimitiveErrorCode | str,
    message: str,
    *,
    details: Mapping[str, Any] | None = None,
) -> ToolError:
    """Wrap a primitive error code into the strict Forge tool error payload."""

    spec = primitive_error_spec(code)
    if not isinstance(message, str) or not message.strip():
        raise ValueError("message must be a non-empty string")
    return ToolError(
        code=spec.code.value,
        message=message,
        retryable=spec.retryable,
        details=dict(details or {}),
    )


__all__ = [
    "PRIMITIVE_CONVENTIONS",
    "PRIMITIVE_ERROR_SPECS",
    "PrimitiveErrorCode",
    "PrimitiveErrorSpec",
    "is_retryable",
    "primitive_error_spec",
    "to_tool_error",
]
