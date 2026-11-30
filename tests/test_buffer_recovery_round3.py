"""Round 3 of restart recovery: sending through a Redis outage, the adoption marker
and what an owner keeps when Redis loses its keys.

Ordering is by events and gates in the stub; the clock the deadline reads is a
list the test moves.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from guard_agent.buffer import EventBuffer
from guard_agent.models import SecurityEvent, SecurityMetric
from tests.test_buffer_recovery_round2 import RenamingRedis
from tests.test_buffer_restart_recovery import (
    FakeRedis,
    _deliver,
    _event,
    _in_a_liveness_task,
    _metric,
    _new,
    _noticed_the_lapse,
    _persisted_worker,
    _reached,
    _stage_a_lapse,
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


async def test_a_lapsed_owner_keeps_what_redis_lost_and_sends_it_once(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = FakeRedis()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    for key in redis.keys_of("agent_events:"):
        redis.store.pop(key)
    noticed = await _noticed_the_lapse(redis)

    release_heartbeat.set()
    assert await _reached(noticed)
    sent: list[str] = []
    await _deliver(owner, sent)

    assert sorted(sent) == ["e0", "e1", "e2"]
    assert len(redis.keys_of(f"agent_events:{owner.instance_id}:")) == 0


async def test_an_outage_that_ends_with_the_keys_gone_keeps_the_held_metrics(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = _fake_clock(monkeypatch)
    redis = DownableRedis()
    owner = await _persisted_worker(redis, buffers, events=0, metrics=2)
    redis.down = True
    now[0] += 25.0
    during = await _take_metrics(owner)
    assert during == [], "the persisted metrics were not held during the outage"
    redis.down = False
    redis.store.clear()

    after = await _take_metrics(owner)

    assert after is not None
    assert sorted(m.value for m in after) == [0.0, 1.0]
    assert await _take_metrics(owner) == []


async def _adopt_while_the_owner_is_parked(
    redis: RenamingRedis,
    adopter: EventBuffer,
    owner: EventBuffer,
    while_paused: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """The adopter starts, writes its marker and lists the owner's keys, then is
    held at its liveness re-read until `while_paused` has run."""
    paused = asyncio.Event()
    resume = asyncio.Event()
    task: list[asyncio.Task[None]] = []
    reads = 0

    async def hold_the_reread(namespace: str, key: str) -> None:
        nonlocal reads
        if (
            namespace == "agent_alive"
            and key == owner.instance_id
            and task
            and asyncio.current_task() is task[0]
        ):
            reads += 1
            if reads == 2:  # the sweep's read came first, this one follows the listing
                paused.set()
                await resume.wait()

    redis.before["get_key"] = hold_the_reread
    task.append(asyncio.create_task(adopter.initialize_redis(redis)))
    assert await _reached(paused), "the adopter never reached its liveness re-read"
    if while_paused is not None:
        await while_paused()
    resume.set()
    await task[0]


async def test_a_lapse_re_claim_drops_exactly_the_adopted_items_and_clears_the_marker(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = RenamingRedis()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    adopter = _new(buffers)

    async def owner_buffers_one_more() -> None:
        await owner.add_event(_event("x"))

    await _adopt_while_the_owner_is_parked(
        redis, adopter, owner, owner_buffers_one_more
    )
    assert len(adopter.event_buffer) == 3
    assert redis.keys_of("agent_adopted:") == [f"agent_adopted:{owner.instance_id}"]
    redis.before.pop("get_key")
    noticed = await _noticed_the_lapse(redis)

    release_heartbeat.set()
    assert await _reached(noticed)
    mine: list[str] = []
    theirs: list[str] = []
    await _deliver(owner, mine)
    await _deliver(adopter, theirs)

    assert mine == ["x"]
    assert sorted(theirs) == ["e0", "e1", "e2"]
    assert redis.keys_of("agent_adopted:") == []


class RefusesTheMarker(RenamingRedis):
    async def set_key(
        self, namespace: str, key: str, value: str, ttl: int | None = None
    ) -> bool | None:
        if namespace == "agent_adopted":
            return False
        return await super().set_key(namespace, key, value, ttl)


async def test_an_adopter_that_cannot_write_its_marker_moves_nothing(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = RefusesTheMarker()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    adopter = _new(buffers)
    await adopter.initialize_redis(redis)
    noticed = await _noticed_the_lapse(redis)

    assert redis.renames() == []
    assert len(adopter.event_buffer) == 0
    release_heartbeat.set()
    assert await _reached(noticed)
    sent: list[str] = []
    await _deliver(owner, sent)

    assert sorted(sent) == ["e0", "e1", "e2"]


async def test_a_stale_marker_never_drops_what_redis_loses_later(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = RenamingRedis()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    adopter = _new(buffers)
    await adopter.initialize_redis(redis)
    assert len(adopter.event_buffer) == 3
    redis.before.pop("get_key")
    noticed = await _noticed_the_lapse(redis)
    release_heartbeat.set()
    assert await _reached(noticed)
    first: list[str] = []
    await _deliver(owner, first)
    assert first == []

    await owner.add_event(_event("y"))
    rewritten = asyncio.Event()

    async def note_a_rewrite_of_a_missing_key(namespace: str, key: str) -> None:
        if (
            namespace == "agent_alive"
            and _in_a_liveness_task()
            and f"agent_alive:{key}" not in redis.store
        ):
            rewritten.set()

    redis.before["set_key"] = note_a_rewrite_of_a_missing_key
    for key in redis.keys_of(f"agent_events:{owner.instance_id}:"):
        redis.store.pop(key)
    await redis.delete("agent_alive", owner.instance_id)
    assert await _reached(rewritten)
    second: list[str] = []
    await _deliver(owner, second)

    assert second == ["y"]


async def test_an_owner_that_revives_before_the_renames_keeps_every_item(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = RenamingRedis()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    adopter = _new(buffers)
    noticed = await _noticed_the_lapse(redis)
    sent: list[str] = []

    async def owner_revives() -> None:
        release_heartbeat.set()
        assert await _reached(noticed)
        await _deliver(owner, sent)

    await _adopt_while_the_owner_is_parked(redis, adopter, owner, owner_revives)

    assert sorted(sent) == ["e0", "e1", "e2"]
    assert redis.renames() == []
    assert len(adopter.event_buffer) == 0
    assert redis.keys_of("agent_adopted:") == []


async def test_the_marker_is_read_after_the_claims(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = _fake_clock(monkeypatch)
    redis = RenamingRedis()
    owner = await _persisted_worker(redis, buffers, events=3)
    adopter = _new(buffers)
    await adopter.initialize_redis(redis)
    paused = asyncio.Event()
    resume = asyncio.Event()
    flush: list[asyncio.Task[Any]] = []

    async def hold_the_first_claim(namespace: str, key: str) -> None:
        if (
            namespace == f"agent_events:{owner.instance_id}"
            and flush
            and asyncio.current_task() is flush[0]
            and not paused.is_set()
        ):
            paused.set()
            await resume.wait()

    redis.before["delete"] = hold_the_first_claim
    now[0] += 25.0
    flush.append(asyncio.create_task(owner.flush_events_with_keys()))
    assert await _reached(paused), "the owner never started its re-claim"

    assert await adopter.recover_orphaned_instance(owner.instance_id) == (3, 0)
    resume.set()
    events, _keys = await flush[0]

    assert events == []
    taken: list[str] = []
    await _deliver(adopter, taken)
    assert sorted(taken) == ["e0", "e1", "e2"]
