"""Fixes after the round 3 review: whose marker an abort may delete, a marker
write that answers None, outage flags set at the first failure, and a failing
to-confirm delete."""

import asyncio
import logging
from collections.abc import AsyncIterator

import pytest

from guard_agent.buffer import EventBuffer
from tests.test_buffer_recovery_round2 import RenamingRedis
from tests.test_buffer_recovery_round3 import (
    DownableRedis,
    _fake_clock,
    _take_events,
    _take_metrics,
)
from tests.test_buffer_restart_recovery import (
    _deliver,
    _event,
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


async def _owner_revives_and_everyone_sends(
    redis: RenamingRedis,
    owner: EventBuffer,
    release_heartbeat: asyncio.Event,
    holder: EventBuffer,
    other: EventBuffer,
) -> None:
    noticed = await _noticed_the_lapse(redis)
    release_heartbeat.set()
    assert await _reached(noticed)
    from_owner: list[str] = []
    from_holder: list[str] = []
    from_other: list[str] = []
    await _deliver(owner, from_owner)
    await _deliver(holder, from_holder)
    await _deliver(other, from_other)
    assert from_owner == []
    assert sorted(from_holder) == ["e0", "e1", "e2"]
    assert from_other == []


async def test_an_adopter_that_finds_the_keys_taken_leaves_the_other_adopters_marker(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = RenamingRedis()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    first, second = _new(buffers), _new(buffers)
    wrote = asyncio.Event()
    resume = asyncio.Event()
    task: list[asyncio.Task[None]] = []

    async def hold_the_first_listing(pattern: str, _key: str) -> None:
        if (
            pattern == f"agent_events:{owner.instance_id}:*"
            and task
            and asyncio.current_task() is task[0]
        ):
            wrote.set()
            await resume.wait()

    redis.before["keys"] = hold_the_first_listing
    task.append(asyncio.create_task(first.initialize_redis(redis)))
    assert await _reached(wrote), "the first adopter never wrote its marker"
    await second.initialize_redis(redis)
    assert len(second.event_buffer) == 3
    resume.set()
    await task[0]

    marker = f"agent_adopted:{owner.instance_id}"
    assert redis.store.get(marker) == second.instance_id
    await _owner_revives_and_everyone_sends(
        redis, owner, release_heartbeat, second, first
    )


async def test_a_late_sweep_after_another_adopter_took_everything_restores_the_marker(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = RenamingRedis()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    first, second = _new(buffers), _new(buffers)
    listed = asyncio.Event()
    resume = asyncio.Event()
    task: list[asyncio.Task[None]] = []
    reads = 0

    async def hold_before_the_move(namespace: str, key: str) -> None:
        nonlocal reads
        if (
            namespace == "agent_alive"
            and key == owner.instance_id
            and task
            and asyncio.current_task() is task[0]
        ):
            reads += 1
            if reads == 1:
                listed.set()
                await resume.wait()

    redis.before["get_key"] = hold_before_the_move
    task.append(asyncio.create_task(first.initialize_redis(redis)))
    assert await _reached(listed), "the first adopter never listed the instance"
    await second.initialize_redis(redis)
    assert len(second.event_buffer) == 3
    resume.set()
    await task[0]

    assert redis.store.get(f"agent_adopted:{owner.instance_id}") == second.instance_id
    redis.before.pop("get_key")
    await _owner_revives_and_everyone_sends(
        redis, owner, release_heartbeat, second, first
    )


class SilentMarker(RenamingRedis):
    """A backend whose set_key answers None, which the protocol allows."""

    writes_the_marker = True

    async def set_key(
        self, namespace: str, key: str, value: str, ttl: int | None = None
    ) -> bool | None:
        if namespace != "agent_adopted":
            return await super().set_key(namespace, key, value, ttl)
        if self.writes_the_marker:
            await super().set_key(namespace, key, value, ttl)
        return None


async def test_a_marker_write_that_answers_none_but_wrote_adopts(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = SilentMarker()
    owner, _release = await _stage_a_lapse(redis, buffers, monkeypatch)
    adopter = _new(buffers)

    await adopter.initialize_redis(redis)

    assert len(adopter.event_buffer) == 3
    assert redis.store[f"agent_adopted:{owner.instance_id}"] == adopter.instance_id


async def test_a_marker_write_that_answers_none_and_wrote_nothing_adopts_nothing(
    buffers: list[EventBuffer],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    redis = SilentMarker()
    redis.writes_the_marker = False
    owner, _release = await _stage_a_lapse(redis, buffers, monkeypatch)
    adopter = _new(buffers)

    with caplog.at_level(logging.WARNING, logger="guard_agent"):
        await adopter.initialize_redis(redis)

    assert len(adopter.event_buffer) == 0
    assert redis.renames() == []
    assert f"Skipping the adoption of instance {owner.instance_id}" in caplog.text


@pytest.mark.parametrize("trigger", ["a failed persist", "a failed confirm"])
async def test_the_first_failed_persist_or_confirm_holds_the_persisted_metrics(
    buffers: list[EventBuffer], trigger: str
) -> None:
    redis = DownableRedis()
    owner = await _persisted_worker(redis, buffers, events=1, metrics=1, tag="p")
    redis.down = True
    if trigger == "a failed persist":
        await owner.add_event(_event("k0"))
    else:
        assert await _take_events(owner) is not None

    during = await _take_metrics(owner)

    assert during == [], "the persisted metric was sent right after a Redis failure"
    assert len(owner.metric_buffer) == 1
    redis.down = False
    after = await _take_metrics(owner)
    assert after is not None
    assert [m.value for m in after] == [0.0]


async def test_one_failing_delete_of_a_sent_key_does_not_skip_the_re_claim(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = _fake_clock(monkeypatch)
    redis = DownableRedis()
    owner = await _persisted_worker(redis, buffers, events=1, metrics=1, tag="p")
    sent_key = redis.keys_of("agent_events:")[0].rsplit(":", 1)[-1]
    redis.down = True
    now[0] += 25.0
    assert await _take_events(owner) is not None
    redis.down = False

    async def refuse_the_sent_key(namespace: str, key: str) -> None:
        if key == sent_key:
            raise ConnectionError("this key will not delete")

    redis.before["delete"] = refuse_the_sent_key

    metrics = await _take_metrics(owner)

    assert metrics is not None
    assert [m.value for m in metrics] == [0.0], "the re-claim was skipped"
