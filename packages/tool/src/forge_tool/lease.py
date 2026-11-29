"""Endpoint registration leases gated by downstream readiness probes.

A freshly started endpoint is usually *reachable* before it is *usable*: a
segmentation service may still be loading weights, or a kinematic tree buffer
may not have received its first valid joint state yet. Registering early makes
the Gateway route the first call into a ``503``. :class:`EndpointLeaseManager`
therefore withholds the registration envelope until every readiness probe
passes, and then renews the lease automatically.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Callable, Sequence

from .endpoint import ToolEndpointDescriptor
from .wire import (
    ToolEnvelope,
    make_registration_envelope,
    make_unregister_envelope,
)

_LOGGER = logging.getLogger(__name__)

_RETRYABLE_RETRY_DELAY_S = 0.2
_FATAL_RETRY_DELAY_S = 86_400.0
_LEASE_RENEWAL_DIVISOR = 3_000.0
_MS_PER_S = 1_000.0


class EndpointLeaseManager:
    """Drive one endpoint registration lease from readiness probes and time."""

    def __init__(
        self,
        descriptor: ToolEndpointDescriptor,
        endpoint_instance_id: str,
        *,
        readiness_probes: Sequence[Callable[[], bool]] = (),
        response_timeout_s: float = 1.0,
    ) -> None:
        if not isinstance(descriptor, ToolEndpointDescriptor):
            raise TypeError("descriptor must be a ToolEndpointDescriptor")
        if not isinstance(endpoint_instance_id, str) or not endpoint_instance_id.strip():
            raise ValueError("endpoint_instance_id must be a non-empty string")
        timeout = float(response_timeout_s)
        if not math.isfinite(timeout) or timeout <= 0.0:
            raise ValueError("response_timeout_s must be finite and greater than zero")
        probes = tuple(readiness_probes)
        for probe in probes:
            if not callable(probe):
                raise TypeError("readiness_probes must contain callables")
        self.descriptor = descriptor
        self.endpoint_instance_id = endpoint_instance_id
        self.response_timeout_s = timeout
        self.readiness_probes = probes
        self.pending: ToolEnvelope | None = None
        self.response_deadline = 0.0
        self.next_registration = 0.0
        self.lease_expires_at: float | None = None
        self.stopped = False
        self._ready = False
        self._registered = False

    # ------------------------------------------------------------- readiness

    @property
    def is_ready(self) -> bool:
        """Whether every readiness probe passed during the most recent poll."""

        return self._ready

    @property
    def is_registered(self) -> bool:
        """Whether the Gateway accepted a registration that has not expired."""

        return self._registered

    def _probes_ready(self) -> bool:
        for index, probe in enumerate(self.readiness_probes):
            try:
                if not probe():
                    return False
            except Exception as exc:  # noqa: BLE001 - any probe failure must gate registration.
                _LOGGER.warning(
                    "readiness probe %d of endpoint %r raised: %s",
                    index,
                    self.descriptor.endpoint_id,
                    exc,
                )
                return False
        return True

    # ------------------------------------------------------------------ lease

    def poll(self, now: float) -> ToolEnvelope | None:
        """Return the next registration envelope to send, or ``None`` to hold off."""

        moment = float(now)
        if not math.isfinite(moment):
            raise ValueError("now must be finite")
        if self.stopped:
            return None
        if self.lease_expires_at is not None and moment >= self.lease_expires_at:
            self._registered = False
            self.lease_expires_at = None
            self.next_registration = min(self.next_registration, moment)
        self._ready = self._probes_ready()
        if not self._ready:
            return None
        if self.pending is not None and moment < self.response_deadline:
            return None
        if self.pending is not None:
            self.pending = None
            self.next_registration = moment + _RETRYABLE_RETRY_DELAY_S
        if moment < self.next_registration:
            return None
        envelope = make_registration_envelope(
            self.descriptor,
            endpoint_instance_id=self.endpoint_instance_id,
            request_id=str(uuid.uuid4()),
        )
        self.pending = envelope
        self.response_deadline = moment + self.response_timeout_s
        return envelope

    def acknowledge(self, response: ToolEnvelope, now: float) -> bool:
        """Apply one registry response; returns whether it matched the pending request."""

        if not isinstance(response, ToolEnvelope):
            raise TypeError("response must be a ToolEnvelope")
        moment = float(now)
        if not math.isfinite(moment):
            raise ValueError("now must be finite")
        if (
            self.pending is None
            or response.message_type != "endpoint.registry.response"
            or response.request_id != self.pending.request_id
        ):
            return False
        payload = response.payload
        self.pending = None
        if payload.get("status") == "accepted":
            ttl_ms = payload.get("lease_ttl_ms")
            if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int) or ttl_ms < 1:
                self._registered = False
                self.lease_expires_at = None
                self.next_registration = moment + _RETRYABLE_RETRY_DELAY_S
                return False
            self.next_registration = moment + ttl_ms / _LEASE_RENEWAL_DIVISOR
            self.lease_expires_at = moment + ttl_ms / _MS_PER_S
            self._registered = True
            return True
        error = payload.get("error")
        retryable = isinstance(error, dict) and error.get("retryable") is True
        self.next_registration = moment + (
            _RETRYABLE_RETRY_DELAY_S if retryable else _FATAL_RETRY_DELAY_S
        )
        self._registered = False
        self.lease_expires_at = None
        return True

    def stop(self) -> ToolEnvelope | None:
        """Stop renewing and return the unregister envelope, if any."""

        if self.stopped:
            return None
        self.stopped = True
        self._ready = False
        self._registered = False
        self.pending = None
        self.lease_expires_at = None
        return make_unregister_envelope(
            endpoint_id=self.descriptor.endpoint_id,
            endpoint_instance_id=self.endpoint_instance_id,
            request_id=str(uuid.uuid4()),
        )


__all__ = ["EndpointLeaseManager"]
