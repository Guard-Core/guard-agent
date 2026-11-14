"""Pins for LEDGER 6.1038 (agent half) and 6.1078 (agent side).

With encryption on, the status post goes to /api/v1/status/encrypted in the
EncryptedTelemetryRequest shape and decrypts to the AgentStatus dump; every
retry of one batch resends a byte-identical encrypted_payload; a 200 duplicate
answer is accepted once; a 429 with Retry-After resends the identical body
after the wait.
"""

import base64
import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from guard_agent.encryption import EncryptionError
from guard_agent.models import AgentConfig, AgentStatus, SecurityEvent, SecurityMetric
from guard_agent.transport import HTTPTransport
from guard_agent.utils import SerializationError


def _key() -> str:
    return base64.urlsafe_b64encode(b"2" * 32).decode()


def _transport(**kwargs: Any) -> HTTPTransport:
    config = AgentConfig(
        api_key="x-api-key-1",
        endpoint="https://saas.test",
        retry_attempts=3,
        backoff_factor=0.001,
        **kwargs,
    )
    return HTTPTransport(config)


def _response(
    status_code: int,
    body: dict[str, object] | None,
    text: str = "ok",
    headers: dict[str, str] | None = None,
) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.json = MagicMock(return_value=body)
    response.text = text
    response.headers = headers or {}
    response.url = "https://saas.test/captured"
    return response


def _client_with(
    response: MagicMock | httpx.Response,
) -> AsyncMock:
    client = AsyncMock()
    client.post = AsyncMock(return_value=response)
    client.is_closed = False
    return client


def _client_with_side_effects(responses: list[MagicMock]) -> AsyncMock:
    client = AsyncMock()
    client.post = AsyncMock(side_effect=responses)
    client.is_closed = False
    return client


def _event() -> SecurityEvent:
    return SecurityEvent(
        timestamp=datetime.now(timezone.utc),
        event_type="ip_banned",
        ip_address="1.1.1.1",
        action_taken="banned",
        reason="t",
    )


def _metric() -> SecurityMetric:
    return SecurityMetric(
        timestamp=datetime.now(timezone.utc),
        metric_type="request_count",
        value=10.0,
    )


def _status() -> AgentStatus:
    return AgentStatus(
        timestamp=datetime.now(timezone.utc),
        status="healthy",
        uptime=1.5,
        events_sent=2,
        events_failed=1,
        buffer_size=0,
    )


async def _send(transport: HTTPTransport, kind: str) -> bool:
    if kind == "events":
        return await transport.send_events([_event()])
    if kind == "metrics":
        return await transport.send_metrics([_metric()])
    return await transport.send_status(_status())


def _nonce(payload: str) -> bytes:
    combined = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    return combined[:12]


async def test_encrypted_status_goes_to_status_encrypted_and_decrypts() -> None:
    transport = _transport(project_encryption_key=_key())
    transport._client = _client_with(_response(200, {"success": True}))
    status = _status()

    assert await transport.send_status(status) is True

    call = transport._client.post.call_args
    assert call.args[0] == "https://saas.test/api/v1/status/encrypted"
    envelope = json.loads(call.kwargs["content"])
    assert set(envelope) == {
        "encrypted_payload",
        "batch_id",
        "agent_version",
        "guard_version",
        "guard_core_version",
    }
    assert isinstance(envelope["batch_id"], str) and envelope["batch_id"]
    encryptor = transport._encryptor
    assert encryptor is not None
    decrypted = encryptor.decrypt(envelope["encrypted_payload"])
    assert set(decrypted) == set(AgentStatus.model_fields)
    assert AgentStatus.model_validate(decrypted) == status


async def test_plain_status_when_encryption_off_unchanged() -> None:
    transport = _transport()
    transport._client = _client_with(
        _response(200, {"success": True, "message": "recorded"})
    )

    assert await transport.send_status(_status()) is True

    call = transport._client.post.call_args
    assert call.args[0] == "https://saas.test/api/v1/status"
    body = json.loads(call.kwargs["content"])
    assert "encrypted_payload" not in body
    assert body["status"] == "healthy"


async def test_events_and_metrics_still_go_to_events_encrypted() -> None:
    transport = _transport(project_encryption_key=_key())
    transport._client = _client_with(_response(200, {"success": True}))

    assert await transport.send_events([_event()]) is True
    assert await transport.send_metrics([_metric()]) is True

    urls = [c.args[0] for c in transport._client.post.call_args_list]
    assert urls[0] == "https://saas.test/api/v1/events/encrypted"
    assert urls[1] == "https://saas.test/api/v1/events/encrypted"
    first = json.loads(transport._client.post.call_args_list[0].kwargs["content"])
    encryptor = transport._encryptor
    assert encryptor is not None
    assert "events" in encryptor.decrypt(first["encrypted_payload"])


async def test_two_attempts_send_identical_encrypted_payload() -> None:
    for kind in ("events", "metrics", "status"):
        transport = _transport(project_encryption_key=_key())
        client = _client_with_side_effects(
            [_response(500, None, text="boom"), _response(200, {"success": True})]
        )
        transport._client = client
        with patch("guard_agent._transport_send.asyncio.sleep", new_callable=AsyncMock):
            assert await _send(transport, kind) is True

        bodies = [c.kwargs["content"] for c in client.post.call_args_list]
        assert len(bodies) == 2
        envelopes = [json.loads(b) for b in bodies]
        assert "encrypted_payload" in envelopes[0]
        assert envelopes[0]["encrypted_payload"] == envelopes[1]["encrypted_payload"]
        assert envelopes[0]["batch_id"] == envelopes[1]["batch_id"]
        assert bodies[0] == bodies[1]


async def test_different_batches_never_share_a_nonce() -> None:
    transport = _transport(project_encryption_key=_key())
    transport._client = _client_with(_response(200, {"success": True}))

    assert await transport.send_events([_event()]) is True
    assert await transport.send_metrics([_metric()]) is True
    assert await transport.send_status(_status()) is True

    envelopes = [
        json.loads(c.kwargs["content"]) for c in transport._client.post.call_args_list
    ]
    payloads = []
    for envelope in envelopes:
        assert "encrypted_payload" in envelope
        payloads.append(envelope["encrypted_payload"])
    nonces = [_nonce(p) for p in payloads]
    assert len(set(nonces)) == len(nonces)


async def test_confirmed_duplicate_200_is_accepted_and_not_resent() -> None:
    transport = _transport(project_encryption_key=_key())
    client = _client_with(_response(200, {"success": True, "message": "recorded"}))
    transport._client = client

    assert await transport.send_events([_event()]) is True
    assert await transport.send_status(_status()) is True

    assert client.post.call_count == 2


class _SleepLog:
    def __init__(self) -> None:
        self.delays: list[float] = []

    def __call__(self, delay: float) -> None:
        self.delays.append(delay)


async def test_429_resends_identical_encrypted_payload_after_retry_after() -> None:
    for kind in ("events", "metrics", "status"):
        transport = _transport(project_encryption_key=_key())
        client = _client_with_side_effects(
            [
                _response(429, None, text="slow down", headers={"Retry-After": "3"}),
                _response(200, {"success": True}),
            ]
        )
        transport._client = client
        sleeps = _SleepLog()

        with patch("guard_agent._transport_send.asyncio.sleep", side_effect=sleeps):
            assert await _send(transport, kind) is True

        assert sleeps.delays == [3.0]
        bodies = [c.kwargs["content"] for c in client.post.call_args_list]
        assert len(bodies) == 2
        envelopes = [json.loads(b) for b in bodies]
        assert "encrypted_payload" in envelopes[0]
        assert envelopes[0]["encrypted_payload"] == envelopes[1]["encrypted_payload"]
        assert bodies[0] == bodies[1]


async def test_retry_loop_aborts_on_encryption_failure() -> None:
    captured: list[tuple[str, BaseException, dict[str, object]]] = []
    transport = _transport(
        project_encryption_key=_key(),
        on_error=lambda s, e, c: captured.append((s, e, c)),
    )
    client = AsyncMock()
    transport._client = client
    assert transport._encryptor is not None

    with patch.object(
        transport._encryptor, "encrypt", side_effect=EncryptionError("nope")
    ):
        assert await transport.send_events([_event()]) is False

    assert client.post.call_count == 0
    assert captured[0][0] == "encryption"


async def test_retry_loop_aborts_on_preparation_serialization_error() -> None:
    captured: list[tuple[str, BaseException, dict[str, object]]] = []
    transport = _transport(
        project_encryption_key=_key(),
        on_error=lambda s, e, c: captured.append((s, e, c)),
    )
    transport._client = AsyncMock()

    with patch(
        "guard_agent._transport_dispatch.safe_json_serialize",
        side_effect=SerializationError("bad"),
    ):
        assert await transport.send_status(_status()) is False

    assert captured[0][0] == "encryption"


async def test_encryptor_missing_in_retry_loop_aborts() -> None:
    transport = _transport(project_encryption_key=_key())
    transport._encryption_enabled = True
    transport._encryptor = None
    client = AsyncMock()
    client.is_closed = False
    transport._client = client

    assert await transport.send_events([_event()]) is False
    assert transport._client.post.await_count == 0


class _RefusedBatchResponse(httpx.Response):
    """A response with a readable url but no bound request, the shape
    _what_was_refused's RuntimeError fallback exists for."""

    def __init__(self, status_code: int, text: str) -> None:
        super().__init__(status_code, text=text)
        self._captured_url = httpx.URL("https://saas.test/captured")

    @property
    def url(self) -> httpx.URL:
        return self._captured_url

    @property
    def request(self) -> httpx.Request:
        raise RuntimeError("The request instance has not been set on this response.")


async def test_unbound_response_is_classified_as_refused_batch() -> None:
    transport = _transport(project_encryption_key=_key())
    client = _client_with(_RefusedBatchResponse(400, "no"))
    transport._client = client

    assert await transport.send_events([_event()]) is True
    assert client.post.call_count == 1


async def test_direct_encrypted_post_serialization_failure_fires_encryption() -> None:
    captured: list[tuple[str, BaseException, dict[str, object]]] = []
    transport = _transport(
        project_encryption_key=_key(),
        on_error=lambda s, e, c: captured.append((s, e, c)),
    )
    client = _client_with(_response(200, {"success": True}))
    transport._client = client
    data: dict[str, object] = {"batch_id": "direct", "events": [_event()]}

    with patch(
        "guard_agent._transport_dispatch.safe_json_serialize",
        side_effect=SerializationError("bad"),
    ):
        assert await transport._post_encrypted(data, "/api/v1/events") is False

    assert client.post.call_count == 0
    assert captured[0][0] == "encryption"
