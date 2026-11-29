"""Primitive error codes, endpoint leases and the Gateway loopback client."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any

import pytest
from forge_tool import (
    PRIMITIVE_CONVENTIONS,
    PRIMITIVE_ERROR_SPECS,
    TOOL_ENDPOINT_PROTOCOL,
    EndpointLeaseManager,
    EndpointRegistryResponse,
    GatewayError,
    GatewayLoopbackClient,
    GatewayOutcomeUnknown,
    GatewayStopped,
    GatewayTimeout,
    LoopbackRequest,
    LoopbackResponse,
    LoopbackTimeoutError,
    LoopbackTransportError,
    LoopbackURL,
    MockLoopbackTransport,
    PrimitiveErrorCode,
    ToolEndpointDescriptor,
    ToolEnvelope,
    ToolError,
    ToolOperationDescriptor,
    is_retryable,
    make_endpoint_registry_response_envelope,
    primitive_error_spec,
    to_tool_error,
)


class _HttpxShim:
    Request = LoopbackRequest

    class ReadTimeout(LoopbackTimeoutError):
        def __init__(self, message: str, *, request: Any = None) -> None:
            super().__init__(message)
            self.request = request

    @staticmethod
    def MockTransport(handler: Any) -> MockLoopbackTransport:
        return MockLoopbackTransport(handler)

    @staticmethod
    def Response(
        status_code: int = 200,
        *,
        json: Any = None,
        text: str | None = None,
        content: bytes | str | None = None,
        headers: Any = None,
        stream: Any = None,
    ) -> LoopbackResponse:
        body = text if text is not None else content
        return LoopbackResponse(
            status_code,
            json_data=json,
            content=body,
            headers=headers,
            stream_chunks=stream,
        )


httpx = _HttpxShim

BASE_URL = "http://gateway.test"


# --------------------------------------------------------------- primitives


def test_primitive_error_specs_match_the_contract() -> None:
    assert set(PRIMITIVE_ERROR_SPECS) == set(PrimitiveErrorCode)
    expected_retryable = {
        PrimitiveErrorCode.TARGET_NOT_FOUND: True,
        PrimitiveErrorCode.TARGET_OUT_OF_REACH: False,
        PrimitiveErrorCode.COLLISION_BLOCKED: False,
        PrimitiveErrorCode.GRASP_SLIPPED_OR_EMPTY: True,
        PrimitiveErrorCode.RESOURCE_BUSY: True,
        PrimitiveErrorCode.OUTCOME_UNKNOWN: False,
    }
    for code, retryable in expected_retryable.items():
        assert PRIMITIVE_ERROR_SPECS[code].retryable is retryable
        assert is_retryable(code) is retryable
        assert PRIMITIVE_ERROR_SPECS[code].physical_meaning
        assert PRIMITIVE_ERROR_SPECS[code].standard_recovery
    assert isinstance(PrimitiveErrorCode.TARGET_NOT_FOUND, str)
    assert PRIMITIVE_ERROR_SPECS[PrimitiveErrorCode.OUTCOME_UNKNOWN].requires_reconcile is True
    assert is_retryable("OUTCOME_UNKNOWN") is False
    with pytest.raises(KeyError):
        primitive_error_spec("NOT_A_PRIMITIVE_CODE")


def test_primitive_conventions_and_tool_error() -> None:
    assert PRIMITIVE_CONVENTIONS["unknown_outcome_requires_reconcile"] is True
    assert PRIMITIVE_CONVENTIONS["blind_retry_after_unknown_forbidden"] is True
    assert PRIMITIVE_CONVENTIONS["terminal_state_requires_physical_confirmation"] is True
    assert "OUTCOME_UNKNOWN" in PRIMITIVE_CONVENTIONS["reconcile_required_error_codes"]
    assert "OUTCOME_UNKNOWN" in PRIMITIVE_CONVENTIONS["non_retryable_error_codes"]
    assert "TARGET_NOT_FOUND" in PRIMITIVE_CONVENTIONS["retryable_error_codes"]
    error = to_tool_error(
        "OUTCOME_UNKNOWN", "transport lost", details={"invocation_id": "inv-1"}
    )
    assert isinstance(error, ToolError)
    assert error.code == "OUTCOME_UNKNOWN"
    assert error.retryable is False
    assert error.details["invocation_id"] == "inv-1"
    with pytest.raises(ValueError):
        to_tool_error("TARGET_NOT_FOUND", "   ")


# ------------------------------------------------------------- lease manager


def lease_descriptor() -> ToolEndpointDescriptor:
    return ToolEndpointDescriptor(
        protocol_version=TOOL_ENDPOINT_PROTOCOL,
        endpoint_id="motion.arm",
        operations=(
            ToolOperationDescriptor(
                name="move",
                semantics="action",
                cancellable=True,
                status_supported=True,
            ),
        ),
    )


def registry_response(
    envelope: Any,
    *,
    status: str = "accepted",
    lease_ttl_ms: int | None = 3_000,
    retryable: bool = False,
) -> Any:
    error = None
    if status == "rejected":
        error = ToolError(
            code="FORGE_TOOL_ENDPOINT_BUSY",
            message="registry is busy",
            retryable=retryable,
        )
    response = EndpointRegistryResponse(
        operation="register",
        status=status,
        registry_revision=1,
        lease_ttl_ms=lease_ttl_ms if status == "accepted" else None,
        error=error,
    )
    return make_endpoint_registry_response_envelope(response, envelope)


def test_lease_withholds_registration_until_probes_pass() -> None:
    ready = {"value": False, "calls": 0}

    def probe() -> bool:
        ready["calls"] += 1
        return ready["value"]

    manager = EndpointLeaseManager(
        lease_descriptor(), "instance-1", readiness_probes=(probe,)
    )
    assert manager.poll(0.0) is None
    assert manager.is_ready is False
    assert manager.is_registered is False
    assert ready["calls"] == 1

    ready["value"] = True
    envelope = manager.poll(0.0)
    assert envelope is not None
    assert envelope.message_type == "endpoint.register"
    assert envelope.endpoint_id == "motion.arm"
    assert envelope.endpoint_instance_id == "instance-1"
    assert manager.is_ready is True
    assert manager.poll(0.0) is None  # waiting for the registry response

    assert manager.acknowledge(registry_response(envelope), 0.0) is True
    assert manager.is_registered is True
    assert manager.poll(0.5) is None  # renewed at lease_ttl_ms / 3000
    renewal = manager.poll(1.0)
    assert renewal is not None
    assert renewal.request_id != envelope.request_id


def test_lease_treats_probe_exception_as_not_ready(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> bool:
        raise RuntimeError("healthz is still warming up")

    manager = EndpointLeaseManager(
        lease_descriptor(), "instance-1", readiness_probes=(broken,)
    )
    with caplog.at_level(logging.WARNING):
        assert manager.poll(0.0) is None
    assert manager.is_ready is False
    assert manager.pending is None
    assert "healthz is still warming up" in caplog.text


def test_lease_withholds_renewal_when_a_probe_degrades() -> None:
    ready = {"value": True}
    manager = EndpointLeaseManager(
        lease_descriptor(), "instance-1", readiness_probes=(lambda: ready["value"],)
    )
    envelope = manager.poll(0.0)
    assert envelope is not None
    assert manager.acknowledge(registry_response(envelope, lease_ttl_ms=3_000), 0.0)
    ready["value"] = False
    assert manager.poll(2.0) is None
    assert manager.is_ready is False
    # The lease expires silently while renewals are withheld, even while still unready.
    assert manager.poll(10.0) is None
    assert manager.is_ready is False
    assert manager.is_registered is False
    assert manager.lease_expires_at is None
    ready["value"] = True
    assert manager.poll(10.0) is not None
    assert manager.is_registered is False


def test_lease_invalid_ttl_backs_off_instead_of_busy_looping() -> None:
    manager = EndpointLeaseManager(lease_descriptor(), "instance-1")
    envelope = manager.poll(0.0)
    assert envelope is not None
    bad_ack = ToolEnvelope(
        protocol=TOOL_ENDPOINT_PROTOCOL,
        message_type="endpoint.registry.response",
        request_id=envelope.request_id,
        endpoint_id=envelope.endpoint_id,
        endpoint_instance_id=envelope.endpoint_instance_id,
        payload={
            "operation": "register",
            "status": "accepted",
            "registry_revision": 1,
            "lease_ttl_ms": 0,
        },
    )
    assert manager.acknowledge(bad_ack, 1.0) is False
    assert manager.is_registered is False
    # Must back off for _RETRYABLE_RETRY_DELAY_S (0.2s) instead of re-sending at t=1.0.
    assert manager.poll(1.0) is None
    assert manager.poll(1.1) is None
    assert manager.poll(1.2) is not None


def test_lease_rejected_response_schedules_retry() -> None:
    manager = EndpointLeaseManager(lease_descriptor(), "instance-1")
    envelope = manager.poll(0.0)
    assert envelope is not None
    assert manager.acknowledge(
        registry_response(envelope, status="rejected", retryable=True), 0.0
    )
    assert manager.is_registered is False
    assert manager.poll(0.1) is None
    assert manager.poll(0.2) is not None

    fatal = EndpointLeaseManager(lease_descriptor(), "instance-2")
    envelope = fatal.poll(0.0)
    assert envelope is not None
    assert fatal.acknowledge(
        registry_response(envelope, status="rejected", retryable=False), 0.0
    )
    assert fatal.poll(0.2) is None
    assert fatal.poll(86_399.0) is None


def test_lease_stop_unregisters_and_rejects_late_acknowledgement() -> None:
    manager = EndpointLeaseManager(lease_descriptor(), "instance-9")
    envelope = manager.poll(0.0)
    assert envelope is not None
    assert manager.acknowledge(registry_response(envelope), 0.0)
    unregister = manager.stop()
    assert unregister is not None
    assert unregister.message_type == "endpoint.unregister"
    assert unregister.endpoint_instance_id == "instance-9"
    assert manager.is_registered is False
    assert manager.stop() is None
    assert manager.poll(5.0) is None
    assert manager.acknowledge(registry_response(envelope), 5.0) is False


# ------------------------------------------------------------ loopback client


def make_client(handler: Callable[[httpx.Request], httpx.Response]) -> GatewayLoopbackClient:
    return GatewayLoopbackClient(BASE_URL, transport=httpx.MockTransport(handler))


def tool_spec_payload(
    tool_id: str,
    endpoint_id: str,
    operation: str,
    *,
    semantics: str = "query",
) -> dict[str, Any]:
    """The exact ``GET /tools/{tool_id}`` body the Gateway serves."""

    return {
        "ok": True,
        "data": {
            "tool_id": tool_id,
            "endpoint_id": endpoint_id,
            "operation": operation,
            "semantics": semantics,
            "description": "",
            "input_schema": {},
            "output_schema": {},
            "readiness": [],
        },
    }


def query_envelope(
    outputs: dict[str, Any],
    *,
    endpoint_id: str = "perception.3d",
    operation: str = "locate_3d",
) -> dict[str, Any]:
    """The exact three-level ``POST /tools/{endpoint}/{operation}:invoke`` body."""

    return {
        "ok": True,
        "data": {
            "endpoint_id": endpoint_id,
            "operation": operation,
            "response": {
                "outcome": "completed",
                "result": {"status": "succeeded", "outputs": outputs, "error": None},
            },
        },
    }


def test_query_accepts_every_call_style() -> None:
    seen: list[tuple[str, str, dict[str, Any] | None]] = []
    styles: list[Callable[[GatewayLoopbackClient], Any]] = [
        lambda client: client.query("manipulation.pick", {"object": "cup"}),
        lambda client: client.query("perception.3d/locate_3d", {"camera": "primary"}),
        lambda client: client.query("motion", "move_joint", args={"delta": 1}),
        lambda client: client.query(("motion", "move_joint"), args={"delta": 2}),
        lambda client: client.query(("motion", "move_joint", {"delta": 3})),
        lambda client: client.query(tool_id="manipulation.pick", args={"object": "cup"}),
        lambda client: client.query(
            endpoint_id="perception.3d", operation="locate_3d", args={"camera": "wrist"}
        ),
    ]
    # ``POST /tools/{tool_id}:invoke`` only dispatches Actions, so a Query addressed by
    # Tool ID resolves through ``GET /tools/{tool_id}`` exactly once and is then invoked
    # on its endpoint/operation route.
    expected_calls = [
        ("GET", "/tools/manipulation.pick", None),
        ("POST", "/tools/manipulation.pick/pick:invoke", {"arguments": {"object": "cup"}}),
        ("POST", "/tools/perception.3d/locate_3d:invoke", {"arguments": {"camera": "primary"}}),
        ("POST", "/tools/motion/move_joint:invoke", {"arguments": {"delta": 1}}),
        ("POST", "/tools/motion/move_joint:invoke", {"arguments": {"delta": 2}}),
        ("POST", "/tools/motion/move_joint:invoke", {"arguments": {"delta": 3}}),
        ("POST", "/tools/manipulation.pick/pick:invoke", {"arguments": {"object": "cup"}}),
        ("POST", "/tools/perception.3d/locate_3d:invoke", {"arguments": {"camera": "wrist"}}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = None if request.method == "GET" else json.loads(request.content)
        seen.append((request.method, path, body))
        if request.method == "GET" and path == "/tools/manipulation.pick":
            return httpx.Response(
                200,
                json=tool_spec_payload("manipulation.pick", "manipulation.pick", "pick"),
            )
        if request.method == "POST" and path.endswith(":invoke"):
            return httpx.Response(200, json=query_envelope({"ok": True}))
        raise AssertionError(f"unexpected request {request.method} {path}")

    async def run() -> list[Any]:
        async with make_client(handler) as client:
            return [await style(client) for style in styles]

    results = asyncio.run(run())
    assert results == [{"ok": True}] * len(styles)
    assert seen == expected_calls


def test_query_rejects_ambiguous_arguments() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request expected")

    async def run() -> None:
        async with make_client(handler) as client:
            await client.query(endpoint_id="motion", args={"b": 2})

    with pytest.raises(ValueError):
        asyncio.run(run())


def test_query_caches_the_tool_id_route() -> None:
    lookups: list[str] = []
    invokes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET":
            lookups.append(path)
            return httpx.Response(
                200, json=tool_spec_payload("effector.describe", "effector", "describe")
            )
        invokes.append(path)
        return httpx.Response(200, json=query_envelope({"effectors": {}}))

    async def run() -> list[dict[str, Any]]:
        async with make_client(handler) as client:
            return [
                await client.query("effector.describe", {}),
                await client.query("effector.describe", {}),
                await client.query("effector.describe", {}),
            ]

    assert asyncio.run(run()) == [{"effectors": {}}] * 3
    assert lookups == ["/tools/effector.describe"]
    assert invokes == ["/tools/effector/describe:invoke"] * 3


def test_query_rejects_a_tool_id_that_is_not_a_query() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(
            200,
            json=tool_spec_payload(
                "motion.move_joints", "motion.server", "move_joints", semantics="action"
            ),
        )

    async def run() -> None:
        async with make_client(handler) as client:
            await client.query("motion.move_joints", {})

    with pytest.raises(GatewayError) as info:
        asyncio.run(run())
    assert info.value.status_code == 400
    assert "semantics 'action'" in str(info.value)
    assert not isinstance(info.value, GatewayOutcomeUnknown)


def test_query_surfaces_structured_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            504,
            json={
                "ok": False,
                "msg": "invoke timed out",
                "error": {
                    "code": "FORGE_TOOL_INVOKE_TIMEOUT",
                    "message": "invoke timed out",
                    "retryable": True,
                    "details": {"operation": "pick"},
                },
            },
        )

    async def run() -> None:
        async with make_client(handler) as client:
            await client.query("manipulation", "pick", args={})

    with pytest.raises(GatewayError) as info:
        asyncio.run(run())
    assert info.value.code == "FORGE_TOOL_INVOKE_TIMEOUT"
    assert info.value.status_code == 504
    assert info.value.retryable is True
    assert info.value.payload["error"]["details"] == {"operation": "pick"}
    assert not isinstance(info.value, GatewayOutcomeUnknown)


def test_query_surfaces_not_found_and_timeout() -> None:
    def missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"ok": False, "msg": "ToolSpec not found"})

    async def run_missing() -> None:
        async with make_client(missing) as client:
            await client.query("missing.tool", {})

    with pytest.raises(GatewayError) as info:
        asyncio.run(run_missing())
    assert info.value.status_code == 404
    assert "ToolSpec not found" in str(info.value)

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("gateway is slow", request=request)

    async def run_slow() -> None:
        async with make_client(slow) as client:
            await client.query("missing.tool", {})

    with pytest.raises(GatewayTimeout):
        asyncio.run(run_slow())


def test_query_rejects_an_incomplete_gateway_envelope() -> None:
    def without_response(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"ok": True, "data": {"endpoint_id": "a", "operation": "b"}}
        )

    async def run_without_response() -> None:
        async with make_client(without_response) as client:
            await client.query("a", "b", args={})

    with pytest.raises(GatewayError) as info:
        asyncio.run(run_without_response())
    assert "data.response" in str(info.value)

    def without_result(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "data": {
                    "endpoint_id": "a",
                    "operation": "b",
                    "response": {"outcome": "completed"},
                },
            },
        )

    async def run_without_result() -> None:
        async with make_client(without_result) as client:
            await client.query("a", "b", args={})

    with pytest.raises(GatewayError) as info:
        asyncio.run(run_without_result())
    assert "data.response.result" in str(info.value)


def test_query_preserves_failed_result_code_and_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "data": {
                    "endpoint_id": "perception.3d",
                    "operation": "locate_3d",
                    "response": {
                        "outcome": "completed",
                        "result": {
                            "status": "failed",
                            "outputs": {},
                            "error": {
                                "code": "RESOURCE_BUSY",
                                "message": "camera is busy",
                                "retryable": True,
                                "details": {},
                            },
                        },
                    },
                },
            },
        )

    async def run() -> None:
        async with make_client(handler) as client:
            await client.query("perception.3d", "locate_3d", args={})

    with pytest.raises(GatewayError) as info:
        asyncio.run(run())
    assert info.value.code == "RESOURCE_BUSY"
    assert info.value.retryable is True
    assert info.value.status_code == 200
    assert "camera is busy" in str(info.value)
    assert not isinstance(info.value, GatewayOutcomeUnknown)


def test_query_preserves_rejected_outcome_code_and_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "data": {
                    "endpoint_id": "perception.3d",
                    "operation": "locate_3d",
                    "response": {
                        "outcome": "rejected",
                        "error": {
                            "code": "FORGE_TOOL_ENDPOINT_UNAVAILABLE",
                            "message": "endpoint is not registered",
                            "retryable": True,
                            "details": {},
                        },
                    },
                },
            },
        )

    async def run() -> None:
        async with make_client(handler) as client:
            await client.query("perception.3d", "locate_3d", args={})

    with pytest.raises(GatewayError) as info:
        asyncio.run(run())
    assert info.value.code == "FORGE_TOOL_ENDPOINT_UNAVAILABLE"
    assert info.value.retryable is True
    assert "endpoint is not registered" in str(info.value)


def test_query_rejects_an_unknown_outcome() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "data": {
                    "endpoint_id": "perception.3d",
                    "operation": "locate_3d",
                    "response": {
                        "outcome": "rejected",
                        "error": {
                            "code": "OUTCOME_UNKNOWN",
                            "message": "provider vanished",
                            "retryable": True,
                            "details": {},
                        },
                    },
                },
            },
        )

    async def run() -> None:
        async with make_client(handler) as client:
            await client.query("perception.3d", "locate_3d", args={})

    with pytest.raises(GatewayOutcomeUnknown) as info:
        asyncio.run(run())
    assert info.value.retryable is False


def test_run_action_streams_sse_events() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.method, path))
        if request.method == "POST" and path == "/tools/manipulation.pick:invoke":
            assert json.loads(request.content) == {"arguments": {"target": "cup"}}
            return httpx.Response(
                202,
                json={"ok": True, "data": {"invocation_id": "inv-1", "phase": "dispatching"}},
            )
        if path == "/invocations/inv-1/events":
            body = (
                'id: 0\nevent: progress\ndata: {"sequence":0,"type":"progress","data":{}}\n\n'
                'id: 1\nevent: executor_completed\n'
                'data: {"sequence":1,"type":"executor_completed","data":{}}\n\n'
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=body.encode(),
            )
        if path == "/invocations/inv-1":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"invocation_id": "inv-1", "phase": "completed"}},
            )
        if path == "/invocations/inv-1/result":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "status": "available",
                        "result": {"status": "succeeded", "outputs": {"held": True}},
                    },
                },
            )
        raise AssertionError(f"unexpected request {request.method} {path}")

    async def run() -> dict[str, Any]:
        async with make_client(handler) as client:
            return await client.run_action(
                "manipulation.pick", {"target": "cup"}, timeout_s=5.0
            )

    assert asyncio.run(run()) == {"held": True}
    assert ("GET", "/invocations/inv-1/events") in calls
    assert ("GET", "/invocations/inv-1/result") in calls


def action_handler(
    invocation_id: str,
    *,
    state: dict[str, Any],
    events_status: int = 200,
    phase: Callable[[], str] | None = None,
    result: dict[str, Any] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith(":invoke"):
            return httpx.Response(
                202, json={"ok": True, "data": {"invocation_id": invocation_id}}
            )
        if path == f"/invocations/{invocation_id}/events":
            state["events"] = state.get("events", 0) + 1
            if events_status != 200:
                return httpx.Response(events_status, json={"ok": False, "msg": "no stream"})
            return httpx.Response(200, content=b": keepalive\n\n")
        if path == f"/invocations/{invocation_id}":
            state["polls"] = state.get("polls", 0) + 1
            current = phase() if phase is not None else "completed"
            return httpx.Response(
                200,
                json={"ok": True, "data": {"invocation_id": invocation_id, "phase": current}},
            )
        if path == f"/invocations/{invocation_id}/result":
            payload = result or {
                "status": "available",
                "result": {"status": "succeeded", "outputs": {"done": True}},
            }
            return httpx.Response(200, json={"ok": True, "data": payload})
        raise AssertionError(f"unexpected request {request.method} {path}")

    return handler


def test_run_action_falls_back_to_polling_when_sse_is_unavailable() -> None:
    state: dict[str, Any] = {}

    def phase() -> str:
        return "running" if state.get("polls", 0) < 3 else "completed"

    handler = action_handler("inv-2", state=state, events_status=404, phase=phase)

    async def run() -> dict[str, Any]:
        async with make_client(handler) as client:
            return await client.run_action(
                ("arm", "move"), {}, timeout_s=5.0, poll_interval_s=0.001
            )

    assert asyncio.run(run()) == {"done": True}
    assert state["events"] == 1
    assert state["polls"] >= 3


def test_run_action_can_skip_sse_entirely() -> None:
    state: dict[str, Any] = {}
    handler = action_handler("inv-3", state=state)

    async def run() -> dict[str, Any]:
        async with make_client(handler) as client:
            return await client.run_action(
                "arm/move", {}, timeout_s=5.0, use_sse=False, poll_interval_s=0.001
            )

    assert asyncio.run(run()) == {"done": True}
    assert "events" not in state


def test_run_action_stop_event_confirms_cancellation() -> None:
    state: dict[str, Any] = {"cancelled": False, "cancel_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith(":invoke"):
            return httpx.Response(
                202, json={"ok": True, "data": {"invocation_id": "inv-4"}}
            )
        if path == "/invocations/inv-4/events":
            return httpx.Response(200, content=b": keepalive\n\n")
        if path == "/invocations/inv-4/cancel":
            state["cancel_calls"] += 1
            state["cancelled"] = True
            return httpx.Response(
                202,
                json={"ok": True, "data": {"invocation_id": "inv-4", "cancel_status": "requested"}},
            )
        if path == "/invocations/inv-4":
            current = "cancelled" if state["cancelled"] else "running"
            return httpx.Response(
                200,
                json={"ok": True, "data": {"invocation_id": "inv-4", "phase": current}},
            )
        raise AssertionError(f"unexpected request {request.method} {path}")

    async def run() -> None:
        stop_event = asyncio.Event()
        stop_event.set()
        async with make_client(handler) as client:
            await client.run_action(
                "arm/move",
                {},
                stop_event=stop_event,
                timeout_s=5.0,
                cancel_timeout_s=1.0,
                poll_interval_s=0.001,
            )

    with pytest.raises(GatewayStopped):
        asyncio.run(run())
    assert state["cancel_calls"] == 1


def test_run_action_stop_event_falls_back_to_stop_for_a_session_tool() -> None:
    """Session tools answer /cancel with ``cancel_status: unsupported``."""

    state: dict[str, Any] = {"calls": [], "stopped": False, "stop_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        state["calls"].append((request.method, path))
        if request.method == "POST" and path == "/tools/manipulation.pick:invoke":
            return httpx.Response(
                202, json={"ok": True, "data": {"invocation_id": "inv-session"}}
            )
        if path == "/invocations/inv-session/events":
            return httpx.Response(200, content=b": keepalive\n\n")
        if path == "/invocations/inv-session/cancel":
            # A Session operation is not cancellable: 200 + "unsupported".
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "invocation_id": "inv-session",
                        "cancel_status": "unsupported",
                    },
                },
            )
        if path == "/invocations/inv-session/stop":
            state["stop_calls"] += 1
            state["stopped"] = True
            return httpx.Response(
                202,
                json={
                    "ok": True,
                    "data": {
                        "invocation_id": "inv-session",
                        "stop_status": "requested",
                    },
                },
            )
        if path == "/invocations/inv-session":
            phase = "stopped" if state["stopped"] else "running"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {"invocation_id": "inv-session", "phase": phase},
                },
            )
        raise AssertionError(f"unexpected request {request.method} {path}")

    async def run() -> None:
        stop_event = asyncio.Event()
        stop_event.set()
        async with make_client(handler) as client:
            await client.run_action(
                "manipulation.pick",
                {"object": "red cube"},
                stop_event=stop_event,
                timeout_s=5.0,
                cancel_timeout_s=1.0,
                poll_interval_s=0.001,
            )

    with pytest.raises(GatewayStopped) as info:
        asyncio.run(run())
    assert info.value.payload["phase"] == "stopped"
    assert state["stop_calls"] == 1
    paths = [path for _, path in state["calls"]]
    assert paths.index("/invocations/inv-session/cancel") < paths.index(
        "/invocations/inv-session/stop"
    )


def test_run_action_unconfirmed_cancellation_is_unknown() -> None:
    state: dict[str, Any] = {"cancel_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith(":invoke"):
            return httpx.Response(
                202, json={"ok": True, "data": {"invocation_id": "inv-5"}}
            )
        if path == "/invocations/inv-5/events":
            return httpx.Response(200, content=b": keepalive\n\n")
        if path == "/invocations/inv-5/cancel":
            state["cancel_calls"] += 1
            return httpx.Response(
                202,
                json={"ok": True, "data": {"invocation_id": "inv-5", "cancel_status": "requested"}},
            )
        if path == "/invocations/inv-5":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"invocation_id": "inv-5", "phase": "running"}},
            )
        raise AssertionError(f"unexpected request {request.method} {path}")

    async def run() -> None:
        stop_event = asyncio.Event()
        stop_event.set()
        async with make_client(handler) as client:
            await client.run_action(
                "arm/move",
                {},
                stop_event=stop_event,
                timeout_s=5.0,
                cancel_timeout_s=0.05,
                cancel_poll_interval_s=0.005,
            )

    with pytest.raises(GatewayOutcomeUnknown) as info:
        asyncio.run(run())
    assert info.value.retryable is False
    assert state["cancel_calls"] == 1


def test_run_action_deadline_expiry_is_a_timeout_not_a_stop() -> None:
    """A budget-expired Action is cancelled by us: that is a timeout, not a stop."""

    state: dict[str, Any] = {"cancelled": False, "cancel_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith(":invoke"):
            return httpx.Response(
                202, json={"ok": True, "data": {"invocation_id": "inv-timeout"}}
            )
        if path == "/invocations/inv-timeout/events":
            return httpx.Response(200, content=b": keepalive\n\n")
        if path == "/invocations/inv-timeout/cancel":
            state["cancel_calls"] += 1
            state["cancelled"] = True
            return httpx.Response(
                202,
                json={
                    "ok": True,
                    "data": {
                        "invocation_id": "inv-timeout",
                        "cancel_status": "requested",
                    },
                },
            )
        if path == "/invocations/inv-timeout":
            phase = "cancelled" if state["cancelled"] else "running"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {"invocation_id": "inv-timeout", "phase": phase},
                },
            )
        raise AssertionError(f"unexpected request {request.method} {path}")

    async def run() -> None:
        async with make_client(handler) as client:
            await client.run_action(
                "arm/move",
                {},
                timeout_s=0.05,
                cancel_timeout_s=1.0,
                cancel_poll_interval_s=0.005,
                poll_interval_s=0.005,
            )

    with pytest.raises(GatewayTimeout) as info:
        asyncio.run(run())
    assert info.value.code == "FORGE_TOOL_INVOKE_TIMEOUT"
    assert info.value.payload == {
        "invocation_id": "inv-timeout",
        "phase": "cancelled",
    }
    assert "timed out after 0.05 s" in str(info.value)
    assert not isinstance(info.value, GatewayStopped)
    assert state["cancel_calls"] == 1


def test_run_action_deadline_expiry_stops_a_session_tool_as_a_timeout() -> None:
    """A Session tool is stopped instead of cancelled, but it is still a timeout."""

    state: dict[str, Any] = {"stopped": False, "stop_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith(":invoke"):
            return httpx.Response(
                202,
                json={
                    "ok": True,
                    "data": {"invocation_id": "inv-session-timeout"},
                },
            )
        if path == "/invocations/inv-session-timeout/events":
            return httpx.Response(200, content=b": keepalive\n\n")
        if path == "/invocations/inv-session-timeout/cancel":
            # A Session operation is not cancellable: 200 + "unsupported".
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "invocation_id": "inv-session-timeout",
                        "cancel_status": "unsupported",
                    },
                },
            )
        if path == "/invocations/inv-session-timeout/stop":
            state["stop_calls"] += 1
            state["stopped"] = True
            return httpx.Response(
                202,
                json={
                    "ok": True,
                    "data": {
                        "invocation_id": "inv-session-timeout",
                        "stop_status": "requested",
                    },
                },
            )
        if path == "/invocations/inv-session-timeout":
            phase = "stopped" if state["stopped"] else "running"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "invocation_id": "inv-session-timeout",
                        "phase": phase,
                    },
                },
            )
        raise AssertionError(f"unexpected request {request.method} {path}")

    async def run() -> None:
        async with make_client(handler) as client:
            await client.run_action(
                "manipulation.pick",
                {"object": "red cube"},
                timeout_s=0.05,
                cancel_timeout_s=1.0,
                cancel_poll_interval_s=0.005,
                poll_interval_s=0.005,
            )

    with pytest.raises(GatewayTimeout) as info:
        asyncio.run(run())
    assert info.value.code == "FORGE_TOOL_INVOKE_TIMEOUT"
    assert info.value.payload["phase"] == "stopped"
    assert not isinstance(info.value, GatewayStopped)
    assert state["stop_calls"] == 1


def test_run_action_deadline_unconfirmed_cancellation_is_unknown() -> None:
    state: dict[str, Any] = {"cancel_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith(":invoke"):
            return httpx.Response(
                202,
                json={
                    "ok": True,
                    "data": {"invocation_id": "inv-deadline-unknown"},
                },
            )
        if path == "/invocations/inv-deadline-unknown/events":
            return httpx.Response(200, content=b": keepalive\n\n")
        if path == "/invocations/inv-deadline-unknown/cancel":
            state["cancel_calls"] += 1
            return httpx.Response(
                202,
                json={
                    "ok": True,
                    "data": {
                        "invocation_id": "inv-deadline-unknown",
                        "cancel_status": "requested",
                    },
                },
            )
        if path == "/invocations/inv-deadline-unknown":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "invocation_id": "inv-deadline-unknown",
                        "phase": "running",
                    },
                },
            )
        raise AssertionError(f"unexpected request {request.method} {path}")

    async def run() -> None:
        async with make_client(handler) as client:
            await client.run_action(
                "arm/move",
                {},
                timeout_s=0.05,
                cancel_timeout_s=0.05,
                cancel_poll_interval_s=0.005,
                poll_interval_s=0.005,
            )

    with pytest.raises(GatewayOutcomeUnknown) as info:
        asyncio.run(run())
    assert info.value.retryable is False
    assert info.value.code == "OUTCOME_UNKNOWN"
    assert not isinstance(info.value, GatewayTimeout)
    assert state["cancel_calls"] == 1


def test_run_action_stop_event_stays_a_cooperative_stop_on_a_short_budget() -> None:
    """A real user stop must stay ``GatewayStopped`` even with an expired budget."""

    state: dict[str, Any] = {"cancelled": False, "cancel_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith(":invoke"):
            return httpx.Response(
                202, json={"ok": True, "data": {"invocation_id": "inv-stop"}}
            )
        if path == "/invocations/inv-stop/events":
            return httpx.Response(200, content=b": keepalive\n\n")
        if path == "/invocations/inv-stop/cancel":
            state["cancel_calls"] += 1
            state["cancelled"] = True
            return httpx.Response(
                202,
                json={
                    "ok": True,
                    "data": {
                        "invocation_id": "inv-stop",
                        "cancel_status": "requested",
                    },
                },
            )
        if path == "/invocations/inv-stop":
            phase = "cancelled" if state["cancelled"] else "running"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {"invocation_id": "inv-stop", "phase": phase},
                },
            )
        raise AssertionError(f"unexpected request {request.method} {path}")

    async def run() -> None:
        stop_event = asyncio.Event()
        stop_event.set()
        async with make_client(handler) as client:
            await client.run_action(
                "arm/move",
                {},
                stop_event=stop_event,
                timeout_s=0.05,
                cancel_timeout_s=1.0,
                cancel_poll_interval_s=0.005,
                poll_interval_s=0.005,
            )

    with pytest.raises(GatewayStopped) as info:
        asyncio.run(run())
    assert info.value.payload["phase"] == "cancelled"
    assert not isinstance(info.value, GatewayTimeout)
    assert state["cancel_calls"] == 1


def test_run_action_unknown_phase_is_not_retryable() -> None:
    state: dict[str, Any] = {}
    handler = action_handler("inv-6", state=state, phase=lambda: "unknown")

    async def run() -> None:
        async with make_client(handler) as client:
            await client.run_action(
                "arm/move", {}, timeout_s=5.0, use_sse=False, poll_interval_s=0.001
            )

    with pytest.raises(GatewayOutcomeUnknown):
        asyncio.run(run())


def test_run_action_reports_deterministic_failure() -> None:
    state: dict[str, Any] = {}
    failure = {
        "status": "available",
        "result": {
            "status": "failed",
            "outputs": {},
            "error": {
                "code": "FORGE_TOOL_GRASP_BLOCKED",
                "message": "contact blocked",
                "retryable": False,
                "details": {},
            },
        },
    }
    handler = action_handler("inv-7", state=state, result=failure)

    async def run() -> None:
        async with make_client(handler) as client:
            await client.run_action(
                "arm/move", {}, timeout_s=5.0, use_sse=False, poll_interval_s=0.001
            )

    with pytest.raises(GatewayError) as info:
        asyncio.run(run())
    assert info.value.code == "FORGE_TOOL_GRASP_BLOCKED"
    assert info.value.retryable is False
    assert "contact blocked" in str(info.value)
    assert not isinstance(info.value, GatewayOutcomeUnknown)


def test_run_action_failure_preserves_retryable() -> None:
    state: dict[str, Any] = {}
    failure = {
        "status": "available",
        "result": {
            "status": "failed",
            "outputs": {},
            "error": {
                "code": "RESOURCE_BUSY",
                "message": "motion group is executing another goal",
                "retryable": True,
                "details": {},
            },
        },
    }
    handler = action_handler("inv-9", state=state, result=failure)

    async def run() -> None:
        async with make_client(handler) as client:
            await client.run_action(
                "arm/move", {}, timeout_s=5.0, use_sse=False, poll_interval_s=0.001
            )

    with pytest.raises(GatewayError) as info:
        asyncio.run(run())
    assert info.value.code == "RESOURCE_BUSY"
    assert info.value.retryable is True
    assert "another goal" in str(info.value)
    assert not isinstance(info.value, GatewayOutcomeUnknown)


def test_run_action_outcome_unknown_error_code() -> None:
    state: dict[str, Any] = {}
    failure = {
        "status": "available",
        "result": {
            "status": "failed",
            "outputs": {},
            "error": {
                "code": "FORGE_TOOL_OUTCOME_UNKNOWN",
                "message": "node exited",
                "retryable": False,
                "details": {},
            },
        },
    }
    handler = action_handler("inv-8", state=state, result=failure)

    async def run() -> None:
        async with make_client(handler) as client:
            await client.run_action(
                "arm/move", {}, timeout_s=5.0, use_sse=False, poll_interval_s=0.001
            )

    with pytest.raises(GatewayOutcomeUnknown):
        asyncio.run(run())


def test_run_action_dispatch_failures() -> None:
    def server_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"ok": False, "msg": "gateway busy"})

    async def run_server_error() -> None:
        async with make_client(server_error) as client:
            await client.run_action("arm/move", {}, timeout_s=1.0)

    with pytest.raises(GatewayOutcomeUnknown):
        asyncio.run(run_server_error())

    def transport_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no response", request=request)

    async def run_transport_error() -> None:
        async with make_client(transport_error) as client:
            await client.run_action("arm/move", {}, timeout_s=1.0)

    with pytest.raises(GatewayOutcomeUnknown):
        asyncio.run(run_transport_error())

    def rejected(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "ok": False,
                "msg": "arguments must be an object",
                "error": {
                    "code": "FORGE_TOOL_ARGUMENTS",
                    "message": "arguments must be an object",
                    "retryable": False,
                    "details": {},
                },
            },
        )

    async def run_rejected() -> None:
        async with make_client(rejected) as client:
            await client.run_action("arm/move", {"bad": True}, timeout_s=1.0)

    with pytest.raises(GatewayError) as info:
        asyncio.run(run_rejected())
    assert info.value.code == "FORGE_TOOL_ARGUMENTS"
    assert not isinstance(info.value, GatewayOutcomeUnknown)


def test_run_action_rejects_synchronous_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "data": {"endpoint_id": "arm", "operation": "move", "response": {}},
            },
        )

    async def run() -> None:
        async with make_client(handler) as client:
            await client.run_action("arm/move", {}, timeout_s=1.0)

    with pytest.raises(GatewayError) as info:
        asyncio.run(run())
    assert info.value.status_code == 200
    assert not isinstance(info.value, GatewayOutcomeUnknown)


def test_run_action_validates_budget() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request expected")

    async def run() -> None:
        async with make_client(handler) as client:
            await client.run_action("arm/move", {}, timeout_s=0.0)

    with pytest.raises(ValueError):
        asyncio.run(run())


def test_exception_hierarchy_is_retry_safe() -> None:
    assert issubclass(GatewayTimeout, GatewayError)
    assert issubclass(GatewayStopped, GatewayError)
    assert issubclass(GatewayOutcomeUnknown, GatewayError)
    assert GatewayOutcomeUnknown.retryable is False
    assert GatewayTimeout.retryable is True


def test_loopback_client_ignores_the_host_proxy_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed ``http_proxy``/``no_proxy`` must never reroute local loopback calls."""

    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "[::1]")

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request expected")

    client = make_client(handler)
    assert client._http().trust_env is False

    async def run() -> None:
        await client.aclose()

    asyncio.run(run())


def test_stdlib_socket_transport_queries_and_streams_sse_over_loopback() -> None:
    async def scenario() -> None:
        async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            req_line = (await reader.readline()).decode("latin-1").strip()
            parts = req_line.split()
            method, path = parts[0], parts[1]
            content_len = 0
            while True:
                hline = await reader.readline()
                if hline in (b"\r\n", b"\n", b""):
                    break
                k, _, v = hline.decode("latin-1").partition(":")
                if k.strip().lower() == "content-length":
                    content_len = int(v.strip())
            if content_len:
                await reader.readexactly(content_len)

            if method == "POST" and path == "/tools/arm/ping:invoke":
                body = json.dumps({
                    "ok": True,
                    "data": {
                        "response": {
                            "outcome": "completed",
                            "result": {"status": "succeeded", "outputs": {"pong": 42}},
                        }
                    },
                }).encode("utf-8")
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1")
                    + body
                )
            elif method == "POST" and path == "/tools/robot.move:invoke":
                body = json.dumps({"ok": True, "data": {"invocation_id": "inv-sock-1"}}).encode("utf-8")
                writer.write(
                    b"HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1")
                    + body
                )
            elif method == "GET" and path == "/invocations/inv-sock-1/events":
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                    b": keepalive\n\n"
                    b"id: 0\nevent: executor_completed\ndata: {\"type\":\"executor_completed\"}\n\n"
                )
            elif method == "GET" and path == "/invocations/inv-sock-1":
                body = json.dumps({"ok": True, "data": {"phase": "completed"}}).encode("utf-8")
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1")
                    + body
                )
            elif method == "GET" and path == "/invocations/inv-sock-1/result":
                body = json.dumps({
                    "ok": True,
                    "data": {
                        "status": "available",
                        "result": {"status": "succeeded", "outputs": {"moved": True}},
                    },
                }).encode("utf-8")
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1")
                    + body
                )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server, GatewayLoopbackClient(f"http://127.0.0.1:{port}") as client:
            q_out = await client.query("arm", "ping", {"x": 1})
            assert q_out == {"pong": 42}
            a_out = await client.run_action("robot.move", {"target": "home"})
            assert a_out == {"moved": True}

    asyncio.run(scenario())


def test_aiter_lines_decodes_utf8_split_across_chunks() -> None:
    text_line = "data: {\"label\":\"机械臂🤖状态\",\"type\":\"executor_completed\"}\r\n\r\n"
    encoded = text_line.encode("utf-8")
    # Split right inside both the 3-byte CJK character and the 4-byte emoji.
    cjk_pos = encoded.index("臂".encode()) + 1
    emoji_pos = encoded.index("🤖".encode()) + 2
    chunks = [encoded[:cjk_pos], encoded[cjk_pos:emoji_pos], encoded[emoji_pos:]]

    async def collect() -> tuple[list[str], list[str]]:
        sync_resp = LoopbackResponse(200, stream_chunks=chunks)
        sync_lines = [line async for line in sync_resp.aiter_lines()]

        async def gen() -> Any:
            for item in chunks:
                yield item

        async_resp = LoopbackResponse(200, stream_chunks=gen())
        async_lines = [line async for line in async_resp.aiter_lines()]
        return sync_lines, async_lines

    sync_lines, async_lines = asyncio.run(collect())
    expected = ['data: {"label":"机械臂🤖状态","type":"executor_completed"}', ""]
    assert sync_lines == expected
    assert async_lines == expected


def test_is_transport_timeout_inspects_full_mro() -> None:
    from forge_tool.loopback_client import _is_transport_timeout

    class BaseTimeoutFailure(Exception):
        pass

    class LeafReadStall(BaseTimeoutFailure):
        pass

    assert _is_transport_timeout(LeafReadStall("stalled")) is True


def test_socket_empty_body_post_sends_content_length_zero_and_ipv6_host() -> None:
    seen_headers: dict[str, dict[str, str]] = {}

    async def scenario() -> None:
        cancelled = False

        async def handle_client(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            nonlocal cancelled
            req_line = (await reader.readline()).decode("latin-1").strip()
            method, path, _ = req_line.split()
            headers: dict[str, str] = {}
            while True:
                hline = await reader.readline()
                if hline in (b"\r\n", b"\n", b""):
                    break
                k, _, v = hline.decode("latin-1").partition(":")
                headers[k.strip().lower()] = v.strip()
            content_len = int(headers.get("content-length", "0"))
            if content_len > 0:
                await reader.readexactly(content_len)
            seen_headers[f"{method} {path}"] = headers

            if path == "/tools/arm/move:invoke":
                body = b'{"ok":true,"data":{"invocation_id":"inv-cl0"}}'
                writer.write(
                    b"HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1")
                    + body
                )
            elif path == "/invocations/inv-cl0/cancel":
                body = b'{"ok":true,"data":{"invocation_id":"inv-cl0","cancel_status":"unsupported"}}'
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1")
                    + body
                )
            elif path == "/invocations/inv-cl0/stop":
                cancelled = True
                body = b'{"ok":true,"data":{"invocation_id":"inv-cl0","stop_status":"requested"}}'
                writer.write(
                    b"HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1")
                    + body
                )
            elif path == "/invocations/inv-cl0":
                phase = "stopped" if cancelled else "running"
                body = json.dumps({"ok": True, "data": {"phase": phase}}).encode("utf-8")
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1")
                    + body
                )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        stop_event = asyncio.Event()
        stop_event.set()
        async with server, GatewayLoopbackClient(f"http://127.0.0.1:{port}") as client:
            with pytest.raises(GatewayStopped):
                await client.run_action(
                    ("arm", "move"),
                    {},
                    stop_event=stop_event,
                    use_sse=False,
                    timeout_s=2.0,
                    cancel_timeout_s=1.0,
                    poll_interval_s=0.005,
                )

        assert seen_headers["POST /invocations/inv-cl0/cancel"]["content-length"] == "0"
        assert seen_headers["POST /invocations/inv-cl0/stop"]["content-length"] == "0"

        # Also check bracketed IPv6 Host header formatting when ::1 loopback is available.
        try:
            v6_server = await asyncio.start_server(handle_client, "::1", 0)
        except OSError:
            return
        v6_port = v6_server.sockets[0].getsockname()[1]
        async with v6_server:
            from forge_tool.loopback_client import _StdlibSocketTransport

            transport = _StdlibSocketTransport()
            req = LoopbackRequest(
                "POST",
                LoopbackURL.parse(f"http://[::1]:{v6_port}", "/invocations/inv-cl0/cancel"),
                headers={},
            )
            resp = await transport.send(req, timeout_s=2.0)
            assert resp.status_code == 200
            assert seen_headers["POST /invocations/inv-cl0/cancel"]["host"] == f"[::1]:{v6_port}"

    asyncio.run(scenario())


def test_socket_mid_body_disconnect_and_truncated_chunked_stream() -> None:
    from forge_tool.loopback_client import _StdlibSocketTransport

    async def scenario() -> None:
        async def handle_client(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            req_line = (await reader.readline()).decode("latin-1").strip()
            _method, path, _ = req_line.split()
            content_len = 0
            while True:
                hline = await reader.readline()
                if hline in (b"\r\n", b"\n", b""):
                    break
                k, _, v = hline.decode("latin-1").partition(":")
                if k.strip().lower() == "content-length":
                    content_len = int(v.strip())
            if content_len > 0:
                await reader.readexactly(content_len)

            if path == "/tools/arm/midbody:invoke":
                # Advertise 120 bytes on 202 Accepted, send partial body, and disconnect.
                writer.write(
                    b"HTTP/1.1 202 Accepted\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: 120\r\n\r\n"
                    b'{"ok":true,"data":'
                )
            elif path == "/chunked-truncated":
                # Send one valid chunk and close without terminating 0\r\n\r\n.
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                    b"7\r\n{\"a\":1}\r\n"
                )
            elif path == "/chunked-trailers":
                payload = b'{"ok":true}'
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                    + f"{len(payload):x}\r\n".encode("latin-1")
                    + payload
                    + b"\r\n0\r\nX-Checksum: deadbeef\r\n\r\n"
                )
            elif path == "/tools/arm/chunked_act:invoke":
                writer.write(
                    b"HTTP/1.1 202 Accepted\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                    b"8\r\n{\"ok\":tr\r\n"
                )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        async with server:
            async with GatewayLoopbackClient(base) as client:
                with pytest.raises(GatewayOutcomeUnknown) as mid_err:
                    await client.run_action(("arm", "midbody"), {}, timeout_s=2.0)
                assert mid_err.value.retryable is False

                with pytest.raises(GatewayOutcomeUnknown) as chunk_act_err:
                    await client.run_action(("arm", "chunked_act"), {}, timeout_s=2.0)
                assert chunk_act_err.value.retryable is False

            transport = _StdlibSocketTransport()
            with pytest.raises(LoopbackTransportError, match="truncated chunked"):
                await transport.send(
                    LoopbackRequest("GET", LoopbackURL.parse(base, "/chunked-truncated"), {}),
                    timeout_s=2.0,
                )

            ok_resp = await transport.send(
                LoopbackRequest("GET", LoopbackURL.parse(base, "/chunked-trailers"), {}),
                timeout_s=2.0,
            )
            assert ok_resp.json() == {"ok": True}

    asyncio.run(scenario())


def test_socket_resolve_terminal_disconnect_and_utf8_chunk_split_sse() -> None:
    async def scenario() -> None:
        async def handle_client(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            req_line = (await reader.readline()).decode("latin-1").strip()
            _method, path, _ = req_line.split()
            content_len = 0
            while True:
                hline = await reader.readline()
                if hline in (b"\r\n", b"\n", b""):
                    break
                k, _, v = hline.decode("latin-1").partition(":")
                if k.strip().lower() == "content-length":
                    content_len = int(v.strip())
            if content_len > 0:
                await reader.readexactly(content_len)

            if path == "/tools/arm/drop_result:invoke":
                body = b'{"ok":true,"data":{"invocation_id":"inv-drop"}}'
                writer.write(
                    b"HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1")
                    + body
                )
            elif path == "/invocations/inv-drop/events":
                # Split a multi-byte UTF-8 SSE payload across two chunk writes.
                sse_bytes = (
                    'data: {"note":"状态完成🤖","type":"executor_completed"}\n\n'
                ).encode()
                split_idx = sse_bytes.index("态".encode()) + 1
                first, second = sse_bytes[:split_idx], sse_bytes[split_idx:]
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                    + f"{len(first):x}\r\n".encode("latin-1")
                    + first
                    + b"\r\n"
                )
                await writer.drain()
                await asyncio.sleep(0.005)
                writer.write(
                    f"{len(second):x}\r\n".encode("latin-1")
                    + second
                    + b"\r\n0\r\n\r\n"
                )
            elif path == "/invocations/inv-drop":
                body = b'{"ok":true,"data":{"phase":"completed"}}'
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1")
                    + body
                )
            elif path == "/invocations/inv-drop/result":
                # Abrupt disconnect while fetching terminal result -> GatewayOutcomeUnknown!
                writer.close()
                await writer.wait_closed()
                return

            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server, GatewayLoopbackClient(f"http://127.0.0.1:{port}") as client:
            with pytest.raises(GatewayOutcomeUnknown) as exc_info:
                await client.run_action(("arm", "drop_result"), {}, timeout_s=2.0)
            assert exc_info.value.code == "OUTCOME_UNKNOWN"
            assert exc_info.value.retryable is False

    asyncio.run(scenario())


def test_socket_task_cancellation_closes_client_socket_cleanly_and_shares_deadline() -> None:
    from forge_tool.loopback_client import _StdlibSocketTransport

    async def scenario() -> None:
        accepted = asyncio.Event()
        client_closed = asyncio.Event()

        async def handle_client(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            req_line = (await reader.readline()).decode("latin-1").strip()
            _method, path, _ = req_line.split()
            while True:
                hline = await reader.readline()
                if hline in (b"\r\n", b"\n", b""):
                    break
            if path == "/hang":
                accepted.set()
                try:
                    # Wait for the cancelled client to close its socket (EOF).
                    while await reader.read(256):
                        pass
                    client_closed.set()
                finally:
                    writer.close()
                    await writer.wait_closed()
            elif path == "/trickle-headers":
                writer.write(b"HTTP/1.1 200 OK\r\n")
                await writer.drain()
                for idx in range(5):
                    await asyncio.sleep(0.03)
                    writer.write(f"X-Step-{idx}: {idx}\r\n".encode("latin-1"))
                    await writer.drain()
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        transport = _StdlibSocketTransport()
        async with server:
            task = asyncio.create_task(
                transport.send(
                    LoopbackRequest("GET", LoopbackURL.parse(base, "/hang"), {}),
                    timeout_s=5.0,
                )
            )
            await asyncio.wait_for(accepted.wait(), timeout=1.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(client_closed.wait(), timeout=1.0)

            # Each header arrives in 30ms (< 80ms), but 5 headers take 150ms (> 80ms):
            # shared deadline must trigger LoopbackTimeoutError instead of multiplying budget.
            with pytest.raises(LoopbackTimeoutError):
                await transport.send(
                    LoopbackRequest(
                        "GET", LoopbackURL.parse(base, "/trickle-headers"), {}
                    ),
                    timeout_s=0.08,
                )

    asyncio.run(scenario())


def test_cancel_retries_transient_503_and_early_stop_uses_cancel_deadline(
    recwarn: pytest.WarningsRecorder,
) -> None:
    """_cancel_and_confirm retries transient POST /cancel failures, early stop bounds
    _resolve_terminal to cancel_timeout_s, and expired deadlines emit no RuntimeWarning."""
    import warnings

    warnings.simplefilter("always", RuntimeWarning)
    cancel_calls = 0
    seen_result_timeouts: list[float | None] = []

    def handler(request: LoopbackRequest) -> LoopbackResponse:
        nonlocal cancel_calls
        if request.url.path == "/tools/arm/move:invoke":
            return _HttpxShim.Response(
                202, json={"ok": True, "data": {"invocation_id": "inv-retry-c"}}
            )
        if request.url.path == "/invocations/inv-retry-c/cancel":
            cancel_calls += 1
            if cancel_calls == 1:
                return _HttpxShim.Response(503, json={"ok": False})
            return _HttpxShim.Response(202, json={"ok": True})
        if request.url.path == "/invocations/inv-retry-c":
            # Once the second cancel succeeds, assume the action actually finished just before
            # cancel took effect so run_action proceeds into _resolve_terminal -> _fetch_result.
            phase = "completed" if cancel_calls >= 2 else "running"
            return _HttpxShim.Response(200, json={"ok": True, "data": {"phase": phase}})
        if request.url.path == "/invocations/inv-retry-c/result":
            return _HttpxShim.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "status": "available",
                        "result": {"status": "succeeded", "outputs": {"done": True}},
                    },
                },
            )
        return _HttpxShim.Response(404, json={"ok": False})

    async def scenario() -> None:
        stop_event = asyncio.Event()
        stop_event.set()
        transport = MockLoopbackTransport(handler)
        orig_send = transport.send

        async def recording_send(
            request: LoopbackRequest, *, timeout_s: float, stream: bool = False
        ) -> LoopbackResponse:
            if request.url.path.endswith("/result"):
                seen_result_timeouts.append(timeout_s)
            return await orig_send(request, timeout_s=timeout_s, stream=stream)

        transport.send = recording_send  # type: ignore[method-assign]
        async with GatewayLoopbackClient(transport=transport) as client:
            out = await client.run_action(
                ("arm", "move"),
                {},
                stop_event=stop_event,
                use_sse=False,
                timeout_s=300.0,
                cancel_timeout_s=1.2,
                poll_interval_s=0.01,
                cancel_poll_interval_s=0.01,
            )
            assert out == {"done": True}
            assert cancel_calls == 2
            assert len(seen_result_timeouts) == 1
            assert seen_result_timeouts[0] is not None
            # Must be bounded by cancel_timeout_s (<= 1.2s), NOT action timeout_s (300s).
            assert seen_result_timeouts[0] <= 1.25

        # Also exercise immediate zero-remaining deadline on _StdlibSocketTransport.send
        # to verify no un-awaited coroutine RuntimeWarning is emitted.
        from forge_tool.loopback_client import _StdlibSocketTransport

        sock_transport = _StdlibSocketTransport()
        with pytest.raises(LoopbackTimeoutError):
            await sock_transport.send(
                LoopbackRequest(
                    "GET", LoopbackURL.parse("http://127.0.0.1:9", "/ping"), {}
                ),
                timeout_s=1e-9,
            )

    asyncio.run(scenario())
    unawaited = [
        w for w in recwarn if issubclass(w.category, RuntimeWarning) and "never awaited" in str(w.message)
    ]
    assert unawaited == []
