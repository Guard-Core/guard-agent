"""One event that can never be serialized must not hold its batch.

The flush sends the whole buffer as one batch, so a single poison event used
to keep every event in it, and every event queued behind it, undelivered at
each flush. These pins run the real buffer, flush mixin and transport on both
send paths (encrypted and plain).
"""

import base64
import logging
from datetime import datetime, timezone
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from guard_agent._client_flush import FlushMixin
from guard_agent.buffer import EventBuffer
from guard_agent.models import AgentConfig, SecurityEvent
from guard_agent.transport import HTTPTransport


class _Host(FlushMixin):
    transport: HTTPTransport

    def __init__(self, config: AgentConfig, transport: HTTPTransport) -> None:
        self.config = config
        self.logger = logging.getLogger("wp821-host")
        self.buffer = EventBuffer(config)
        self.transport = transport
        self._quota_refusal_streaks = {"events": 0, "metrics": 0}
        self.events_sent = 0
        self.metrics_sent = 0
        self.events_failed = 0
        self.metrics_failed = 0
        self._events_failure_streak = 0
        self._metrics_failure_streak = 0
        self._events_retry_after = 0.0
        self._metrics_retry_after = 0.0


def _event(reason: str, **extra: Any) -> SecurityEvent:
    return SecurityEvent(
        timestamp=datetime.now(timezone.utc),
        event_type="ip_banned",
        ip_address="1.1.1.1",
        action_taken="banned",
        reason=reason,
        **extra,
    )


def _circular() -> dict[str, object]:
    loop: dict[str, object] = {}
    loop["self"] = loop
    return loop


class _Unserializable:
    pass


def _poison(encrypted: bool) -> SecurityEvent:
    # The plain path stringifies unknown objects, so only a cycle poisons it.
    return _event("poison", extra=_circular() if not encrypted else _Unserializable())


def _setup(
    encrypted: bool,
) -> tuple[_Host, AsyncMock, list[tuple[str, BaseException, dict[str, object]]]]:
    captured: list[tuple[str, BaseException, dict[str, object]]] = []
    kwargs: dict[str, Any] = {}
    if encrypted:
        kwargs["project_encryption_key"] = base64.urlsafe_b64encode(b"a" * 32).decode()
    config = AgentConfig(
        api_key="x-api-key-1",
        endpoint="https://example.com",
        retry_attempts=0,
        on_error=lambda s, e, c: captured.append((s, e, c)),
        **kwargs,
    )
    transport = HTTPTransport(config)
    client = AsyncMock()
    client.is_closed = False
    response = AsyncMock()
    response.status_code = 200
    response.json = MagicMock(return_value={"success": True})
    response.text = "OK"
    response.headers = {}
    client.post = AsyncMock(return_value=response)
    transport._client = client
    return _Host(config, transport), client, captured


@pytest.mark.parametrize("encrypted", [True, False])
async def test_one_poison_event_among_good_ones_delivers_the_good_ones(
    encrypted: bool,
) -> None:
    host, client, captured = _setup(encrypted)
    for item in (_event("a"), _poison(encrypted), _event("b")):
        await host.buffer.add_event(item)

    await host._flush_events()

    assert client.post.await_count == 1
    assert host.events_sent == 2
    assert host.transport.items_dropped_permanently == 1
    assert host.events_failed == 1
    assert len(host.buffer.event_buffer) == 0
    assert [stage for stage, _exc, _ctx in captured] == [
        "encryption" if encrypted else "transport_send"
    ]
    assert captured[0][2]["item_count"] == 1


@pytest.mark.parametrize("encrypted", [True, False])
async def test_the_next_flush_is_clean_and_a_later_event_is_delivered(
    encrypted: bool,
) -> None:
    host, client, captured = _setup(encrypted)
    await host.buffer.add_event(_poison(encrypted))
    await host.buffer.add_event(_event("a"))
    await host._flush_events()
    assert host.transport.items_dropped_permanently == 1

    await host.buffer.add_event(_event("behind"))
    host._events_retry_after = 0.0
    await host._flush_events()

    assert client.post.await_count == 2
    assert host.events_sent == 2
    assert host.transport.items_dropped_permanently == 1
    assert len(captured) == 1
    assert len(host.buffer.event_buffer) == 0


@pytest.mark.parametrize("encrypted", [True, False])
async def test_a_batch_of_only_poison_is_dropped_and_counted_once(
    encrypted: bool,
) -> None:
    host, client, captured = _setup(encrypted)
    await host.buffer.add_event(_poison(encrypted))

    await host._flush_events()
    host._events_retry_after = 0.0
    await host._flush_events()

    assert client.post.await_count == 0
    assert host.transport.items_dropped_permanently == 1
    assert len(captured) == 1
    assert len(host.buffer.event_buffer) == 0


async def test_a_poison_dict_event_is_isolated_like_a_model() -> None:
    host, client, captured = _setup(True)
    plain = {
        "timestamp": datetime.now(timezone.utc),
        "event_type": "ip_banned",
        "extra": _Unserializable(),
    }
    sent = await host.transport.send_events(
        cast(list[SecurityEvent], [plain, _event("a")])
    )
    assert sent is True
    assert client.post.await_count == 1
    assert host.transport.items_dropped_permanently == 1
    assert len(captured) == 1


async def test_encrypt_raises_serialization_error_for_a_poison_payload() -> None:
    from guard_agent.encryption import PayloadEncryptor
    from guard_agent.utils import SerializationError

    encryptor = PayloadEncryptor(base64.urlsafe_b64encode(b"a" * 32).decode())
    with pytest.raises(SerializationError):
        encryptor.encrypt({"x": _Unserializable()})
    assert isinstance(encryptor.encrypt({"x": 1}), str)


@pytest.mark.parametrize("encrypted", [True, False])
async def test_a_clean_flush_never_runs_the_isolation(encrypted: bool) -> None:
    host, client, captured = _setup(encrypted)
    await host.buffer.add_event(_event("a"))
    await host.buffer.add_event(_event("b"))

    with patch.object(
        host.transport,
        "_without_unserializable_items",
        wraps=host.transport._without_unserializable_items,
    ) as spy:
        await host._flush_events()

    assert client.post.await_count == 1
    assert host.events_sent == 2
    assert spy.call_count == 0
    assert captured == []


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
async def test_a_non_finite_metric_value_serializes_on_both_paths(
    value: float,
) -> None:
    # send_metrics has no per-item isolation: a metric is safe only while both
    # serializers accept every float; allow_nan=False would make NaN a poison.
    from guard_agent.encryption import dump_encrypted_json
    from guard_agent.models import SecurityMetric
    from guard_agent.utils import safe_json_serialize

    metric = SecurityMetric(
        timestamp=datetime.now(timezone.utc), metric_type="response_time", value=value
    ).model_dump()

    assert "value" in dump_encrypted_json(metric)
    assert "value" in await safe_json_serialize(metric)
