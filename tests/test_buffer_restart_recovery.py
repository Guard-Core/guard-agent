import asyncio
import contextlib
import fnmatch
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import datetime, timezone

import pytest

from guard_agent.buffer import EventBuffer
from guard_agent.client import GuardAgentHandler
from guard_agent.models import AgentConfig, SecurityEvent, SecurityMetric

DEAD = "deadbeefdeadbeef"
Hook = Callable[[str, str], Awaitable[None]]


class SimulatedCrash(BaseException):
    """A process that dies between two Redis calls: no handler catches it."""


class FakeRedis:
    """One Redis shared by every buffer, with a clock the test moves and a hook
    per operation, so every interleaving is ordered by events, never by sleeps."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.expires: dict[str, float] = {}
        self.now = 0.0
        self.log: list[str] = []
        self.before: dict[str, Hook] = {}
        self.raise_after_delete: str | None = None

    def _alive(self, full: str) -> bool:
        return full in self.store and self.now < self.expires.get(full, float("inf"))

    async def _hook(self, op: str, namespace: str, key: str) -> None:
        self.log.append(f"{op} {namespace}:{key}")
        if op in self.before:
            await self.before[op](namespace, key)

    async def get_key(self, namespace: str, key: str) -> str | None:
        await self._hook("get_key", namespace, key)
        full = f"{namespace}:{key}"
        return self.store[full] if self._alive(full) else None

    async def set_key(
        self, namespace: str, key: str, value: str, ttl: int | None = None
    ) -> bool | None:
        await self._hook("set_key", namespace, key)
        full = f"{namespace}:{key}"
        self.store[full] = value
        if ttl is not None:
            self.expires[full] = self.now + ttl
        return True

    async def delete(self, namespace: str, key: str) -> int:
        await self._hook("delete", namespace, key)
        full = f"{namespace}:{key}"
        removed = int(self._alive(full))
        self.store.pop(full, None)
        if self.raise_after_delete and namespace.startswith(self.raise_after_delete):
            raise ConnectionError("redis dropped the reply")
        return removed

    async def keys(self, pattern: str) -> list[str]:
        await self._hook("keys", pattern, "")
        return [k for k in self.store if self._alive(k) and fnmatch.fnmatch(k, pattern)]

    async def initialize(self) -> None: ...

    def get_connection(self) -> object:
        raise AssertionError("the buffer reached for a raw Redis connection")

    def keys_of(self, prefix: str) -> list[str]:
        return sorted(k for k in self.store if self._alive(k) and k.startswith(prefix))


class LoggingTransport:
    """A transport that accepts everything and says so in the Redis log."""

    def __init__(self, redis: FakeRedis) -> None:
        self.redis = redis

    async def initialize(self) -> None: ...

    async def close(self) -> None:
        self.redis.log.append("transport close")

    async def send_events(self, events: list[SecurityEvent]) -> bool:
        self.redis.log.append("send events")
        return True

    async def send_metrics(self, metrics: list[SecurityMetric]) -> bool:
        return True


def _liveness_tasks() -> list[asyncio.Task[object]]:
    return [
        task
        for task in asyncio.all_tasks()
        if task.get_name().startswith("guard-agent-liveness")
    ]


@pytest.fixture(autouse=True)
def reset_singleton() -> Iterator[None]:
    GuardAgentHandler._instance = None
    yield
    GuardAgentHandler._instance = None


@pytest.fixture
async def buffers() -> AsyncIterator[list[EventBuffer]]:
    made: list[EventBuffer] = []
    yield made
    for buffer in made:
        stop = getattr(buffer, "stop_liveness", None)
        if stop is not None:
            await stop()


def _new(made: list[EventBuffer], size: int = 100) -> EventBuffer:
    buffer = EventBuffer(AgentConfig(api_key="k1234567890abc", buffer_size=size))
    made.append(buffer)
    return buffer


def _event(reason: str) -> SecurityEvent:
    return SecurityEvent(
        timestamp=datetime.now(timezone.utc),
        event_type="penetration_attempt",
        ip_address="203.0.113.7",
        action_taken="logged",
        reason=reason,
    )


def _metric(value: float) -> SecurityMetric:
    return SecurityMetric(
        timestamp=datetime.now(timezone.utc), metric_type="request_count", value=value
    )


async def _persisted_worker(
    redis: FakeRedis,
    made: list[EventBuffer],
    events: int,
    metrics: int = 0,
    tag: str = "e",
) -> EventBuffer:
    worker = _new(made)
    await worker.initialize_redis(redis)
    for index in range(events):
        await worker.add_event(_event(f"{tag}{index}"))
    for index in range(metrics):
        await worker.add_metric(_metric(float(index)))
    await worker.stop_auto_flush()
    return worker


async def _crash(redis: FakeRedis) -> None:
    """The worker's process is gone: its liveness key lapses, its items stay."""
    redis.now += 60.0


async def _deliver(buffer: EventBuffer, sent: list[str]) -> None:
    events, keys = await buffer.flush_events_with_keys()
    sent.extend(event.reason or "" for event in events)
    await buffer.confirm_event_redis_keys(keys)


async def _reached(event: asyncio.Event) -> bool:
    try:
        await asyncio.wait_for(event.wait(), 5)
    except asyncio.TimeoutError:
        return False
    return True


def _fast_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(EventBuffer, "_LIVENESS_PERIOD_SECONDS", 0.01, raising=False)


async def test_a_restarted_buffer_adopts_the_dead_instances_items_and_sends_each_once(
    buffers: list[EventBuffer],
) -> None:
    redis = FakeRedis()
    dead = await _persisted_worker(redis, buffers, events=3, metrics=2)
    await _crash(redis)
    assert len(redis.keys_of("agent_events:")) == 3

    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    assert (len(restarted.event_buffer), len(restarted.metric_buffer)) == (3, 2)
    sent: list[str] = []
    await _deliver(restarted, sent)
    metrics, metric_keys = await restarted.flush_metrics_with_keys()
    await restarted.confirm_metric_redis_keys(metric_keys)
    assert sorted(sent) == ["e0", "e1", "e2"]
    assert len(metrics) == 2
    assert redis.keys_of("agent_events:") == []
    assert redis.keys_of("agent_metrics:") == []
    assert dead.instance_id != restarted.instance_id


async def test_a_live_instances_items_are_never_adopted(
    buffers: list[EventBuffer],
) -> None:
    redis = FakeRedis()
    live = await _persisted_worker(redis, buffers, events=3)
    assert redis.keys_of("agent_alive:") == [f"agent_alive:{live.instance_id}"]

    other = _new(buffers)
    await other.initialize_redis(redis)

    assert len(other.event_buffer) == 0
    assert len(redis.keys_of(f"agent_events:{live.instance_id}:")) == 3
    assert len(live.event_buffer) == 3


async def test_two_buffers_starting_together_adopt_each_item_exactly_once(
    buffers: list[EventBuffer],
) -> None:
    redis = FakeRedis()
    await _persisted_worker(redis, buffers, events=3)
    await _crash(redis)
    copies: dict[str, set[str]] = {}
    both_copied: dict[str, asyncio.Event] = {}
    source_keys = {k.split(":")[-1] for k in redis.keys_of("agent_events:")}

    async def hold_until_both_copied(namespace: str, key: str) -> None:
        if key in source_keys and namespace.startswith("agent_events:"):
            copies.setdefault(key, set()).add(namespace)
            gate = both_copied.setdefault(key, asyncio.Event())
            if len(copies[key]) == 2:
                gate.set()
            await gate.wait()

    redis.before["set_key"] = hold_until_both_copied
    first, second = _new(buffers), _new(buffers)

    await asyncio.wait_for(
        asyncio.gather(first.initialize_redis(redis), second.initialize_redis(redis)),
        10,
    )

    sent: list[str] = []
    await _deliver(first, sent)
    await _deliver(second, sent)
    assert sorted(sent) == ["e0", "e1", "e2"]
    assert len(first.event_buffer) + len(second.event_buffer) == 0
    assert redis.keys_of("agent_events:") == []


async def test_a_crash_between_the_copy_and_the_delete_sends_each_item_once(
    buffers: list[EventBuffer],
) -> None:
    redis = FakeRedis()
    await _persisted_worker(redis, buffers, events=3)
    await _crash(redis)

    async def die_at_the_first_delete(namespace: str, key: str) -> None:
        if namespace.startswith("agent_events:"):
            raise SimulatedCrash

    crashed = _new(buffers)
    redis.before["delete"] = die_at_the_first_delete
    with contextlib.suppress(SimulatedCrash):
        await crashed.initialize_redis(redis)
    redis.before.pop("delete")
    redis.now += 60.0

    survivor = _new(buffers)
    await survivor.initialize_redis(redis)

    assert len(survivor.event_buffer) == 3
    sent: list[str] = []
    await _deliver(survivor, sent)
    assert sorted(sent) == ["e0", "e1", "e2"]
    assert redis.keys_of("agent_events:") == []


async def test_a_send_held_past_three_periods_keeps_its_liveness_key(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    _fast_heartbeat(monkeypatch)
    redis = FakeRedis()
    owner = await _persisted_worker(redis, buffers, events=2)
    events, keys = await owner.flush_events_with_keys()
    release = asyncio.Event()

    async def held_send() -> None:
        await release.wait()
        await owner.confirm_event_redis_keys(keys)

    send = asyncio.create_task(held_send())
    beat = asyncio.Event()

    async def note_beat(namespace: str, key: str) -> None:
        if namespace == "agent_alive":
            beat.set()

    redis.before["set_key"] = note_beat
    for _ in range(4):
        beat.clear()
        assert await _reached(beat), (
            "the liveness key was not refreshed while a send was held"
        )
        redis.now += 0.5

    assert redis.keys_of("agent_alive:") == [f"agent_alive:{owner.instance_id}"]
    other = _new(buffers)
    await other.initialize_redis(redis)
    assert len(other.event_buffer) == 0
    assert len(events) == 2
    release.set()
    await send


async def _stage_a_lapse(
    redis: FakeRedis,
    buffers: list[EventBuffer],
    monkeypatch: pytest.MonkeyPatch,
    metrics: int = 0,
) -> tuple[EventBuffer, asyncio.Event]:
    """An owner with 3 persisted events whose key is deleted by hand and whose
    heartbeat is parked at its read of that key until the test lets it go."""
    _fast_heartbeat(monkeypatch)
    release_heartbeat = asyncio.Event()

    async def park_the_heartbeat(namespace: str, key: str) -> None:
        if namespace == "agent_alive" and _in_a_liveness_task():
            await release_heartbeat.wait()

    redis.before["get_key"] = park_the_heartbeat
    owner = await _persisted_worker(redis, buffers, events=3, metrics=metrics)
    await redis.delete("agent_alive", owner.instance_id)
    return owner, release_heartbeat


def _in_a_liveness_task() -> bool:
    task = asyncio.current_task()
    return task is not None and task.get_name().startswith("guard-agent-liveness")


async def test_an_owner_and_a_half_done_adopter_send_each_item_once(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = FakeRedis()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    adopter = _new(buffers)
    copied = asyncio.Event()
    release_delete = asyncio.Event()

    async def stall_the_adopters_delete(namespace: str, key: str) -> None:
        if asyncio.current_task() is adopter_task:
            copied.set()
            await release_delete.wait()

    redis.before["delete"] = stall_the_adopters_delete
    adopter_task = asyncio.create_task(adopter.initialize_redis(redis))
    assert await _reached(copied), "the adopter never reached its claim"
    assert redis.keys_of(f"agent_events:{adopter.instance_id}:") != []

    reclaimed = asyncio.Event()

    async def note_the_rewrite(namespace: str, key: str) -> None:
        if namespace == f"agent_events:{owner.instance_id}":
            reclaimed.set()

    redis.before["set_key"] = note_the_rewrite
    release_heartbeat.set()
    assert await _reached(reclaimed), "the owner never re-claimed its items"
    release_delete.set()
    await adopter_task

    sent: list[str] = []
    await _deliver(owner, sent)
    await _deliver(adopter, sent)
    assert sorted(sent) == ["e0", "e1", "e2"]
    assert f"agent_alive:{owner.instance_id}" in redis.keys_of("agent_alive:")


async def test_a_flush_during_a_lapse_waits_for_the_reclaim(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = FakeRedis()
    owner, release_heartbeat = await _stage_a_lapse(
        redis, buffers, monkeypatch, metrics=2
    )
    adopter = _new(buffers)
    await adopter.initialize_redis(redis)
    assert (len(adopter.event_buffer), len(adopter.metric_buffer)) == (3, 2)

    in_reclaim = asyncio.Event()
    release_reclaim = asyncio.Event()

    async def park_the_rewrite(namespace: str, key: str) -> None:
        if namespace == "agent_alive" and _in_a_liveness_task():
            in_reclaim.set()
            await release_reclaim.wait()

    redis.before["set_key"] = park_the_rewrite
    release_heartbeat.set()
    assert await _reached(in_reclaim), "the owner never noticed the lapse"

    event_flush = asyncio.create_task(owner.flush_events_with_keys())
    metric_flush = asyncio.create_task(owner.flush_metrics_with_keys())
    release_reclaim.set()
    events, _ = await event_flush
    metrics, _ = await metric_flush

    assert (events, metrics) == ([], [])
    assert (len(owner.event_buffer), len(owner.metric_buffer)) == (0, 0)
    sent: list[str] = []
    await _deliver(adopter, sent)
    assert sorted(sent) == ["e0", "e1", "e2"]
    assert len(adopter.metric_buffer) == 2


async def test_the_key_is_written_before_the_handler_and_deleted_after_the_last_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = FakeRedis()
    agent = GuardAgentHandler(AgentConfig(api_key="k1234567890abc"))
    handler_set_at_write: list[bool] = []

    async def note_the_handler(namespace: str, key: str) -> None:
        if namespace == "agent_alive":
            handler_set_at_write.append(agent.buffer.redis_handler is not None)

    redis.before["set_key"] = note_the_handler
    agent.__dict__["transport"] = LoggingTransport(redis)
    await agent.initialize_redis(redis)
    await agent.start()
    await agent.buffer.add_event(_event("last"))
    await agent.stop()

    assert handler_set_at_write == [False]
    drops = [
        i for i, line in enumerate(redis.log) if line.startswith("delete agent_alive")
    ]
    assert len(drops) == 1, "the liveness key was not deleted on stop"
    after = redis.log[drops[0] + 1 :]
    assert [
        line for line in after if line.startswith(("send", "delete agent_events"))
    ] == []
    assert redis.log.index("send events") < drops[0]
    assert drops[0] < redis.log.index("transport close")
    assert redis.keys_of("agent_alive:") == []


async def test_a_key_written_by_v3_2_4_is_left_alone(
    buffers: list[EventBuffer],
) -> None:
    redis = FakeRedis()
    await _persisted_worker(redis, buffers, events=1)
    await _crash(redis)
    legacy = _event("legacy").model_dump_json()
    redis.store["agent_events:event_1_legacy"] = legacy
    redis.store["agent_metrics:metric_1_legacy"] = _metric(1.0).model_dump_json()

    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    assert len(restarted.event_buffer) == 1
    assert redis.store["agent_events:event_1_legacy"] == legacy
    assert "agent_metrics:metric_1_legacy" in redis.store


async def test_a_delete_that_removes_the_key_and_then_raises_still_sends_the_item_once(
    buffers: list[EventBuffer],
) -> None:
    redis = FakeRedis()
    await _persisted_worker(redis, buffers, events=2)
    await _crash(redis)
    redis.raise_after_delete = "agent_events:"
    restarted = _new(buffers)

    await restarted.initialize_redis(redis)
    redis.raise_after_delete = None

    assert len(restarted.event_buffer) == 2
    sent: list[str] = []
    await _deliver(restarted, sent)
    assert sorted(sent) == ["e0", "e1"]
    assert redis.keys_of("agent_events:") == []


async def test_a_delete_that_raises_without_removing_leaves_the_item_for_later(
    buffers: list[EventBuffer],
) -> None:
    redis = FakeRedis()
    await _persisted_worker(redis, buffers, events=2)
    await _crash(redis)
    source = next(k.split(":")[1] for k in redis.keys_of("agent_events:"))

    async def fail_before_removing(namespace: str, key: str) -> None:
        if namespace == f"agent_events:{source}":
            raise ConnectionError("redis refused the delete")

    redis.before["delete"] = fail_before_removing
    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    assert len(restarted.event_buffer) == 0
    assert len(redis.keys_of(f"agent_events:{source}:")) == 2
    assert redis.keys_of(f"agent_events:{restarted.instance_id}:") == []

    redis.before.pop("delete")
    again = _new(buffers)
    await again.initialize_redis(redis)
    assert len(again.event_buffer) == 2


async def test_an_adoption_into_a_full_buffer_deletes_the_key_of_the_evicted_item(
    buffers: list[EventBuffer],
) -> None:
    redis = FakeRedis()
    await _persisted_worker(redis, buffers, events=5)
    await _crash(redis)

    restarted = _new(buffers, size=2)
    await restarted.initialize_redis(redis)

    assert len(restarted.event_buffer) == 2
    assert len(redis.keys_of(f"agent_events:{restarted.instance_id}:")) == 2
    assert len(redis.keys_of("agent_events:")) == 2


async def test_an_instance_that_died_just_before_the_start_is_adopted_one_ttl_later(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = FakeRedis()
    dead = await _persisted_worker(redis, buffers, events=3)
    _fast_heartbeat(monkeypatch)
    sweeping = asyncio.Event()

    async def note_the_sweep(pattern: str, _key: str) -> None:
        if pattern.startswith(f"agent_metrics:{dead.instance_id}:"):
            sweeping.set()

    redis.before["keys"] = note_the_sweep
    restarted = _new(buffers)
    await restarted.initialize_redis(redis)
    assert len(restarted.event_buffer) == 0

    redis.now += 60.0
    assert await _reached(sweeping), "the second sweep never adopted the instance"
    assert len(restarted.event_buffer) == 3


async def _noticed_the_lapse(redis: FakeRedis) -> asyncio.Event:
    """Set when a liveness task writes its key: the first write after a lapse
    starts the reclaim, which holds the recovery lock a flush then waits for."""
    noticed = asyncio.Event()

    async def note(namespace: str, key: str) -> None:
        if namespace == "agent_alive" and _in_a_liveness_task():
            noticed.set()

    redis.before["set_key"] = note
    return noticed


async def test_a_reclaim_that_cannot_persist_again_keeps_the_items_in_memory(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = FakeRedis()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    noticed = await _noticed_the_lapse(redis)
    note = redis.before["set_key"]

    async def refuse_the_rewrite(namespace: str, key: str) -> None:
        await note(namespace, key)
        if namespace == f"agent_events:{owner.instance_id}":
            raise ConnectionError("redis is read only")

    redis.before["set_key"] = refuse_the_rewrite
    release_heartbeat.set()
    assert await _reached(noticed)

    sent: list[str] = []
    await _deliver(owner, sent)

    assert sorted(sent) == ["e0", "e1", "e2"]
    assert owner.redis_persist_failures == 3


async def test_an_item_a_flush_took_during_the_reclaim_leaves_no_fresh_key_behind(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = FakeRedis()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    noticed = await _noticed_the_lapse(redis)
    note = redis.before["set_key"]

    async def flush_during_the_reclaim(namespace: str, key: str) -> None:
        await note(namespace, key)
        if namespace == f"agent_events:{owner.instance_id}":
            owner.event_buffer.clear()
            owner._event_redis_keys.clear()

    redis.before["set_key"] = flush_during_the_reclaim
    release_heartbeat.set()
    assert await _reached(noticed)
    await owner.stop_liveness()

    assert redis.keys_of(f"agent_events:{owner.instance_id}:") == []


async def test_a_metric_another_adopter_claimed_first_is_not_adopted(
    buffers: list[EventBuffer],
) -> None:
    redis = FakeRedis()
    await _persisted_worker(redis, buffers, events=1, metrics=1)
    await _crash(redis)
    raced: list[str] = []

    async def another_adopter_wins(namespace: str, key: str) -> None:
        for source in redis.keys_of("agent_"):
            if source.endswith(f":{key}") and source.rsplit(":", 1)[0] != namespace:
                redis.store.pop(source)
                raced.append(source)

    redis.before["set_key"] = another_adopter_wins
    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    assert len(raced) == 2
    assert (len(restarted.event_buffer), len(restarted.metric_buffer)) == (0, 0)
    assert redis.keys_of(f"agent_events:{restarted.instance_id}:") == []
    assert redis.keys_of(f"agent_metrics:{restarted.instance_id}:") == []


async def test_a_second_initialize_keeps_the_one_liveness_task(
    buffers: list[EventBuffer],
) -> None:
    redis = FakeRedis()
    buffer = _new(buffers)

    await buffer.initialize_redis(redis)
    await buffer.initialize_redis(redis)

    assert len(_liveness_tasks()) == 1


async def test_a_delete_of_the_liveness_key_that_fails_does_not_stop_the_stop(
    caplog: pytest.LogCaptureFixture,
) -> None:
    redis = FakeRedis()
    agent = GuardAgentHandler(AgentConfig(api_key="k1234567890abc"))
    agent.__dict__["transport"] = LoggingTransport(redis)
    await agent.initialize_redis(redis)
    redis.raise_after_delete = "agent_alive"

    with caplog.at_level(logging.WARNING, logger="guard_agent"):
        await agent.stop()

    assert "Failed to delete the liveness key" in caplog.text
    assert "transport close" in redis.log
    assert _liveness_tasks() == []


async def test_a_heartbeat_that_fails_is_logged_and_the_next_one_runs(
    buffers: list[EventBuffer],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _fast_heartbeat(monkeypatch)
    redis = FakeRedis()
    buffer = _new(buffers)
    await buffer.initialize_redis(redis)
    failed = asyncio.Event()
    recovered = asyncio.Event()

    async def fail_once(namespace: str, key: str) -> None:
        if namespace == "agent_alive" and not failed.is_set():
            failed.set()
            raise ConnectionError("redis is down")
        recovered.set()

    redis.before["get_key"] = fail_once
    with caplog.at_level(logging.WARNING, logger="guard_agent"):
        assert await _reached(failed)
        assert await _reached(recovered)

    assert "Liveness heartbeat failed: redis is down" in caplog.text
