"""A batch whose serialized body can never be built must not loop forever.

These tests pin the poison-batch behavior: a serialization poison is dropped
as a permanent rejection (never requeued), a missing encryptor is reported
once per run, any other encryption failure is reported once per window, and
the transient path keeps working.
"""

import base64
import logging
import time
from collections.abc import Generator
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from guard_agent.client import GuardAgentHandler
from guard_agent.encryption import EncryptionError
from guard_agent.models import AgentConfig, SecurityEvent
from guard_agent.transport import HTTPTransport
from guard_agent.utils import SerializationError


@pytest.fixture(autouse=True)
def reset_singleton() -> Generator[None, None, None]:
    """Reset GuardAgentHandler singleton before each test."""
    GuardAgentHandler._instance = None
    yield


def _config(**kwargs: Any) -> AgentConfig:
    return AgentConfig(
        api_key="x-api-key-1",
        endpoint="https://example.com",
        retry_attempts=0,
        **kwargs,
    )


def _event() -> SecurityEvent:
    return SecurityEvent(
        timestamp=datetime.now(timezone.utc),
        event_type="ip_banned",
        ip_address="1.1.1.1",
        action_taken="banned",
        reason="t",
    )


def _client_with_success() -> AsyncMock:
    client = AsyncMock()
    client.is_closed = False
    response = AsyncMock()
    response.status_code = 200
    response.json = MagicMock(return_value={"success": True})
    response.text = "OK"
    response.headers = {}
    client.post = AsyncMock(return_value=response)
    return client


def _error_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.ERROR]


async def test_encrypted_preparation_poison_dropped_as_permanent_rejection() -> None:
    """The envelope cannot be serialized: the whole batch is dropped once."""
    captured: list[tuple[str, BaseException, dict[str, object]]] = []
    valid_key = base64.urlsafe_b64encode(b"a" * 32).decode()
    config = _config(
        project_encryption_key=valid_key,
        on_error=lambda s, e, c: captured.append((s, e, c)),
    )
    transport = HTTPTransport(config)
    transport._client = _client_with_success()

    with patch(
        "guard_agent._transport_dispatch.safe_json_serialize",
        side_effect=SerializationError("bad"),
    ):
        assert await transport.send_events([_event()]) is True

    assert transport.items_dropped_permanently == 1
    assert transport._client.post.await_count == 0
    assert len(captured) == 1
    assert captured[0][0] == "encryption"


async def test_missing_encryptor_logged_once_per_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A no-encryptor flush reports once per run and keeps the batch."""
    captured: list[tuple[str, BaseException, dict[str, object]]] = []
    valid_key = base64.urlsafe_b64encode(b"a" * 32).decode()
    config = _config(
        project_encryption_key=valid_key,
        on_error=lambda s, e, c: captured.append((s, e, c)),
    )
    transport = HTTPTransport(config)
    transport._client = _client_with_success()
    transport._encryption_enabled = True
    transport._encryptor = None

    with caplog.at_level(logging.ERROR):
        for _ in range(5):
            assert await transport.send_events([_event()]) is False

    assert len(_error_records(caplog)) == 1
    assert "configuration error" in caplog.records[0].message
    assert len(captured) == 1
    assert captured[0][0] == "encryption"
    assert transport.requests_failed == 5
    assert transport._client.post.await_count == 0


async def test_payload_encryption_error_logged_once_per_window(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A batch-specific encryption failure reports once per 300s window."""
    captured: list[tuple[str, BaseException, dict[str, object]]] = []
    valid_key = base64.urlsafe_b64encode(b"a" * 32).decode()
    config = _config(
        project_encryption_key=valid_key,
        on_error=lambda s, e, c: captured.append((s, e, c)),
    )
    transport = HTTPTransport(config)
    transport._client = _client_with_success()
    assert transport._encryptor is not None

    with (
        caplog.at_level(logging.ERROR),
        patch.object(
            transport._encryptor, "encrypt", side_effect=EncryptionError("poison")
        ),
    ):
        for _ in range(3):
            assert await transport.send_events([_event()]) is False
        assert len(_error_records(caplog)) == 1
        assert len(captured) == 1
        transport._encryption_error_logged_at["encryption"] = time.monotonic() - 301.0
        assert await transport.send_events([_event()]) is False

    assert len(_error_records(caplog)) == 2
    assert len(captured) == 2
    assert all(stage == "encryption" for stage, _exc, _ctx in captured)
    assert transport.requests_failed == 4
    assert transport._client.post.await_count == 0


async def test_good_batch_after_transient_failure_still_goes_through() -> None:
    captured: list[tuple[str, BaseException, dict[str, object]]] = []
    config = _config(on_error=lambda s, e, c: captured.append((s, e, c)))
    transport = HTTPTransport(config)
    transport._client = _client_with_success()

    with patch.object(transport, "_make_request", side_effect=httpx.HTTPError("down")):
        assert await transport.send_events([_event()]) is False

    assert await transport.send_events([_event()]) is True
    assert transport.requests_sent == 1
    assert transport.requests_failed == 1
