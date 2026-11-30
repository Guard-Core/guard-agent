"""Each flush counts its own drops, and a delivered batch before a cancel.

These pins run the real buffer, flush mixin and transport on the plain path.
"""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.test_buffer import FakeRedisHandler
from tests.test_transport_drop_reporting import (
    _answer,
    _CancelsTheFlushOnDelete,
    _fill,
    _GoesBad,
)
from tests.test_transport_poison_event import _event, _setup
from tests.test_transport_poison_kinds import _metric


def _answer_with(body: dict[str, Any]) -> AsyncMock:
    response = _answer(200)
    response.json = MagicMock(return_value=body)
    return response


async def test_events_poison_is_not_counted_by_a_stalled_metrics_flush() -> None:
    host, client, _captured = _setup(False)
    await _fill(host, [_event("a"), _event("c", extra={"k": _GoesBad(0)}), _event("b")])
    await host.buffer.add_metric(_metric(a="1"))
    await host.buffer.add_metric(_metric(b="2"))
    metrics_posting = asyncio.Event()
    release_metrics = asyncio.Event()

    async def post(url: str, *_args: Any, **_kwargs: Any) -> AsyncMock:
        if "metrics" in url:
            metrics_posting.set()
            await release_metrics.wait()
        return _answer(200)

    client.post = post
    stalled = asyncio.ensure_future(host._flush_metrics())
    await metrics_posting.wait()
    await host._flush_events()
    release_metrics.set()
    await stalled

    assert (host.events_sent, host.events_failed) == (2, 1)
    assert (host.metrics_sent, host.metrics_failed) == (2, 0)


async def test_a_second_events_flush_poison_is_not_counted_by_the_first() -> None:
    host, client, _captured = _setup(False)
    await _fill(host, [_event("a1"), _event("a2")])
    first_posting = asyncio.Event()
    release_first = asyncio.Event()
    posts = 0

    async def post(*_args: Any, **_kwargs: Any) -> AsyncMock:
        nonlocal posts
        posts += 1
        if posts == 1:
            first_posting.set()
            await release_first.wait()
        return _answer(200)

    client.post = post
    stalled = asyncio.ensure_future(host._flush_events())
    await first_posting.wait()
    await _fill(host, [_event("b"), _event("c", extra={"k": _GoesBad(0)})])
    await host._flush_events()
    release_first.set()
    await stalled

    assert (host.events_sent, host.events_failed) == (3, 1)


class _CancelsOnTheLastKey(_CancelsTheFlushOnDelete):
    """Cancels the running flush only when the last stored key is deleted."""

    last: str = ""

    async def delete(self, namespace: str, key: str) -> int:
        if f"{namespace}:{key}" != self.last:
            return await FakeRedisHandler.delete(self, namespace, key)
        return await super().delete(namespace, key)


async def test_a_cancel_in_settle_after_an_accepted_post_still_counts() -> None:
    host, client, _captured = _setup(False)
    redis = _CancelsOnTheLastKey()
    await host.buffer.initialize_redis(redis)
    await _fill(host, [_event("a"), _event("b")])
    assert len(redis.persisted) == 2
    redis.last = list(redis.persisted)[-1]
    # The whole batch is too large, so it splits; "a" is accepted and "b" is too
    # large alone, so it is dropped after the last POST.
    codes = iter([413, 200, 413])

    async def post(*_args: Any, **_kwargs: Any) -> AsyncMock:
        return _answer(next(codes))

    client.post = post
    redis.flush = asyncio.ensure_future(host._flush_events())
    try:
        await redis.flush
    except asyncio.CancelledError:
        pass
    await host.buffer.stop_liveness()
    await asyncio.gather(
        *(t for t in asyncio.all_tasks() if t is not asyncio.current_task())
    )

    assert (host.events_sent, host.events_failed) == (1, 1)
    assert len(redis.persisted) == 0


async def test_server_drops_above_the_sent_never_make_sent_negative() -> None:
    host, client, _captured = _setup(False)
    await _fill(host, [_event("a"), _event("b")])
    client.post = AsyncMock(
        return_value=_answer_with(
            {"success": True, "events_dropped_invalid_timestamp": 5}
        )
    )

    await host._flush_events()

    assert (host.events_sent, host.events_failed) == (0, 2)


async def test_a_server_events_drop_is_not_counted_against_a_metrics_flush() -> None:
    host, client, _captured = _setup(False)
    await host.buffer.add_metric(_metric(a="1"))
    await host.buffer.add_metric(_metric(b="2"))
    client.post = AsyncMock(
        return_value=_answer_with(
            {"success": True, "events_dropped_invalid_timestamp": 1}
        )
    )

    await host._flush_metrics()

    assert (host.metrics_sent, host.metrics_failed) == (2, 0)


@pytest.mark.parametrize("encrypted", [True, False])
async def test_an_accepted_413_half_is_counted_and_confirmed_before_the_next_post(
    encrypted: bool,
) -> None:
    host, client, _captured = _setup(encrypted)
    redis = FakeRedisHandler()
    await host.buffer.initialize_redis(redis)
    await _fill(host, [_event("a"), _event("b")])
    posts = 0

    async def post(*_args: Any, **_kwargs: Any) -> AsyncMock:
        nonlocal posts
        posts += 1
        if posts == 3:
            raise asyncio.CancelledError()
        return _answer(413 if posts == 1 else 200)

    client.post = post

    with pytest.raises(asyncio.CancelledError):
        await host._flush_events()

    assert (host.events_sent, host.events_failed) == (1, 0)
    assert len(redis.persisted) == 1
    assert len(host.buffer.event_buffer) == 1


async def test_a_cancel_in_the_last_confirm_leaves_the_failure_state_reset() -> None:
    host, client, _captured = _setup(False)
    redis = _CancelsTheFlushOnDelete()
    await host.buffer.initialize_redis(redis)
    await _fill(host, [_event("a")])
    host._events_failure_streak = 2
    host._events_retry_after = 1.0
    client.post = AsyncMock(return_value=_answer(200))
    redis.flush = asyncio.ensure_future(host._flush_events())

    with pytest.raises(asyncio.CancelledError):
        await redis.flush
    await host.buffer.stop_liveness()
    await asyncio.gather(
        *(t for t in asyncio.all_tasks() if t is not asyncio.current_task())
    )

    assert host.events_sent == 1
    assert (host._events_failure_streak, host._events_retry_after) == (0, 0.0)
    assert len(redis.persisted) == 0


async def test_a_send_spawned_during_a_flush_is_not_counted_as_the_flushs() -> None:
    host, client, _captured = _setup(False)
    await _fill(host, [_event("a")])
    posts = 0

    async def post(*_args: Any, **_kwargs: Any) -> AsyncMock:
        nonlocal posts
        posts += 1
        if posts == 1:
            other = [_event("x"), _event("y"), _event("z")]
            await asyncio.ensure_future(host.transport.send_events(other))
        return _answer(200)

    client.post = post

    await host._flush_events()

    assert (host.events_sent, host.events_failed) == (1, 0)


def _spawning_post(spawned: Any) -> Any:
    posts = 0

    async def post(*_args: Any, **_kwargs: Any) -> AsyncMock:
        nonlocal posts
        posts += 1
        if posts == 1:
            await asyncio.ensure_future(spawned())
        return _answer(200)

    return post


async def test_a_spawned_events_poison_is_not_charged_to_the_flush() -> None:
    host, client, _captured = _setup(False)
    await _fill(host, [_event("a")])
    other = [_event("x"), _event("p", extra={"k": _GoesBad(0)})]
    client.post = _spawning_post(lambda: host.transport.send_events(other))

    await host._flush_events()

    assert (host.events_sent, host.events_failed) == (1, 0)


async def test_a_spawned_events_server_drop_is_not_charged_to_the_flush() -> None:
    host, client, _captured = _setup(False)
    await _fill(host, [_event("a")])
    other = [_event("x"), _event("y")]
    body = {"success": True, "events_dropped_invalid_timestamp": 1}
    posts = 0

    async def post(*_args: Any, **_kwargs: Any) -> AsyncMock:
        nonlocal posts
        posts += 1
        if posts == 1:
            await asyncio.ensure_future(host.transport.send_events(other))
            return _answer(200)
        return _answer_with(body)

    client.post = post

    await host._flush_events()

    assert (host.events_sent, host.events_failed) == (1, 0)


async def test_a_spawned_metrics_poison_is_not_charged_to_the_flush() -> None:
    host, client, _captured = _setup(False)
    await host.buffer.add_metric(_metric(a="1"))
    other = [_metric(x="1"), _metric(p=_GoesBad(0))]
    client.post = _spawning_post(lambda: host.transport.send_metrics(other))

    await host._flush_metrics()

    assert (host.metrics_sent, host.metrics_failed) == (1, 0)


async def test_a_spawned_metrics_rejection_is_not_charged_to_the_flush() -> None:
    # The server reports a metrics drop as a rejection (a 413 on one item), not
    # as an events_dropped answer, which is always counted as an event.
    host, client, _captured = _setup(False)
    await host.buffer.add_metric(_metric(a="1"))
    other = [_metric(x="1")]
    posts = 0

    async def post(*_args: Any, **_kwargs: Any) -> AsyncMock:
        nonlocal posts
        posts += 1
        if posts == 1:
            await asyncio.ensure_future(host.transport.send_metrics(other))
            return _answer(200)
        return _answer(413)

    client.post = post

    await host._flush_metrics()

    assert (host.metrics_sent, host.metrics_failed) == (1, 0)
