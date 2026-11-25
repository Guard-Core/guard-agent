from __future__ import annotations

import json
import threading
from collections.abc import AsyncGenerator, Generator
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from guard_agent.client import GuardAgentHandler
from guard_agent.exceptions import AuthenticationRejectedError, PermanentClientError
from guard_agent.models import AgentConfig, SecurityEvent

_ENCRYPTED_ONLY = (
    "This project accepts encrypted ingest only: "
    "send batches to /api/v1/events/encrypted"
)
_ALLOWLIST = "Source IP not in project allowlist"
_BATCH_MARKER = "203.0.113.7"


class Ingest:
    def __init__(self) -> None:
        self.status = 403
        self.body = b""
        self.headers: dict[str, str] = {}
        self.hits = 0


@pytest.fixture
def ingest() -> Generator[tuple[Ingest, int], None, None]:
    state = Ingest()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state.hits += 1
            self.send_response(state.status)
            for name, value in state.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(state.body)))
            self.end_headers()
            self.wfile.write(state.body)

        def do_GET(self) -> None:
            state.hits += 1
            self.send_response(state.status)
            self.send_header("Content-Length", str(len(state.body)))
            self.end_headers()
            self.wfile.write(state.body)

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state, server.server_port
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)
    assert not thread.is_alive(), thread.name


@pytest.fixture
async def agent(
    ingest: tuple[Ingest, int], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncGenerator[tuple[GuardAgentHandler, list[tuple[str, BaseException]]], None]:
    _state, port = ingest
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    GuardAgentHandler._instance = None
    errors: list[tuple[str, BaseException]] = []
    handler = GuardAgentHandler(
        AgentConfig(
            api_key="k1234567890abc",
            endpoint=f"http://127.0.0.1:{port}",
            retry_attempts=0,
            timeout=5,
            on_error=lambda stage, exc, _ctx: errors.append((stage, exc)),
        )
    )
    await handler.transport.initialize()
    handler._running = True
    yield handler, errors
    await handler.transport.close()
    GuardAgentHandler._instance = None


def _event() -> SecurityEvent:
    return SecurityEvent(
        timestamp=datetime.now(timezone.utc),
        event_type="penetration_attempt",
        ip_address=_BATCH_MARKER,
        action_taken="logged",
    )


async def _flush(handler: GuardAgentHandler) -> None:
    handler._events_retry_after = 0.0
    await handler.flush_buffer()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [_ENCRYPTED_ONLY, _ALLOWLIST])
async def test_403_policy_refusal_is_logged_dropped_and_never_resent(
    ingest: tuple[Ingest, int],
    agent: tuple[GuardAgentHandler, list[tuple[str, BaseException]]],
    caplog: pytest.LogCaptureFixture,
    reason: str,
) -> None:
    state, _port = ingest
    handler, errors = agent
    state.status = 403
    state.body = json.dumps({"detail": reason}).encode()
    await handler.send_event(_event())

    with caplog.at_level("INFO", logger="guard_agent"):
        await _flush(handler)
        await _flush(handler)

    assert state.hits == 1
    assert await handler.buffer.get_buffer_size() == 0
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "403" in text
    assert reason in text
    assert "Authentication failed" not in text
    assert _BATCH_MARKER not in text
    assert [stage for stage, _exc in errors] == ["transport_send"]
    refusal = errors[0][1]
    assert isinstance(refusal, PermanentClientError)
    assert refusal.status_code == 403
    assert handler.transport.items_dropped_permanently == 1
    assert handler.transport.circuit_breaker.state == "CLOSED"
    assert handler._running is True


@pytest.mark.asyncio
async def test_403_reason_is_bounded_in_the_log(
    ingest: tuple[Ingest, int],
    agent: tuple[GuardAgentHandler, list[tuple[str, BaseException]]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    state, _port = ingest
    handler, _errors = agent
    state.body = ("x" * 5000).encode()
    await handler.send_event(_event())

    with caplog.at_level("INFO", logger="guard_agent"):
        await _flush(handler)

    assert any(
        "[truncated, 5000 chars total]" in r.getMessage() for r in caplog.records
    )
    assert max(len(r.getMessage()) for r in caplog.records) < 1000


@pytest.mark.asyncio
async def test_429_stays_retryable_and_keeps_the_batch(
    ingest: tuple[Ingest, int],
    agent: tuple[GuardAgentHandler, list[tuple[str, BaseException]]],
) -> None:
    state, _port = ingest
    handler, _errors = agent
    state.status = 429
    state.headers = {"Retry-After": "3"}
    state.body = b'{"detail": "IP burst limit exceeded"}'
    await handler.send_event(_event())

    await _flush(handler)

    assert state.hits == 1
    assert await handler.buffer.get_buffer_size() == 1
    assert handler.transport.items_dropped_permanently == 0


_BAD_SIGNATURE = "Invalid payload signature"


@pytest.mark.asyncio
async def test_401_signature_mismatch_is_dropped_not_resent_and_later_batches_go(
    ingest: tuple[Ingest, int],
    agent: tuple[GuardAgentHandler, list[tuple[str, BaseException]]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    state, _port = ingest
    handler, errors = agent
    state.status = 401
    state.body = json.dumps({"detail": _BAD_SIGNATURE}).encode()
    await handler.send_event(_event())

    with caplog.at_level("INFO", logger="guard_agent"):
        await _flush(handler)
        await _flush(handler)

    assert state.hits == 1
    assert await handler.buffer.get_buffer_size() == 0
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "401" in text
    assert _BAD_SIGNATURE in text
    assert "Authentication failed" not in text
    assert _BATCH_MARKER not in text
    assert [stage for stage, _exc in errors] == ["transport_auth_rejected"]
    assert isinstance(errors[0][1], AuthenticationRejectedError)
    assert errors[0][1].status_code == 401
    assert handler.transport.circuit_breaker.state == "CLOSED"

    state.status = 201
    state.body = b""
    await handler.send_event(_event())
    await _flush(handler)

    assert state.hits == 2
    assert await handler.buffer.get_buffer_size() == 0
    assert handler.events_sent == 1


@pytest.mark.asyncio
async def test_401_is_logged_once_per_window(
    ingest: tuple[Ingest, int],
    agent: tuple[GuardAgentHandler, list[tuple[str, BaseException]]],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, _port = ingest
    handler, errors = agent
    state.status = 401
    state.body = json.dumps({"detail": _BAD_SIGNATURE}).encode()

    with caplog.at_level("INFO", logger="guard_agent"):
        for _ in range(3):
            await handler.send_event(_event())
            await _flush(handler)

    def rejections() -> int:
        return sum("Authentication rejected" in r.getMessage() for r in caplog.records)

    assert state.hits == 3
    assert rejections() == 1
    assert len(errors) == 3

    monkeypatch.setattr(
        "guard_agent._transport_dispatch._AUTH_REJECTION_LOG_WINDOW_SECONDS", 0.0
    )
    await handler.send_event(_event())
    await _flush(handler)

    assert rejections() == 2


@pytest.mark.asyncio
async def test_401_does_not_use_the_403_error_kind(
    ingest: tuple[Ingest, int],
    agent: tuple[GuardAgentHandler, list[tuple[str, BaseException]]],
) -> None:
    state, _port = ingest
    handler, errors = agent
    state.status = 403
    await handler.send_event(_event())
    await _flush(handler)

    assert [stage for stage, _exc in errors] == ["transport_send"]


@pytest.mark.asyncio
async def test_a_401_on_the_rules_fetch_is_not_retried(
    ingest: tuple[Ingest, int],
    agent: tuple[GuardAgentHandler, list[tuple[str, BaseException]]],
) -> None:
    state, _port = ingest
    handler, _errors = agent
    state.status = 401
    state.body = json.dumps({"detail": "Invalid API key"}).encode()
    handler.transport.config.retry_attempts = 2
    handler.transport.config.backoff_factor = 0.01

    assert await handler.transport.fetch_dynamic_rules() is None

    assert state.hits == 1


def _error_texts(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "GET"])
async def test_401_log_names_what_was_refused_and_is_not_repeated_as_unexpected(
    ingest: tuple[Ingest, int],
    agent: tuple[GuardAgentHandler, list[tuple[str, BaseException]]],
    caplog: pytest.LogCaptureFixture,
    method: str,
) -> None:
    state, _port = ingest
    handler, _errors = agent
    state.status = 401
    state.body = json.dumps({"detail": "Invalid API key"}).encode()

    with caplog.at_level("INFO", logger="guard_agent"):
        if method == "POST":
            await handler.send_event(_event())
            await _flush(handler)
        else:
            assert await handler.transport.fetch_dynamic_rules() is None

    refused = "the batch" if method == "POST" else "the rules fetch"
    texts = _error_texts(caplog)
    assert len(texts) == 1
    assert f'Invalid API key"}}; dropping {refused}, later requests' in texts[0]
    assert not any("Unexpected error" in t for t in texts)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "GET"])
async def test_403_log_names_what_was_refused_and_is_not_repeated_as_unexpected(
    ingest: tuple[Ingest, int],
    agent: tuple[GuardAgentHandler, list[tuple[str, BaseException]]],
    caplog: pytest.LogCaptureFixture,
    method: str,
) -> None:
    state, _port = ingest
    handler, _errors = agent
    state.status = 403
    state.body = json.dumps({"detail": _ALLOWLIST}).encode()

    with caplog.at_level("INFO", logger="guard_agent"):
        if method == "POST":
            await handler.send_event(_event())
            await _flush(handler)
        else:
            assert await handler.transport.fetch_dynamic_rules() is None

    refused = "the batch" if method == "POST" else "the rules fetch"
    texts = _error_texts(caplog)
    assert len(texts) == 1
    assert f"refused {refused}: " in texts[0]
    assert not any("Unexpected error" in t for t in texts)
