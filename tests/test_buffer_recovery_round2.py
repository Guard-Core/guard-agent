"""Round 2 of restart recovery: the atomic move of an adopted item, the sweep as
a task of its own, a failed first liveness write, the owner's local deadline and
the key of an item that expired.

Ordering is by events and gates in the stub; the real-Redis pins run on the
throwaway server REDIS_URL names, under a prefix of their own.
"""

import asyncio
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator
from types import TracebackType
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from guard_core.handlers.redis_handler import RedisManager
from guard_core.models import SecurityConfig
from redis.asyncio import Redis

from guard_agent.buffer import EventBuffer
from guard_agent.models import AgentConfig
from guard_agent.transport import HTTPTransport
from tests.test_buffer_restart_recovery import (
    FakeRedis,
    _crash,
    _deliver,
    _event,
    _fast_heartbeat,
    _in_a_liveness_task,
    _new,
    _noticed_the_lapse,
    _persisted_worker,
    _reached,
    _stage_a_lapse,
)
from tests.test_transport_poison_event import _Host

REDIS_URL = os.environ["REDIS_URL"]


@pytest.fixture
async def buffers() -> AsyncIterator[list[EventBuffer]]:
    made: list[EventBuffer] = []
    yield made
    for buffer in made:
        await buffer.stop_liveness()


class StubClient:
    """The raw client a handler hands out, over a FakeRedis (no key prefix)."""

    def __init__(self, redis: "RenamingRedis") -> None:
        self.redis = redis

    async def rename(self, source: str, destination: str) -> object:
        redis = self.redis
        redis.log.append(f"rename {source}")
        if redis.rename_failure is not None and redis.rename_failure.when == "before":
            raise redis.rename_failure.error
        if not redis._alive(source):
            raise ConnectionError("ERR no such key")
        redis.store[destination] = redis.store.pop(source)
        if source in redis.expires:
            redis.expires[destination] = redis.expires.pop(source)
        if redis.rename_failure is not None:
            raise redis.rename_failure.error
        return redis.rename_answer

    async def exists(self, *names: str) -> int:
        self.redis.log.append(f"exists {names[0]}")
        return sum(self.redis._alive(name) for name in names)


class RenameFailure:
    def __init__(self, error: Exception, when: str = "after") -> None:
        self.error = error
        self.when = when


class StubScope:
    def __init__(self, redis: "RenamingRedis") -> None:
        self.redis = redis

    async def __aenter__(self) -> StubClient:
        return StubClient(self.redis)

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        return None


class RenamingRedis(FakeRedis):
    """A handler whose get_connection yields a client with RENAME and EXISTS."""

    def __init__(self) -> None:
        super().__init__()
        self.rename_failure: RenameFailure | None = None
        self.rename_answer: object = True

    def get_connection(self) -> StubScope:
        return StubScope(self)

    def renames(self) -> list[str]:
        return [line for line in self.log if line.startswith("rename ")]


async def test_a_rename_that_ran_and_then_raised_keeps_the_item_once(
    buffers: list[EventBuffer],
) -> None:
    redis = RenamingRedis()
    await _persisted_worker(redis, buffers, events=2)
    await _crash(redis)
    redis.rename_failure = RenameFailure(ConnectionError("the reply was lost"))

    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    assert len(redis.renames()) == 2
    assert len(restarted.event_buffer) == 2
    sent: list[str] = []
    await _deliver(restarted, sent)
    assert sorted(sent) == ["e0", "e1"]
    assert redis.keys_of("agent_events:") == []


async def test_a_rename_that_answers_nothing_is_decided_by_exists(
    buffers: list[EventBuffer],
) -> None:
    redis = RenamingRedis()
    await _persisted_worker(redis, buffers, events=2)
    await _crash(redis)
    redis.rename_answer = None

    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    assert len(redis.renames()) == 2
    assert len([line for line in redis.log if line.startswith("exists ")]) == 2
    assert len(restarted.event_buffer) == 2


async def test_a_rename_that_never_ran_leaves_the_item_for_a_later_recovery(
    buffers: list[EventBuffer],
) -> None:
    redis = RenamingRedis()
    await _persisted_worker(redis, buffers, events=2)
    await _crash(redis)
    redis.rename_failure = RenameFailure(ConnectionError("refused"), when="before")

    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    assert len(redis.renames()) == 2
    assert len(restarted.event_buffer) == 0
    assert len(redis.keys_of("agent_events:")) == 2

    redis.rename_failure = None
    later = _new(buffers)
    await later.initialize_redis(redis)
    assert len(later.event_buffer) == 2


async def test_a_cluster_that_refuses_the_rename_moves_to_the_delete_claim(
    buffers: list[EventBuffer],
) -> None:
    redis = RenamingRedis()
    await _persisted_worker(redis, buffers, events=3)
    await _crash(redis)
    redis.rename_failure = RenameFailure(
        ConnectionError("CROSSSLOT Keys in request don't hash to the same slot"),
        when="before",
    )

    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    assert len(redis.renames()) == 1
    assert len(restarted.event_buffer) == 3
    sent: list[str] = []
    await _deliver(restarted, sent)
    assert sorted(sent) == ["e0", "e1", "e2"]
    assert redis.keys_of("agent_events:") == []


async def test_a_backend_without_get_connection_adopts_by_the_delete_claim(
    buffers: list[EventBuffer],
) -> None:
    redis = FakeRedis()
    await _persisted_worker(redis, buffers, events=2)
    await _crash(redis)

    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    assert len(restarted.event_buffer) == 2
    written = [
        line
        for line in redis.log
        if line.startswith(f"set_key agent_events:{restarted.instance_id}")
    ]
    deleted = [line for line in redis.log if line.startswith("delete agent_events:")]
    assert (len(written), len(deleted)) == (2, 2)


async def test_an_async_get_connection_is_not_a_context_manager(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never_called() -> object:
        raise AssertionError("an async get_connection is never called")

    redis = FakeRedis()
    monkeypatch.setattr(redis, "get_connection", never_called, raising=False)
    await _persisted_worker(redis, buffers, events=1)
    await _crash(redis)

    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    assert len(restarted.event_buffer) == 1


async def test_a_get_connection_that_is_no_context_manager_adopts_by_the_delete_claim(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = FakeRedis()
    monkeypatch.setattr(redis, "get_connection", object, raising=False)
    await _persisted_worker(redis, buffers, events=1)
    await _crash(redis)

    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    assert len(restarted.event_buffer) == 1


class GatedClient:
    """Holds each RENAME until two adopters have reached the same key."""

    def __init__(self, client: Redis, gate: "Gate") -> None:
        self.client = client
        self.gate = gate

    async def rename(self, source: str, destination: str) -> object:
        await self.gate.both_arrive(source)
        return await self.client.rename(source, destination)

    async def exists(self, *names: str) -> int:
        return int(await self.client.exists(*names))


class Gate:
    def __init__(self) -> None:
        self.arrivals: dict[str, int] = {}
        self.open: dict[str, asyncio.Event] = {}
        self.renames = 0

    async def both_arrive(self, source: str) -> None:
        self.renames += 1
        self.arrivals[source] = self.arrivals.get(source, 0) + 1
        gate = self.open.setdefault(source, asyncio.Event())
        if self.arrivals[source] == 2:
            gate.set()
        await gate.wait()


class GatedScope:
    def __init__(self, scope: Any, gate: Gate) -> None:
        self.scope = scope
        self.gate = gate

    async def __aenter__(self) -> GatedClient:
        return GatedClient(await self.scope.__aenter__(), self.gate)

    async def __aexit__(self, *details: Any) -> None:
        await self.scope.__aexit__(*details)


class GatedManager:
    """guard-core's RedisManager with an ordered RENAME."""

    def __init__(self, manager: RedisManager, gate: Gate) -> None:
        self.manager = manager
        self.gate = gate

    def __getattr__(self, name: str) -> Any:
        return getattr(self.manager, name)

    def get_connection(self) -> GatedScope:
        return GatedScope(self.manager.get_connection(), self.gate)

    async def keys(self, pattern: str) -> list[str]:
        """Sorted: SCAN order can differ between two scans while Redis rehashes,
        and the two adopters must reach the gate on the same key."""
        return sorted(await self.manager.keys(pattern) or [])


@pytest.fixture
async def real_redis() -> AsyncIterator[tuple[RedisManager, str]]:
    prefix = f"wpp9r2{uuid.uuid4().hex[:8]}:"
    manager = RedisManager(
        SecurityConfig(
            enable_redis=True,
            redis_url=REDIS_URL,
            redis_prefix=prefix,
            ban_on_hostile_signals=False,
            rate_limit=100,
            whitelist_access_only=False,
        )
    )
    await manager.initialize()
    yield manager, prefix
    client = Redis.from_url(REDIS_URL, decode_responses=True)
    for key in [k async for k in client.scan_iter(match=f"{prefix}*")]:
        await client.delete(key)
    await client.aclose()


async def test_two_adopters_ordered_on_one_key_send_each_item_once_on_a_real_redis(
    buffers: list[EventBuffer], real_redis: tuple[RedisManager, str]
) -> None:
    manager, _prefix = real_redis
    dead = await _persisted_worker(cast(Any, manager), buffers, events=3)
    await manager.delete("agent_alive", dead.instance_id)
    gate = Gate()
    gated = cast(Any, GatedManager(manager, gate))
    first, second = _new(buffers), _new(buffers)

    await asyncio.wait_for(
        asyncio.gather(first.initialize_redis(gated), second.initialize_redis(gated)),
        10,
    )

    assert gate.renames == 6
    sent: list[str] = []
    await _deliver(first, sent)
    await _deliver(second, sent)
    assert sorted(sent) == ["e0", "e1", "e2"]
    assert await manager.keys("agent_events:*") == []


async def test_an_adopted_event_keeps_the_idempotency_key_it_was_persisted_with(
    buffers: list[EventBuffer], real_redis: tuple[RedisManager, str]
) -> None:
    """A regression pin: it is green before the round too, since the old copy
    path kept the payload as well."""
    manager, _prefix = real_redis
    dead = await _persisted_worker(cast(Any, manager), buffers, events=3)
    persisted = sorted(str(e.idempotency_key) for e in dead.event_buffer)
    await manager.delete("agent_alive", dead.instance_id)

    restarted = _new(buffers)
    await restarted.initialize_redis(cast(Any, manager))

    adopted = sorted(str(e.idempotency_key) for e in restarted.event_buffer)
    assert adopted == persisted
    assert len(adopted) == 3


async def test_a_sweep_held_past_three_periods_does_not_stop_the_heartbeat(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    _fast_heartbeat(monkeypatch)
    redis = FakeRedis()
    await _persisted_worker(redis, buffers, events=1)
    sweep_started = asyncio.Event()
    release_sweep = asyncio.Event()
    beat = asyncio.Event()

    async def hold_the_sweep(pattern: str, _key: str) -> None:
        task = asyncio.current_task()
        if task is not None and task.get_name().startswith("guard-agent-sweep"):
            sweep_started.set()
            await release_sweep.wait()

    async def note_the_beat(namespace: str, key: str) -> None:
        if namespace == "agent_alive" and _in_a_liveness_task():
            beat.set()

    redis.before["keys"] = hold_the_sweep
    redis.before["set_key"] = note_the_beat
    owner = _new(buffers)
    await owner.initialize_redis(redis)

    assert await _reached(sweep_started), "the sweep never ran as a task of its own"
    for _ in range(4):
        beat.clear()
        assert await _reached(beat), "the heartbeat stopped while the sweep ran"
        redis.now += 0.5

    assert f"agent_alive:{owner.instance_id}" in redis.keys_of("agent_alive:")
    release_sweep.set()


class RefusesTheFirstWrite(FakeRedis):
    """set_key answers False for the first liveness key it is given."""

    refused = False

    async def set_key(
        self, namespace: str, key: str, value: str, ttl: int | None = None
    ) -> bool:
        if namespace == "agent_alive" and not self.refused:
            self.refused = True
            return False
        return await super().set_key(namespace, key, value, ttl)


@pytest.mark.parametrize("refusal", ["raises", "answers False"])
async def test_a_failed_first_liveness_write_makes_the_first_flush_reclaim(
    buffers: list[EventBuffer], refusal: str
) -> None:
    redis = FakeRedis() if refusal == "raises" else RefusesTheFirstWrite()
    failed = False

    async def fail_the_first_write(namespace: str, key: str) -> None:
        nonlocal failed
        if namespace == "agent_alive" and not failed:
            failed = True
            raise ConnectionError("redis is starting")

    if refusal == "raises":
        redis.before["set_key"] = fail_the_first_write
    owner = _new(buffers)
    await owner.initialize_redis(redis)
    assert redis.keys_of("agent_alive:") == []
    for index in range(2):
        await owner.add_event(_event(f"e{index}"))
    await owner.stop_auto_flush()

    sent: list[str] = []
    await _deliver(owner, sent)

    assert sorted(sent) == ["e0", "e1"]
    assert redis.keys_of("agent_alive:") == [f"agent_alive:{owner.instance_id}"]


def _answer(code: int) -> AsyncMock:
    response = AsyncMock()
    response.status_code = code
    response.json = MagicMock(return_value={"success": True})
    response.text = "x"
    response.headers = {}
    response.url = "u"
    return response


async def _owner_host(
    redis: FakeRedis, buffers: list[EventBuffer], now: list[float]
) -> tuple[_Host, AsyncMock]:
    config = AgentConfig(
        api_key="x-api-key-1",
        endpoint="https://example.com",
        retry_attempts=2,
        backoff_factor=0.001,
    )
    client = AsyncMock()
    client.is_closed = False
    transport = HTTPTransport(config)
    transport._client = client
    host = _Host(config, transport)
    buffers.append(host.buffer)
    await host.buffer.initialize_redis(redis)
    for index in range(2):
        await host.buffer.add_event(_event(f"e{index}"))
    await host.buffer.stop_auto_flush()
    return host, client


def _fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(
        EventBuffer, "_clock", staticmethod(lambda: now[0]), raising=False
    )
    return now


async def test_an_owner_past_its_deadline_requeues_instead_of_retrying_and_reclaims(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = _fake_clock(monkeypatch)
    redis = FakeRedis()
    host, client = await _owner_host(redis, buffers, now)
    posts: list[int] = []

    async def post(*_args: Any, **_kwargs: Any) -> AsyncMock:
        redis.log.append("post")
        posts.append(1)
        if len(posts) == 1:
            now[0] += 25.0
            return _answer(500)
        return _answer(200)

    client.post = post

    await host._flush_events()

    assert posts == [1]
    assert len(host.buffer.event_buffer) == 2
    host._events_retry_after = 0.0
    await host._flush_events()

    assert len(posts) == 2
    assert redis.log.index("post") < len(redis.log) - 1
    second_post = [i for i, line in enumerate(redis.log) if line == "post"][1]
    rewrite = max(
        i for i, line in enumerate(redis.log) if line.startswith("set_key agent_alive")
    )
    assert rewrite < second_post
    assert host.events_sent == 2


async def test_a_flush_past_the_deadline_reclaims_before_it_sends(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = _fake_clock(monkeypatch)
    redis = FakeRedis()
    host, client = await _owner_host(redis, buffers, now)

    async def post(*_args: Any, **_kwargs: Any) -> AsyncMock:
        redis.log.append("post")
        return _answer(200)

    client.post = post
    now[0] += 25.0
    rewrites = len(
        [line for line in redis.log if line.startswith("set_key agent_alive")]
    )

    await host._flush_events()

    after = [line for line in redis.log if line.startswith("set_key agent_alive")]
    assert len(after) == rewrites + 1
    assert redis.log.index("post") > redis.log.index(
        [line for line in redis.log if line.startswith("set_key agent_alive")][-1]
    )
    assert host.events_sent == 2


async def test_an_expired_own_key_with_no_holder_is_kept_and_sent_once(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    wall = [time.time()]
    monkeypatch.setattr(
        EventBuffer, "_wall_clock", staticmethod(lambda: wall[0]), raising=False
    )
    redis = FakeRedis()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    wall[0] += 3600.0
    redis.now += 3601.0
    persisted = 0
    all_persisted = asyncio.Event()

    async def count_the_persists(namespace: str, key: str) -> None:
        nonlocal persisted
        if namespace == f"agent_events:{owner.instance_id}":
            persisted += 1
            if persisted == 3:
                all_persisted.set()

    redis.before["set_key"] = count_the_persists
    release_heartbeat.set()

    assert await _reached(all_persisted), "the expired items were not kept"
    sent: list[str] = []
    await _deliver(owner, sent)
    assert sorted(sent) == ["e0", "e1", "e2"]
    assert redis.keys_of("agent_events:") == []


async def test_an_old_item_whose_key_another_instance_holds_is_dropped(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    wall = [time.time()]
    monkeypatch.setattr(
        EventBuffer, "_wall_clock", staticmethod(lambda: wall[0]), raising=False
    )
    redis = FakeRedis()
    owner, release_heartbeat = await _stage_a_lapse(redis, buffers, monkeypatch)
    wall[0] += 3600.0
    adopter = _new(buffers)
    await adopter.initialize_redis(redis)
    assert len(adopter.event_buffer) == 3
    noticed = await _noticed_the_lapse(redis)

    release_heartbeat.set()
    assert await _reached(noticed)
    sent: list[str] = []
    await _deliver(owner, sent)
    await _deliver(adopter, sent)

    assert sorted(sent) == ["e0", "e1", "e2"]
    listings = [line for line in redis.log if line.startswith("keys agent_events:*")]
    assert len(listings) == 3


async def test_a_key_that_is_not_a_persist_time_is_never_treated_as_expired(
    buffers: list[EventBuffer], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = FakeRedis()
    await _persisted_worker(redis, buffers, events=1)
    await _crash(redis)
    source = redis.keys_of("agent_events:")[0]
    redis.store["agent_events:" + source.split(":")[1] + ":odd"] = redis.store.pop(
        source
    )
    _fast_heartbeat(monkeypatch)
    release_heartbeat = asyncio.Event()

    async def park_the_heartbeat(namespace: str, key: str) -> None:
        if namespace == "agent_alive" and _in_a_liveness_task():
            await release_heartbeat.wait()

    redis.before["get_key"] = park_the_heartbeat
    restarted = _new(buffers)
    await restarted.initialize_redis(redis)
    assert len(restarted.event_buffer) == 1
    await redis.delete("agent_alive", restarted.instance_id)
    for key in redis.keys_of(f"agent_events:{restarted.instance_id}:"):
        redis.store.pop(key)
    noticed = await _noticed_the_lapse(redis)
    before = len([x for x in redis.log if x.startswith("keys agent_events:*")])

    release_heartbeat.set()
    assert await _reached(noticed)
    sent: list[str] = []
    await _deliver(restarted, sent)

    assert sent == []
    after = len([x for x in redis.log if x.startswith("keys agent_events:*")])
    assert after == before


class StealsAfterTheRead(RenamingRedis):
    """Another adopter takes the source key right after this one read it."""

    async def get_key(self, namespace: str, key: str) -> str | None:
        value = await super().get_key(namespace, key)
        if namespace.startswith(("agent_events:", "agent_metrics:")):
            self.store.pop(f"{namespace}:{key}", None)
        return value


async def test_a_lost_adoption_race_on_the_rename_path_logs_at_debug(
    buffers: list[EventBuffer], caplog: pytest.LogCaptureFixture
) -> None:
    redis = StealsAfterTheRead()
    await _persisted_worker(redis, buffers, events=2)
    await _crash(redis)
    caplog.set_level(logging.DEBUG, logger="guard_agent")

    restarted = _new(buffers)
    await restarted.initialize_redis(redis)

    lost = [r for r in caplog.records if "Lost the adoption race" in r.getMessage()]
    assert [r.levelname for r in lost] == ["DEBUG", "DEBUG"]
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert len(restarted.event_buffer) == 0
