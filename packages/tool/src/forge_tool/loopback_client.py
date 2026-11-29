"""Local Gateway HTTP/SSE loopback client with cascade-cancel safety.

The client is shared by primitive nodes and orchestration sandboxes. It requires
only the Python 3.11+ standard library at runtime (while remaining compatible
with injected ``httpx.AsyncBaseTransport`` or :class:`MockLoopbackTransport`
doubles in unit tests). It never guesses a terminal state: an Action is only
reported as stopped once the Gateway has confirmed a real ``cancelled`` or
``stopped`` result, and any unconfirmed outcome surfaces as
:class:`GatewayOutcomeUnknown`, which is explicitly not retryable.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import math
import ssl
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import urlsplit

DEFAULT_BASE_URL = "http://127.0.0.1:9001"

_HTTP_OK = 200
_HTTP_ACCEPTED = 202
_HTTP_NOT_FOUND = 404

_TERMINAL_PHASES = frozenset({"completed", "failed", "cancelled", "stopped", "unknown"})
_TERMINAL_EVENTS = frozenset(
    {"executor_completed", "executor_failed", "cancelled", "stopped"}
)
_EVENT_PHASES = {
    "executor_completed": "completed",
    "executor_failed": "failed",
    "cancelled": "cancelled",
    "stopped": "stopped",
}
_STOP_POLL_S = 0.05
_DEFAULT_CANCEL_POLL_S = 0.1
_TIMEOUT_CODE = "FORGE_TOOL_GATEWAY_TIMEOUT"
_TRANSPORT_CODE = "FORGE_TOOL_TRANSPORT_ERROR"
_DISPATCH_TIMEOUT_CODE = "FORGE_TOOL_DISPATCH_TIMEOUT"
_DISPATCH_TRANSPORT_CODE = "FORGE_TOOL_DISPATCH_TRANSPORT_ERROR"
_UNCONFIRMED_CODE = "OUTCOME_UNKNOWN"
_UNREACHABLE_CODE = "FORGE_TOOL_ACTION_UNREACHABLE"


class LoopbackTransportError(OSError):
    """Transport-level failure raised by a loopback HTTP transport."""


class LoopbackTimeoutError(LoopbackTransportError):
    """Timeout raised by a loopback HTTP transport."""


@dataclass(frozen=True, slots=True)
class LoopbackURL:
    """Minimal parsed URL view exposed to :class:`MockLoopbackTransport` handlers."""

    raw: str
    scheme: str
    host: str
    port: int
    path: str
    query: str = ""

    @classmethod
    def parse(cls, base_url: str, path: str) -> LoopbackURL:
        full = f"{base_url.rstrip('/')}/{path.lstrip('/')}" if not path.startswith("http") else path
        parts = urlsplit(full)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"unsupported loopback URL {full!r}")
        default_port = 443 if scheme == "https" else 80
        return cls(
            raw=full,
            scheme=scheme,
            host=parts.hostname,
            port=parts.port or default_port,
            path=parts.path or "/",
            query=parts.query,
        )

    @property
    def target(self) -> str:
        return f"{self.path}?{self.query}" if self.query else self.path


class LoopbackRequest:
    """HTTP request passed to :class:`MockLoopbackTransport` handlers."""

    def __init__(
        self,
        method: str,
        url: LoopbackURL,
        headers: Mapping[str, str],
        content: bytes = b"",
    ) -> None:
        self.method = method.upper()
        self.url = url
        self.headers = {k.lower(): str(v) for k, v in headers.items()}
        self.content = bytes(content)

    def read(self) -> bytes:
        return self.content

    def json(self) -> Any:
        return json.loads(self.content.decode("utf-8"))


class LoopbackResponse:
    """Buffered or streaming HTTP response returned by a loopback transport."""

    def __init__(
        self,
        status_code: int = _HTTP_OK,
        *,
        json_data: Any = None,
        content: bytes | str | None = None,
        headers: Mapping[str, str] | None = None,
        stream_chunks: Iterable[bytes | str] | AsyncIterator[bytes | str] | None = None,
        on_close: Callable[[], Any] | None = None,
    ) -> None:
        self.status_code = int(status_code)
        self.headers = {k.lower(): str(v) for k, v in (headers or {}).items()}
        self._stream_chunks = stream_chunks
        self._on_close = on_close
        if json_data is not None:
            self._body = json.dumps(json_data).encode("utf-8")
        elif isinstance(content, str):
            self._body = content.encode("utf-8")
        elif content is not None:
            self._body = bytes(content)
        else:
            self._body = b""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._on_close is not None:
            outcome = self._on_close()
            if asyncio.iscoroutine(outcome):
                await outcome

    def json(self) -> Any:
        return json.loads(self._body.decode("utf-8"))

    async def aiter_lines(self) -> AsyncIterator[str]:
        buffer = ""
        if self._stream_chunks is None:
            text = self._body.decode("utf-8", errors="replace")
            for line in text.splitlines():
                yield line
            return
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        if hasattr(self._stream_chunks, "__aiter__"):
            async for chunk in self._stream_chunks:  # type: ignore[union-attr]
                piece = (
                    decoder.decode(chunk, final=False)
                    if isinstance(chunk, bytes)
                    else decoder.decode(b"", final=True) + chunk
                )
                buffer += piece
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    yield line.rstrip("\r")
        else:
            for chunk in self._stream_chunks:
                piece = (
                    decoder.decode(chunk, final=False)
                    if isinstance(chunk, bytes)
                    else decoder.decode(b"", final=True) + chunk
                )
                buffer += piece
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    yield line.rstrip("\r")
                await asyncio.sleep(0)
        buffer += decoder.decode(b"", final=True)
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            yield line.rstrip("\r")
        if buffer:
            yield buffer.rstrip("\r")


class MockLoopbackTransport:
    """In-memory stdlib transport double for testing :class:`GatewayLoopbackClient`."""

    trust_env: bool = False

    def __init__(
        self,
        handler: Callable[[LoopbackRequest], LoopbackResponse | Any],
    ) -> None:
        if not callable(handler):
            raise TypeError("handler must be callable")
        self._handler = handler

    async def send(
        self,
        request: LoopbackRequest,
        *,
        timeout_s: float,
        stream: bool = False,
    ) -> LoopbackResponse:
        del stream
        try:
            outcome = self._handler(request)
            if asyncio.iscoroutine(outcome):
                response = await asyncio.wait_for(outcome, timeout=timeout_s)
            else:
                response = outcome
        except TimeoutError as exc:
            raise LoopbackTimeoutError(str(exc)) from exc
        if not isinstance(response, LoopbackResponse):
            raise TypeError("MockLoopbackTransport handler must return a LoopbackResponse")
        return response

    async def aclose(self) -> None:
        return None


class _StdlibSocketTransport:
    """Dependency-free HTTP/1.1 + SSE transport ignoring proxy environment variables."""

    trust_env: bool = False

    async def aclose(self) -> None:
        return None

    async def send(
        self,
        request: LoopbackRequest,
        *,
        timeout_s: float,
        stream: bool = False,
    ) -> LoopbackResponse:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s

        def _remaining() -> float:
            rem = deadline - loop.time()
            if rem <= 0.0:
                raise TimeoutError(f"request timed out: {request.url.raw}")
            return rem

        ssl_ctx = ssl.create_default_context() if request.url.scheme == "https" else None
        try:
            rem = _remaining()
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(request.url.host, request.url.port, ssl=ssl_ctx),
                timeout=rem,
            )
        except TimeoutError as exc:
            raise LoopbackTimeoutError(f"connect timed out: {request.url.raw}") from exc
        except OSError as exc:
            raise LoopbackTransportError(str(exc)) from exc

        try:
            host_fmt = (
                f"[{request.url.host}]"
                if ":" in request.url.host and not request.url.host.startswith("[")
                else request.url.host
            )
            default_port = 443 if request.url.scheme == "https" else 80
            host_header = (
                host_fmt
                if request.url.port == default_port
                else f"{host_fmt}:{request.url.port}"
            )
            lowered_headers = {str(k).lower(): str(v) for k, v in request.headers.items()}
            wire_headers = {
                "host": host_header,
                "connection": "close",
                **lowered_headers,
            }
            if (
                request.content or request.method.upper() in {"POST", "PUT", "PATCH"}
            ) and "transfer-encoding" not in wire_headers:
                wire_headers.setdefault(
                    "content-length", str(len(request.content or b""))
                )
            head_lines = [f"{request.method} {request.url.target} HTTP/1.1"]
            for key, val in wire_headers.items():
                head_lines.append(f"{key}: {val}")
            raw_head = ("\r\n".join(head_lines) + "\r\n\r\n").encode("latin-1")

            writer.write(raw_head)
            if request.content:
                writer.write(request.content)
            rem = _remaining()
            await asyncio.wait_for(writer.drain(), timeout=rem)

            rem = _remaining()
            status_line = await asyncio.wait_for(reader.readline(), timeout=rem)
            if not status_line:
                raise LoopbackTransportError("empty HTTP status line from gateway")
            parts = status_line.decode("latin-1", errors="replace").strip().split(None, 2)
            if len(parts) < 2 or not parts[1].isdigit():
                raise LoopbackTransportError(f"malformed HTTP status line: {status_line!r}")
            status_code = int(parts[1])

            resp_headers: dict[str, str] = {}
            while True:
                rem = _remaining()
                hline = await asyncio.wait_for(reader.readline(), timeout=rem)
                if not hline:
                    raise LoopbackTransportError("truncated HTTP headers from gateway")
                if hline in (b"\r\n", b"\n"):
                    break
                decoded = hline.decode("latin-1", errors="replace").rstrip("\r\n")
                name, sep, value = decoded.partition(":")
                if sep:
                    resp_headers[name.strip().lower()] = value.strip()

            chunked = "chunked" in resp_headers.get("transfer-encoding", "").lower()

            if stream:
                async def _close_writer() -> None:
                    with contextlib.suppress(Exception):
                        writer.close()
                        await writer.wait_closed()

                return LoopbackResponse(
                    status_code,
                    headers=resp_headers,
                    stream_chunks=_iter_socket_chunks(reader, chunked=chunked),
                    on_close=_close_writer,
                )

            rem = _remaining()
            body = await asyncio.wait_for(
                _read_full_body(reader, resp_headers, chunked=chunked),
                timeout=rem,
            )
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return LoopbackResponse(status_code, content=body, headers=resp_headers)
        except LoopbackTimeoutError:
            writer.close()
            raise
        except TimeoutError as exc:
            writer.close()
            raise LoopbackTimeoutError(f"request timed out: {request.url.raw}") from exc
        except LoopbackTransportError:
            writer.close()
            raise
        except (
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            ValueError,
            OSError,
        ) as exc:
            writer.close()
            raise LoopbackTransportError(str(exc)) from exc
        except BaseException:
            writer.close()
            raise


async def _read_full_body(
    reader: asyncio.StreamReader,
    headers: Mapping[str, str],
    *,
    chunked: bool,
) -> bytes:
    try:
        if chunked:
            chunks: list[bytes] = []
            async for piece in _iter_socket_chunks(reader, chunked=True):
                chunks.append(piece)
            return b"".join(chunks)
        if "content-length" in headers:
            length = int(headers["content-length"])
            if length < 0:
                raise ValueError(f"negative content-length: {length}")
            if length == 0:
                return b""
            return await reader.readexactly(length)
        return await reader.read()
    except (LoopbackTimeoutError, TimeoutError):
        raise
    except LoopbackTransportError:
        raise
    except (
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        ValueError,
        OSError,
    ) as exc:
        raise LoopbackTransportError(str(exc)) from exc


async def _iter_socket_chunks(
    reader: asyncio.StreamReader, *, chunked: bool
) -> AsyncIterator[bytes]:
    try:
        if chunked:
            while True:
                size_line = await reader.readline()
                if not size_line:
                    raise LoopbackTransportError("truncated chunked HTTP response")
                token = size_line.split(b";", 1)[0].strip()
                size = int(token, 16)
                if size < 0:
                    raise ValueError(f"negative chunk size: {size}")
                if size == 0:
                    while True:
                        trailer_line = await reader.readline()
                        if trailer_line in (b"\r\n", b"\n", b""):
                            break
                    break
                data = await reader.readexactly(size)
                crlf = await reader.readexactly(2)
                if crlf != b"\r\n":
                    raise LoopbackTransportError("malformed chunk terminator")
                yield data
        else:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                yield chunk
    except (LoopbackTimeoutError, TimeoutError):
        raise
    except LoopbackTransportError:
        raise
    except (
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        ValueError,
        OSError,
    ) as exc:
        raise LoopbackTransportError(str(exc)) from exc


def _is_transport_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (LoopbackTimeoutError, TimeoutError)):
        return True
    return any("Timeout" in cls.__name__ for cls in type(exc).__mro__)


def _is_transport_error(exc: BaseException) -> bool:
    if isinstance(exc, (LoopbackTransportError, OSError)):
        return True
    return any(cls.__name__ == "HTTPError" for cls in type(exc).__mro__)


class GatewayError(RuntimeError):
    """A deterministic Gateway rejection."""

    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        payload: Mapping[str, Any] | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.payload: dict[str, Any] = {} if payload is None else dict(payload)
        if retryable is not None:
            self.retryable = retryable


class GatewayTimeout(GatewayError):
    """The Gateway did not answer within the client-side wait budget."""

    retryable = True


class GatewayStopped(GatewayError):
    """The invocation reached a confirmed ``cancelled`` / ``stopped`` terminal state."""


class GatewayOutcomeUnknown(GatewayError):
    """The real mechanical outcome cannot be confirmed.

    This is never retryable: the caller must reconcile read-only state and
    perception before issuing any further motion command.
    """

    retryable = False


@dataclass(frozen=True, slots=True)
class _Route:
    tool_id: str | None
    endpoint_id: str | None
    operation: str | None
    arguments: dict[str, Any]

    @property
    def path(self) -> str:
        if self.endpoint_id is not None and self.operation is not None:
            return f"/tools/{self.endpoint_id}/{self.operation}:invoke"
        return f"/tools/{self.tool_id}:invoke"


def _segment(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    segment = value.strip()
    if "/" in segment or "?" in segment or "#" in segment:
        raise ValueError(f"{field} must not contain '/', '?' or '#'")
    return segment


def _normalize_route(
    tool_id: object,
    second: object,
    *,
    args: Mapping[str, Any] | None,
    endpoint_id: str | None,
    operation: str | None,
) -> _Route:
    """Accept ``tool_id``, ``endpoint/operation``, ``(endpoint, operation)`` and
    ``(endpoint, operation, args)`` forms."""

    positional_args: Mapping[str, Any] | None = None
    if isinstance(second, Mapping):
        positional_args = second
    elif second is not None and not isinstance(second, str):
        raise TypeError("the second argument must be an arguments mapping or an operation")
    if args is not None and positional_args is not None:
        raise ValueError("arguments were provided both positionally and by keyword")
    if args is not None and not isinstance(args, Mapping):
        raise TypeError("args must be a mapping or None")
    arguments = dict(args if args is not None else positional_args or {})
    if endpoint_id is not None or operation is not None:
        if endpoint_id is None or operation is None:
            raise ValueError("endpoint_id and operation must be provided together")
        return _Route(
            tool_id=None,
            endpoint_id=_segment(endpoint_id, "endpoint_id"),
            operation=_segment(operation, "operation"),
            arguments=arguments,
        )
    if isinstance(tool_id, bytes):
        raise TypeError("tool_id must be a string or a two-item sequence")
    if isinstance(tool_id, str):
        if isinstance(second, str):
            return _Route(
                tool_id=None,
                endpoint_id=_segment(tool_id, "endpoint_id"),
                operation=_segment(second, "operation"),
                arguments=arguments,
            )
        if "/" in tool_id:
            endpoint, _, operation_name = tool_id.partition("/")
            return _Route(
                tool_id=None,
                endpoint_id=_segment(endpoint, "endpoint_id"),
                operation=_segment(operation_name, "operation"),
                arguments=arguments,
            )
        return _Route(
            tool_id=_segment(tool_id, "tool_id"),
            endpoint_id=None,
            operation=None,
            arguments=arguments,
        )
    if isinstance(tool_id, Sequence):
        parts = list(tool_id)
        if len(parts) == 3:
            sequence_args = parts.pop()
            if not isinstance(sequence_args, Mapping):
                raise TypeError("the third sequence item must be an arguments mapping")
            if args is not None or positional_args is not None:
                raise ValueError("arguments were provided both positionally and by keyword")
            arguments = dict(sequence_args)
        if len(parts) != 2:
            raise ValueError("a tool identity sequence must contain endpoint and operation")
        return _Route(
            tool_id=None,
            endpoint_id=_segment(parts[0], "endpoint_id"),
            operation=_segment(parts[1], "operation"),
            arguments=arguments,
        )
    raise TypeError("tool_id must be a string or a two-item sequence")


def _event_is_set(stop_event: object) -> bool:
    if stop_event is None:
        return False
    is_set = getattr(stop_event, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:  # noqa: BLE001
            return False
    if callable(stop_event):
        return bool(stop_event())
    raise TypeError("stop_event must expose is_set() or be callable")


def _resolve_event_type(event_type: str, data_lines: list[str]) -> str | None:
    if event_type:
        return event_type
    if not data_lines:
        return None
    try:
        payload = json.loads("\n".join(data_lines))
    except ValueError:
        return None
    if isinstance(payload, Mapping):
        value = payload.get("type")
        if isinstance(value, str) and value:
            return value
    return None


async def _sse_event_types(response: Any) -> AsyncIterator[str]:
    """Yield the event type of every fully received Server-Sent Event frame."""

    event_type = ""
    data_lines: list[str] = []
    async for raw in response.aiter_lines():
        line = raw.rstrip("\r")
        if line == "":
            resolved = _resolve_event_type(event_type, data_lines)
            if resolved is not None:
                yield resolved
            event_type = ""
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        field, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if field == "event":
            event_type = value
        elif field == "data":
            data_lines.append(value)
    resolved = _resolve_event_type(event_type, data_lines)
    if resolved is not None:
        yield resolved


class GatewayLoopbackClient:
    """Async loopback client for the local Forge Gateway control API."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        transport: Any = None,
        timeout_s: float = 30.0,
        caller_id: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty string")
        timeout = float(timeout_s)
        if not math.isfinite(timeout) or timeout <= 0.0:
            raise ValueError("timeout_s must be finite and greater than zero")
        if caller_id is not None and (not isinstance(caller_id, str) or not caller_id.strip()):
            raise ValueError("caller_id must be a non-empty string or None")
        LoopbackURL.parse(base_url, "/")
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout
        self.caller_id = caller_id
        self._transport = transport
        self._headers = {str(k): str(v) for k, v in (headers or {}).items()}
        self._client: Any = None
        self._using_httpx = False
        self._query_route_cache: dict[str, tuple[str, str]] = {}

    # ------------------------------------------------------------ life cycle

    async def __aenter__(self) -> Self:
        self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    def open(self) -> None:
        """Create the underlying transport client if it does not exist yet."""

        self._ensure_client()

    async def aclose(self) -> None:
        client, self._client = self._client, None
        self._using_httpx = False
        if client is not None:
            await client.aclose()

    def _http(self) -> Any:
        return self._ensure_client()

    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        if self._transport is None:
            self._client = _StdlibSocketTransport()
            self._using_httpx = False
        elif isinstance(self._transport, MockLoopbackTransport) or hasattr(
            self._transport, "send"
        ):
            self._client = self._transport
            self._using_httpx = False
        elif callable(self._transport) and not hasattr(
            self._transport, "handle_async_request"
        ):
            self._client = MockLoopbackTransport(self._transport)
            self._using_httpx = False
        else:
            import httpx  # Optional: used only when an httpx transport double is passed.

            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                transport=self._transport,
                headers=self._headers,
                timeout=httpx.Timeout(self.timeout_s),
                trust_env=False,
            )
            self._using_httpx = True
        return self._client

    # --------------------------------------------------------------- request

    def _invoke_body(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {"arguments": dict(arguments)}
        if self.caller_id is not None:
            body["caller_id"] = self.caller_id
        return body

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        timeout_s: float | None = None,
        headers: Mapping[str, str] | None = None,
        stream: bool = False,
    ) -> Any:
        client = self._ensure_client()
        timeout = self.timeout_s if timeout_s is None else timeout_s
        if self._using_httpx:
            import httpx

            if stream:
                return client.stream(
                    method,
                    path,
                    json=dict(body) if body is not None else None,
                    timeout=httpx.Timeout(timeout, read=None),
                    headers=dict(headers or {}),
                )
            return await client.request(
                method,
                path,
                json=dict(body) if body is not None else None,
                timeout=timeout,
                headers=dict(headers or {}),
            )

        merged_headers = {**self._headers, **(dict(headers or {}))}
        content = b""
        if body is not None:
            content = json.dumps(dict(body), separators=(",", ":")).encode("utf-8")
            merged_headers.setdefault("content-type", "application/json")
        request = LoopbackRequest(
            method=method,
            url=LoopbackURL.parse(self.base_url, path),
            headers=merged_headers,
            content=content,
        )
        return await client.send(request, timeout_s=timeout, stream=stream)

    @staticmethod
    def _json(response: Any) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise GatewayError(
                f"gateway returned a non-JSON response (status {response.status_code})",
                status_code=response.status_code,
            ) from exc
        if not isinstance(payload, dict):
            raise GatewayError(
                "gateway response must be a JSON object",
                status_code=response.status_code,
            )
        return payload

    @staticmethod
    def _payload_or_empty(response: Any) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _error_from_payload(
        payload: Mapping[str, Any], status_code: int
    ) -> GatewayError:
        error = payload.get("error")
        code: str | None = None
        retryable = False
        message = payload.get("msg")
        if isinstance(error, Mapping):
            raw_code = error.get("code")
            code = raw_code if isinstance(raw_code, str) else None
            raw_message = error.get("message")
            if isinstance(raw_message, str) and raw_message.strip():
                message = raw_message
            retryable = error.get("retryable") is True
        text = message if isinstance(message, str) and message.strip() else "gateway error"
        label = f"{code}: {text}" if code else text
        return GatewayError(
            f"{label} (status {status_code})",
            code=code,
            status_code=status_code,
            payload=payload,
            retryable=retryable,
        )

    # ----------------------------------------------------------------- query

    async def query(
        self,
        tool_id: str | Sequence[str] | None = None,
        operation_or_args: Mapping[str, Any] | str | None = None,
        args: Mapping[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
        endpoint_id: str | None = None,
        operation: str | None = None,
    ) -> dict[str, Any]:
        """Run one synchronous Query and return its ``result.outputs`` payload."""

        route = _normalize_route(
            tool_id,
            operation_or_args,
            args=args,
            endpoint_id=endpoint_id,
            operation=operation,
        )
        if route.endpoint_id is None or route.operation is None:
            assert route.tool_id is not None
            resolved_endpoint, resolved_operation = await self._resolve_query_route(
                route.tool_id, timeout_s=timeout_s
            )
            route = _Route(
                tool_id=route.tool_id,
                endpoint_id=resolved_endpoint,
                operation=resolved_operation,
                arguments=route.arguments,
            )
        payload, status_code = await self._invoke_query(route, timeout_s=timeout_s)
        return self._query_outputs(payload, status_code)

    async def _invoke_query(
        self, route: _Route, *, timeout_s: float | None
    ) -> tuple[dict[str, Any], int]:
        body = self._invoke_body(route.arguments)
        try:
            response = await self._request("POST", route.path, body=body, timeout_s=timeout_s)
        except Exception as exc:
            if _is_transport_timeout(exc):
                raise GatewayTimeout(
                    f"gateway query timed out: {route.path}", code=_TIMEOUT_CODE
                ) from exc
            if _is_transport_error(exc):
                raise GatewayError(
                    f"gateway query transport error: {route.path}",
                    code=_TRANSPORT_CODE,
                    retryable=True,
                ) from exc
            raise
        payload = self._json(response)
        if response.status_code >= 400 or payload.get("ok") is False:
            raise self._error_from_payload(payload, response.status_code)
        return payload, response.status_code

    async def _resolve_query_route(
        self, tool_id: str, *, timeout_s: float | None
    ) -> tuple[str, str]:
        cached = self._query_route_cache.get(tool_id)
        if cached is not None:
            return cached
        path = f"/tools/{tool_id}"
        try:
            response = await self._request("GET", path, timeout_s=timeout_s)
        except Exception as exc:
            if _is_transport_timeout(exc):
                raise GatewayTimeout(
                    f"gateway tool lookup timed out: {path}", code=_TIMEOUT_CODE
                ) from exc
            if _is_transport_error(exc):
                raise GatewayError(
                    f"gateway tool lookup transport error: {path}",
                    code=_TRANSPORT_CODE,
                    retryable=True,
                ) from exc
            raise
        payload = self._json(response)
        if response.status_code >= 400 or payload.get("ok") is False:
            raise self._error_from_payload(payload, response.status_code)
        data = payload.get("data")
        if not isinstance(data, Mapping):
            raise GatewayError(
                f"gateway tool lookup for {tool_id!r} returned no tool specification",
                status_code=response.status_code,
                payload=payload,
            )
        semantics = data.get("semantics")
        if semantics is not None and semantics != "query":
            raise GatewayError(
                f"tool {tool_id!r} has semantics {semantics!r}, not 'query'",
                status_code=400,
                payload=payload,
            )
        try:
            resolved_endpoint = _segment(data.get("endpoint_id"), "endpoint_id")
            resolved_operation = _segment(data.get("operation"), "operation")
        except ValueError as exc:
            raise GatewayError(
                f"tool {tool_id!r} does not expose an invokeable Query route: {exc}",
                status_code=response.status_code,
                payload=payload,
            ) from exc
        self._query_route_cache[tool_id] = (resolved_endpoint, resolved_operation)
        return resolved_endpoint, resolved_operation

    @staticmethod
    def _query_outputs(payload: Mapping[str, Any], status_code: int) -> dict[str, Any]:
        data = payload.get("data")
        response_payload = data.get("response") if isinstance(data, Mapping) else None
        if not isinstance(response_payload, Mapping):
            raise GatewayError(
                "gateway query response did not contain data.response",
                status_code=status_code,
                payload=payload,
            )
        outcome = response_payload.get("outcome")
        if outcome != "completed":
            code, message, retryable = _error_fields(response_payload.get("error"))
            raise _query_error(
                payload,
                status_code,
                code=code,
                retryable=retryable,
                message=message or f"gateway query outcome is {outcome!r}, not 'completed'",
            )
        result = response_payload.get("result")
        if not isinstance(result, Mapping):
            raise GatewayError(
                "gateway query response did not contain data.response.result",
                status_code=status_code,
                payload=payload,
            )
        result_status = result.get("status")
        if result_status == "succeeded":
            outputs = result.get("outputs")
            if not isinstance(outputs, Mapping):
                raise GatewayError(
                    "gateway query result.outputs must be an object",
                    status_code=status_code,
                    payload=payload,
                )
            return dict(outputs)
        code, message, retryable = _error_fields(result.get("error"))
        raise _query_error(
            payload,
            status_code,
            code=code,
            retryable=retryable,
            message=message or f"gateway query result status is {result_status!r}",
        )

    # ------------------------------------------------------------ run action

    async def run_action(
        self,
        tool_id: str | Sequence[str],
        arguments: Mapping[str, Any] | str | None = None,
        args: Mapping[str, Any] | None = None,
        *,
        endpoint_id: str | None = None,
        operation: str | None = None,
        stop_event: object | None = None,
        timeout_s: float = 30.0,
        poll_interval_s: float = 0.25,
        use_sse: bool = True,
        cancel_timeout_s: float = 5.0,
        cancel_poll_interval_s: float | None = None,
    ) -> dict[str, Any]:
        """Submit one asynchronous Action and return its confirmed ``outputs``."""

        route = _normalize_route(
            tool_id,
            arguments,
            args=args,
            endpoint_id=endpoint_id,
            operation=operation,
        )
        budget_s = float(timeout_s)
        if not math.isfinite(budget_s) or budget_s <= 0.0:
            raise ValueError("timeout_s must be finite and greater than zero")
        interval = float(poll_interval_s)
        if not math.isfinite(interval) or interval <= 0.0:
            raise ValueError("poll_interval_s must be finite and greater than zero")
        cancel_budget_s = float(cancel_timeout_s)
        if not math.isfinite(cancel_budget_s) or cancel_budget_s <= 0.0:
            raise ValueError("cancel_timeout_s must be finite and greater than zero")
        cancel_interval = (
            min(interval, _DEFAULT_CANCEL_POLL_S)
            if cancel_poll_interval_s is None
            else float(cancel_poll_interval_s)
        )
        if not math.isfinite(cancel_interval) or cancel_interval <= 0.0:
            raise ValueError("cancel_poll_interval_s must be finite and greater than zero")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget_s
        body = self._invoke_body(route.arguments)
        invocation_id = await self._dispatch(route, body, budget_s)
        phase_hint = await self._await_terminal(
            invocation_id,
            deadline=deadline,
            stop_event=stop_event,
            poll_interval_s=interval,
            use_sse=use_sse,
        )
        confirmed_phase = phase_hint
        resolve_deadline = deadline
        if phase_hint in ("stop", "deadline"):
            cancel_deadline = loop.time() + cancel_budget_s
            resolve_deadline = cancel_deadline
            confirmed_phase = await self._cancel_and_confirm(
                invocation_id,
                cancel_timeout_s=cancel_budget_s,
                poll_interval_s=cancel_interval,
            )
            if confirmed_phase is None:
                raise GatewayOutcomeUnknown(
                    f"cancellation of invocation {invocation_id!r} was not confirmed "
                    f"within {cancel_budget_s} s; the real mechanical state is unknown",
                    code=_UNCONFIRMED_CODE,
                )
            if (
                phase_hint == "deadline"
                and not _event_is_set(stop_event)
                and confirmed_phase in ("cancelled", "stopped")
            ):
                raise GatewayTimeout(
                    f"action invocation {invocation_id!r} timed out after {budget_s} s "
                    f"and was {confirmed_phase}",
                    code="FORGE_TOOL_INVOKE_TIMEOUT",
                    payload={"invocation_id": invocation_id, "phase": confirmed_phase},
                )
        return await self._resolve_terminal(
            invocation_id,
            phase_hint=confirmed_phase,
            timeout_s=resolve_deadline - loop.time(),
        )

    async def _dispatch(
        self, route: _Route, body: Mapping[str, Any], budget_s: float
    ) -> str:
        try:
            response = await self._request(
                "POST", route.path, body=body, timeout_s=budget_s
            )
        except Exception as exc:
            if _is_transport_timeout(exc):
                raise GatewayOutcomeUnknown(
                    f"action dispatch timed out: {route.path}", code=_DISPATCH_TIMEOUT_CODE
                ) from exc
            if _is_transport_error(exc):
                raise GatewayOutcomeUnknown(
                    f"action dispatch transport error: {route.path}",
                    code=_DISPATCH_TRANSPORT_CODE,
                ) from exc
            raise
        if response.status_code >= 500:
            raise GatewayOutcomeUnknown(
                f"action dispatch failed with status {response.status_code}",
                status_code=response.status_code,
                payload=self._payload_or_empty(response),
                code=_DISPATCH_TRANSPORT_CODE,
            )
        try:
            payload = self._json(response)
        except GatewayError as exc:
            if response.status_code == _HTTP_ACCEPTED:
                raise GatewayOutcomeUnknown(
                    f"action dispatch returned an unreadable 202 response: {exc}",
                    status_code=response.status_code,
                    code=_UNCONFIRMED_CODE,
                ) from exc
            raise
        if response.status_code >= 400:
            raise self._error_from_payload(payload, response.status_code)
        if response.status_code != _HTTP_ACCEPTED:
            raise GatewayError(
                "action invocation must be accepted with 202, got "
                f"{response.status_code}",
                status_code=response.status_code,
                payload=payload,
                code=_UNREACHABLE_CODE,
            )
        data = payload.get("data")
        invocation_id = data.get("invocation_id") if isinstance(data, Mapping) else None
        if not isinstance(invocation_id, str) or not invocation_id.strip():
            raise GatewayOutcomeUnknown(
                "gateway accepted the action without an invocation id",
                status_code=response.status_code,
                payload=payload,
                code=_UNCONFIRMED_CODE,
            )
        return invocation_id

    # ------------------------------------------------------------- waiting

    async def _await_terminal(
        self,
        invocation_id: str,
        *,
        deadline: float,
        stop_event: object | None,
        poll_interval_s: float,
        use_sse: bool,
    ) -> str | None:
        if use_sse:
            outcome = await self._stream_terminal(
                invocation_id, deadline=deadline, stop_event=stop_event
            )
            if outcome is not None:
                return outcome
        return await self._poll_terminal(
            invocation_id,
            deadline=deadline,
            stop_event=stop_event,
            poll_interval_s=poll_interval_s,
        )

    async def _stream_terminal(
        self, invocation_id: str, *, deadline: float, stop_event: object | None
    ) -> str | None:
        stream_task = asyncio.ensure_future(
            self._consume_events(invocation_id, deadline=deadline)
        )
        watch_task = asyncio.ensure_future(self._watch(stop_event, deadline))
        try:
            await asyncio.wait(
                {stream_task, watch_task}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (stream_task, watch_task):
                task.cancel()
            results = await asyncio.gather(
                stream_task, watch_task, return_exceptions=True
            )
        for result in results:
            if isinstance(result, str):
                return result
        return None

    async def _consume_events(
        self, invocation_id: str, *, deadline: float | None = None
    ) -> str | None:
        path = f"/invocations/{invocation_id}/events"
        timeout_s: float | None = None
        if deadline is not None:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0.0:
                return None
            timeout_s = remaining
        try:
            manager = await self._request(
                "GET",
                path,
                timeout_s=timeout_s,
                headers={"accept": "text/event-stream"},
                stream=True,
            )
            async with manager as response:
                if response.status_code != _HTTP_OK:
                    return None
                async for event_type in _sse_event_types(response):
                    phase = _EVENT_PHASES.get(event_type)
                    if phase is None and event_type in _TERMINAL_EVENTS:
                        phase = "completed"
                    if phase is not None:
                        return phase
        except Exception as exc:
            if _is_transport_error(exc) or _is_transport_timeout(exc):
                return None
            raise
        return None

    @staticmethod
    async def _watch(stop_event: object | None, deadline: float) -> str:
        loop = asyncio.get_running_loop()
        while True:
            if _event_is_set(stop_event):
                return "stop"
            remaining = deadline - loop.time()
            if remaining <= 0.0:
                return "deadline"
            await asyncio.sleep(min(_STOP_POLL_S, remaining))

    async def _poll_terminal(
        self,
        invocation_id: str,
        *,
        deadline: float,
        stop_event: object | None,
        poll_interval_s: float,
    ) -> str | None:
        loop = asyncio.get_running_loop()
        while True:
            if _event_is_set(stop_event):
                return "stop"
            remaining = deadline - loop.time()
            if remaining <= 0.0:
                return "deadline"
            try:
                status = await self._fetch_status(invocation_id, timeout_s=remaining)
            except GatewayError as exc:
                if (exc.status_code or 0) < 500:
                    raise
                status = {}
            except Exception as exc:
                if not (_is_transport_error(exc) or _is_transport_timeout(exc)):
                    raise
                status = {}
            if status is None:
                raise GatewayOutcomeUnknown(
                    f"invocation {invocation_id!r} is no longer retained by the gateway",
                    code=_UNCONFIRMED_CODE,
                )
            phase = status.get("phase")
            if phase in _TERMINAL_PHASES:
                return str(phase)
            sleep_budget = deadline - loop.time()
            if sleep_budget <= 0.0:
                return "deadline"
            await asyncio.sleep(min(poll_interval_s, sleep_budget))

    # --------------------------------------------------------- confirmation

    async def _cancel_and_confirm(
        self, invocation_id: str, *, cancel_timeout_s: float, poll_interval_s: float
    ) -> str | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + cancel_timeout_s
        cancel_sent = False
        use_stop_only = False
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0.0:
                return None
            if not cancel_sent:
                try:
                    if use_stop_only:
                        cancel_sent = await self._stop_session(
                            invocation_id, timeout_s=remaining
                        )
                    else:
                        response = await self._request(
                            "POST",
                            f"/invocations/{invocation_id}/cancel",
                            timeout_s=remaining,
                        )
                        if _cancel_is_unsupported(response):
                            use_stop_only = True
                            stop_remaining = deadline - loop.time()
                            if stop_remaining > 0.0:
                                cancel_sent = await self._stop_session(
                                    invocation_id, timeout_s=stop_remaining
                                )
                        elif response.status_code < 500:
                            cancel_sent = True
                except Exception as exc:
                    if not (_is_transport_error(exc) or _is_transport_timeout(exc)):
                        raise
            remaining = deadline - loop.time()
            if remaining <= 0.0:
                return None
            try:
                status = await self._fetch_status(invocation_id, timeout_s=remaining)
            except GatewayError as exc:
                if (exc.status_code or 0) < 500:
                    raise
                status = {}
            except Exception as exc:
                if not (_is_transport_error(exc) or _is_transport_timeout(exc)):
                    raise
                status = {}
            if status is None:
                return None
            phase = status.get("phase")
            if phase in _TERMINAL_PHASES:
                return str(phase)
            sleep_budget = deadline - loop.time()
            if sleep_budget <= 0.0:
                return None
            await asyncio.sleep(min(poll_interval_s, sleep_budget))

    async def _stop_session(self, invocation_id: str, *, timeout_s: float) -> bool:
        try:
            response = await self._request(
                "POST", f"/invocations/{invocation_id}/stop", timeout_s=timeout_s
            )
            return response.status_code < 500
        except Exception as exc:
            if not (_is_transport_error(exc) or _is_transport_timeout(exc)):
                raise
            return False

    async def _fetch_status(
        self, invocation_id: str, *, timeout_s: float | None = None
    ) -> dict[str, Any] | None:
        response = await self._request(
            "GET", f"/invocations/{invocation_id}", timeout_s=timeout_s
        )
        if response.status_code == _HTTP_NOT_FOUND:
            return None
        payload = self._json(response)
        if response.status_code >= 400:
            raise self._error_from_payload(payload, response.status_code)
        data = payload.get("data")
        return dict(data) if isinstance(data, Mapping) else None

    async def _fetch_result(
        self, invocation_id: str, *, timeout_s: float | None = None
    ) -> dict[str, Any] | None:
        response = await self._request(
            "GET", f"/invocations/{invocation_id}/result", timeout_s=timeout_s
        )
        if response.status_code == _HTTP_NOT_FOUND:
            return None
        payload = self._json(response)
        if response.status_code >= 400:
            raise self._error_from_payload(payload, response.status_code)
        data = payload.get("data")
        if not isinstance(data, Mapping) or data.get("status") != "available":
            return None
        result = data.get("result")
        return dict(result) if isinstance(result, Mapping) else None

    async def _resolve_terminal(
        self,
        invocation_id: str,
        *,
        phase_hint: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = None if timeout_s is None else loop.time() + timeout_s

        def _step_timeout() -> float | None:
            if deadline is None:
                return None
            rem = deadline - loop.time()
            if rem <= 0.0:
                raise GatewayOutcomeUnknown(
                    f"timed out while confirming terminal state of invocation {invocation_id!r}",
                    code=_UNCONFIRMED_CODE,
                )
            return rem

        try:
            status = await self._fetch_status(invocation_id, timeout_s=_step_timeout())
        except GatewayOutcomeUnknown:
            raise
        except GatewayError as exc:
            if (exc.status_code or 0) >= 500 or (exc.status_code or 0) < 400:
                raise GatewayOutcomeUnknown(
                    f"failed to confirm status of invocation {invocation_id!r}: {exc}",
                    status_code=exc.status_code,
                    payload=exc.payload,
                    code=_UNCONFIRMED_CODE,
                ) from exc
            raise
        except Exception as exc:
            if _is_transport_error(exc) or _is_transport_timeout(exc):
                raise GatewayOutcomeUnknown(
                    f"transport failed while confirming status of invocation {invocation_id!r}: {exc}",
                    code=_UNCONFIRMED_CODE,
                ) from exc
            raise
        if status is None:
            raise GatewayOutcomeUnknown(
                f"invocation {invocation_id!r} is no longer retained by the gateway",
                code=_UNCONFIRMED_CODE,
            )
        phase = status.get("phase") or phase_hint
        snapshot_error = status.get("error")
        if phase == "unknown":
            raise GatewayOutcomeUnknown(
                f"invocation {invocation_id!r} closed with an unknown phase",
                payload=status,
                code=_error_code(snapshot_error) or _UNCONFIRMED_CODE,
            )
        if phase in ("cancelled", "stopped"):
            raise GatewayStopped(
                f"invocation {invocation_id!r} was {phase}",
                payload=status,
                code=_error_code(snapshot_error),
            )
        if phase not in ("completed", "failed"):
            raise GatewayOutcomeUnknown(
                f"invocation {invocation_id!r} did not reach a terminal phase "
                f"(phase {phase!r})",
                payload=status,
                code=_UNCONFIRMED_CODE,
            )
        try:
            result = await self._fetch_result(invocation_id, timeout_s=_step_timeout())
        except GatewayOutcomeUnknown:
            raise
        except GatewayError as exc:
            if (exc.status_code or 0) >= 500 or (exc.status_code or 0) < 400:
                raise GatewayOutcomeUnknown(
                    f"failed to confirm result of invocation {invocation_id!r}: {exc}",
                    status_code=exc.status_code,
                    payload=exc.payload,
                    code=_UNCONFIRMED_CODE,
                ) from exc
            raise
        except Exception as exc:
            if _is_transport_error(exc) or _is_transport_timeout(exc):
                raise GatewayOutcomeUnknown(
                    f"transport failed while confirming result of invocation {invocation_id!r}: {exc}",
                    code=_UNCONFIRMED_CODE,
                ) from exc
            raise
        if result is None:
            raise GatewayOutcomeUnknown(
                f"invocation {invocation_id!r} has no retained terminal result",
                payload=status,
                code=_UNCONFIRMED_CODE,
            )
        result_status = result.get("status")
        error = result.get("error")
        code = _error_code(error) or _error_code(snapshot_error)
        if "OUTCOME_UNKNOWN" in (code or "").upper():
            raise GatewayOutcomeUnknown(
                f"invocation {invocation_id!r} reported an unknown outcome",
                payload=result,
                code=code,
            )
        if result_status == "succeeded":
            outputs = result.get("outputs")
            return dict(outputs) if isinstance(outputs, Mapping) else {}
        if result_status in ("cancelled", "stopped"):
            raise GatewayStopped(
                f"invocation {invocation_id!r} was {result_status}",
                payload=result,
                code=code,
            )
        if result_status == "failed":
            retryable = isinstance(error, Mapping) and error.get("retryable") is True
            raw_message = error.get("message") if isinstance(error, Mapping) else None
            err_msg = (
                raw_message
                if isinstance(raw_message, str) and raw_message.strip()
                else f"invocation {invocation_id!r} failed"
            )
            raise GatewayError(
                err_msg,
                payload=result,
                code=code,
                retryable=retryable,
            )
        raise GatewayOutcomeUnknown(
            f"invocation {invocation_id!r} reported an unknown result "
            f"{result_status!r}",
            payload=result,
            code=code or _UNCONFIRMED_CODE,
        )


def _cancel_is_unsupported(response: Any) -> bool:
    if response.status_code not in (_HTTP_OK, _HTTP_ACCEPTED):
        return False
    payload = GatewayLoopbackClient._payload_or_empty(response)
    data = payload.get("data")
    return isinstance(data, Mapping) and data.get("cancel_status") == "unsupported"


def _error_code(value: object) -> str | None:
    if not isinstance(value, Mapping):
        return None
    code = value.get("code")
    return code if isinstance(code, str) and code else None


def _error_fields(value: object) -> tuple[str | None, str | None, bool]:
    if not isinstance(value, Mapping):
        return None, None, False
    raw_code = value.get("code")
    code = raw_code if isinstance(raw_code, str) and raw_code else None
    raw_message = value.get("message")
    message = raw_message if isinstance(raw_message, str) and raw_message.strip() else None
    return code, message, value.get("retryable") is True


def _query_error(
    payload: Mapping[str, Any],
    status_code: int,
    *,
    message: str,
    code: str | None = None,
    retryable: bool = False,
) -> GatewayError:
    label = f"{code}: {message}" if code else message
    text = f"{label} (status {status_code})"
    if "OUTCOME_UNKNOWN" in (code or "").upper():
        return GatewayOutcomeUnknown(
            text, code=code, status_code=status_code, payload=payload
        )
    return GatewayError(
        text,
        code=code,
        status_code=status_code,
        payload=payload,
        retryable=retryable,
    )


__all__ = [
    "DEFAULT_BASE_URL",
    "GatewayError",
    "GatewayLoopbackClient",
    "GatewayOutcomeUnknown",
    "GatewayStopped",
    "GatewayTimeout",
    "LoopbackRequest",
    "LoopbackResponse",
    "LoopbackTimeoutError",
    "LoopbackTransportError",
    "LoopbackURL",
    "MockLoopbackTransport",
]
