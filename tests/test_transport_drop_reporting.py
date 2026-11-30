"""A dropped poison is counted once, across a cancellation, a restart or a 413 split.

The flush owns an out-list the transport fills at the moment of each drop, so
nothing that raises after a drop can bring the poison back into the requeue.
These pins run the real buffer, flush mixin and transport on both send paths.
"""

import asyncio
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from guard_agent.buffer import EventBuffer
from guard_agent.models import SecurityEvent
from tests.test_buffer import FakeRedisHandler
from tests.test_transport_poison_event import _event, _Host, _poison, _setup
from tests.test_transport_poison_kinds import _metric


class _GoesBad:
    """Serializes while the event is buffered, then never again."""

    def __init__(self, good_calls: int) -> None:
        self.good_calls = good_calls

    def __str__(self) -> str:
        if self.good_calls <= 0:
            raise ValueError("serializer broke")
        self.good_calls -= 1
        return "ok"


def _answer(code: int) -> AsyncMock:
    response = AsyncMock()
    response.status_code = code
    response.json = MagicMock(return_value={"success": True})
    response.text = "x"
    response.headers = {}
    response.url = "u"
    return response


async def _fill(host: _Host, events: list[SecurityEvent]) -> None:
    for item in events:
        await host.buffer.add_event(item)


@pytest.mark.parametrize("encrypted", [True, False])
async def test_a_cancellation_after_a_drop_does_not_requeue_or_recount_the_poison(
    encrypted: bool,
) -> None:
    host, client, captured = _setup(encrypted)
    await _fill(host, [_event("a"), _poison(encrypted), _event("b")])
    client.post = AsyncMock(side_effect=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await host._flush_events()

    assert len(host.buffer.event_buffer) == 2
    assert host.events_failed == 1
    client.post = AsyncMock(return_value=_answer(200))
    host._events_retry_after = 0.0
    await host._flush_events()

    assert host.events_sent == 2
    assert host.events_failed == 1
    assert host.transport.items_dropped_permanently == 1
    assert len([c for c in captured if c[0] != "flush_events"]) == 1
    assert len(host.buffer.event_buffer) == 0


@pytest.mark.parametrize("encrypted", [True, False])
async def test_a_poison_is_gone_from_redis_when_a_restart_follows_a_cancellation(
    encrypted: bool,
) -> None:
    host, client, _captured = _setup(encrypted)
    redis = FakeRedisHandler()
    await host.buffer.initialize_redis(redis)
    await _fill(host, [_event("a"), _event("b")])
    await host.buffer.add_event(_event("c", extra={"k": _GoesBad(1)}))
    assert len(redis.persisted) == 3
    client.post = AsyncMock(side_effect=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await host._flush_events()

    assert len(redis.persisted) == 2
    restarted = EventBuffer(host.config)
    await restarted.initialize_redis(redis)
    adopted = await restarted.recover_orphaned_instance(host.buffer.instance_id)
    assert adopted == (2, 0)
    assert len(redis.persisted) == 2


async def test_an_encrypted_poison_key_is_gone_before_the_post_starts() -> None:
    host, client, _captured = _setup(True)
    redis = FakeRedisHandler()
    await host.buffer.initialize_redis(redis)
    await host.buffer.add_event(_event("a"))
    await host.buffer.add_event(_event("c", extra={"k": _GoesBad(1)}))
    seen: list[int] = []

    async def post_then_die(*_args: Any, **_kwargs: Any) -> None:
        seen.append(len(redis.persisted))
        raise asyncio.CancelledError()

    client.post = post_then_die

    with pytest.raises(asyncio.CancelledError):
        await host._flush_events()

    assert seen == [1]


class _CancelsTheFlushOnDelete(FakeRedisHandler):
    """Cancels the running flush the moment a key delete starts."""

    flush: "asyncio.Future[None] | None" = None

    async def delete(self, namespace: str, key: str) -> int:
        if self.flush is not None:
            self.flush.cancel()
        await asyncio.sleep(0)
        return await super().delete(namespace, key)


async def test_a_second_cancellation_while_deleting_a_poison_key_still_deletes_it() -> (
    None
):
    host, client, _captured = _setup(False)
    redis = _CancelsTheFlushOnDelete()
    await host.buffer.initialize_redis(redis)
    await host.buffer.add_event(_event("a"))
    await host.buffer.add_event(_event("c", extra={"k": _GoesBad(1)}))
    client.post = AsyncMock(side_effect=asyncio.CancelledError())
    redis.flush = asyncio.ensure_future(host._flush_events())

    with pytest.raises(asyncio.CancelledError):
        await redis.flush
    await asyncio.sleep(0.05)

    assert len(redis.persisted) == 1


async def test_a_poison_in_one_413_half_is_counted_once_when_the_other_half_fails() -> (
    None
):
    # Plain path only: the sealed path rejects any non-JSON value at its first
    # preparation, so it never finds a poison inside a half.
    host, client, _captured = _setup(False)
    items = [_event("0", extra={"k": _GoesBad(1)})] + [
        _event(str(i)) for i in (1, 2, 3)
    ]
    await _fill(host, items)
    codes = iter([413, 200, 503, 200, 200, 200])

    async def post(*_args: Any, **_kwargs: Any) -> AsyncMock:
        return _answer(next(codes))

    client.post = post

    await host._flush_events()
    assert host.events_failed == 1
    host._events_retry_after = 0.0
    await host._flush_events()

    assert host.events_sent == 3
    assert host.events_failed == 1
    assert host.transport.items_dropped_permanently == 1
    assert len(host.buffer.event_buffer) == 0


@pytest.mark.parametrize("encrypted", [True, False])
async def test_a_413_singleton_drop_is_counted_once_when_the_other_half_fails(
    encrypted: bool,
) -> None:
    host, client, _captured = _setup(encrypted)
    await _fill(host, [_event("a"), _event("b")])
    codes = iter([413, 413, 503, 200])

    async def post(*_args: Any, **_kwargs: Any) -> AsyncMock:
        return _answer(next(codes))

    client.post = post

    await host._flush_events()
    assert host.events_failed == 1
    assert len(host.buffer.event_buffer) == 1
    host._events_retry_after = 0.0
    await host._flush_events()

    assert host.events_sent == 1
    assert host.events_failed == 1
    assert host.transport.items_dropped_permanently == 1


@pytest.mark.parametrize("encrypted", [True, False])
async def test_a_cancellation_after_a_dropped_metric_does_not_recount_it(
    encrypted: bool,
) -> None:
    host, client, _captured = _setup(encrypted)
    poison = _metric(x=_GoesBad(0))
    for item in (_metric(a="1"), poison, _metric(b="2")):
        await host.buffer.add_metric(item)
    client.post = AsyncMock(side_effect=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await host._flush_metrics()

    assert len(host.buffer.metric_buffer) == 2
    assert host.metrics_failed == 1
    client.post = AsyncMock(return_value=_answer(200))
    host._metrics_retry_after = 0.0
    await host._flush_metrics()

    assert host.metrics_sent == 2
    assert host.metrics_failed == 1
    assert host.transport.items_dropped_permanently == 1


async def test_a_lone_poison_metric_is_dropped_and_counted_once() -> None:
    host, client, _captured = _setup(False)
    await host.buffer.add_metric(_metric(x=_GoesBad(0)))

    await host._flush_metrics()

    assert client.post.await_count == 0
    assert host.metrics_failed == 1
    assert host.metrics_sent == 0
    assert host.transport.items_dropped_permanently == 1


async def test_a_direct_send_drops_its_poison_without_a_settle_hook() -> None:
    host, client, _captured = _setup(True)
    data: dict[str, object] = {
        "events": [{"x": object()}, {"a": 1}],
        "metrics": [],
    }

    sent = await host.transport._send_with_retry("/api/v1/events", data, "events")

    assert sent is True
    assert data["events"] == [{"a": 1}]
    assert host.transport.items_dropped_permanently == 1


async def test_a_batch_held_in_a_read_only_mapping_is_dropped_whole() -> None:
    host, client, _captured = _setup(True)
    data = MappingProxyType({"events": [{"x": object()}], "metrics": []})

    sent = await host.transport._send_with_retry("/api/v1/events", data, "events")

    assert sent is True
    assert client.post.await_count == 0
    assert host.transport.items_dropped_permanently == 1
