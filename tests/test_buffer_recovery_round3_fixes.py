"""Fixes after the round 3 review: whose marker an abort may delete, a marker
write that answers None, outage flags set at the first failure, and a failing
to-confirm delete."""

import asyncio
from collections.abc import AsyncIterator

import pytest

from guard_agent.buffer import EventBuffer
from tests.test_buffer_recovery_round2 import RenamingRedis
from tests.test_buffer_restart_recovery import (
    _deliver,
    _new,
    _noticed_the_lapse,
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
