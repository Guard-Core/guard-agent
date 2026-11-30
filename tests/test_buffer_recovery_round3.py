"""Round 3 of restart recovery: sending through a Redis outage, the adoption marker
and what an owner keeps when Redis loses its keys.

Ordering is by events and gates in the stub; the clock the deadline reads is a
list the test moves.
"""

from collections.abc import AsyncIterator

import pytest

from guard_agent.buffer import EventBuffer
from guard_agent.models import SecurityEvent, SecurityMetric
from tests.test_buffer_restart_recovery import (
    FakeRedis,
    _event,
    _metric,
    _persisted_worker,
)


@pytest.fixture
async def buffers() -> AsyncIterator[list[EventBuffer]]:
    made: list[EventBuffer] = []
    yield made
    for buffer in made:
        await buffer.stop_liveness()


class DownableRedis(FakeRedis):
    """A FakeRedis that raises on every operation while `down`."""

    down = False

    async def _hook(self, op: str, namespace: str, key: str) -> None:
        if self.down:
            raise ConnectionError("redis is down")
        await super()._hook(op, namespace, key)


def _fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(
        EventBuffer, "_clock", staticmethod(lambda: now[0]), raising=False
    )
    return now


async def _take_events(buffer: EventBuffer) -> list[SecurityEvent] | None:
    """The events a flush takes, None when the flush raised."""
    try:
        events, keys = await buffer.flush_events_with_keys()
    except Exception:
        return None
    await buffer.confirm_event_redis_keys(keys)
    return events


async def _take_metrics(buffer: EventBuffer) -> list[SecurityMetric] | None:
    try:
        metrics, keys = await buffer.flush_metrics_with_keys()
    except Exception:
        return None
    await buffer.confirm_metric_redis_keys(keys)
    return metrics


async def test_an_owner_cut_off_from_redis_sends_through_the_outage(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = _fake_clock(monkeypatch)
    redis = DownableRedis()
    owner = await _persisted_worker(redis, buffers, events=1, metrics=1, tag="p")
    redis.down = True
    now[0] += 25.0
    await owner.add_event(_event("k0"))
    await owner.add_metric(_metric(7.0))

    events = await _take_events(owner)
    metrics = await _take_metrics(owner)

    assert events is not None, "the flush raised while Redis was down"
    assert sorted(e.reason or "" for e in events) == ["k0", "p0"]
    assert metrics is not None
    assert [m.value for m in metrics] == [7.0]
    assert len(owner.metric_buffer) == 1

    redis.down = False
    after = await _take_metrics(owner)
    assert after is not None
    assert [m.value for m in after] == [0.0]
    assert redis.keys_of("agent_events:") == []
    assert await _take_events(owner) == []
