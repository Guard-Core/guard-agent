import asyncio
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from guard_agent._buffer_redis import (
    _GONE,
    _OURS,
    _PRESENT,
    ADOPTED_NAMESPACE,
    BufferRedisMixin,
)
from guard_agent.exceptions import GuardAgentError
from guard_agent.models import SecurityEvent, SecurityMetric
from guard_agent.protocols import RedisHandlerProtocol

T = TypeVar("T")

LIVENESS_NAMESPACE = "agent_alive"

LIVENESS_PERIODS_PER_TTL = 3


class BufferLivenessMixin(BufferRedisMixin):
    """Tells the other instances this one is alive, and adopts the dead ones' items.

    A dedicated task refreshes ``agent_alive:<instance_id>`` every period, so a
    flush that blocks (a slow send) never lets the key lapse. An instance with
    persisted items and no liveness key is dead: the next start adopts them.
    """

    _LIVENESS_PERIOD_SECONDS = 10.0
    _clock = staticmethod(time.monotonic)
    _liveness_task: asyncio.Task[None] | None
    _sweep_task: asyncio.Task[None] | None
    _liveness_ok_at: float | None
    _lapsed: bool
    _redis_down: bool
    _recovery_lock: asyncio.Lock | None
    _event_condition: asyncio.Condition | None
    _metric_condition: asyncio.Condition | None

    @property
    def _liveness_ttl_seconds(self) -> int:
        return math.ceil(LIVENESS_PERIODS_PER_TTL * self._LIVENESS_PERIOD_SECONDS)

    def _get_recovery_lock(self) -> asyncio.Lock:
        if self._recovery_lock is None:
            self._recovery_lock = asyncio.Lock()
        return self._recovery_lock

    async def _write_liveness(self, redis_handler: RedisHandlerProtocol) -> None:
        written = await redis_handler.set_key(
            LIVENESS_NAMESPACE, self.instance_id, "1", ttl=self._liveness_ttl_seconds
        )
        if written is False:
            raise GuardAgentError("Redis refused the liveness key")
        self._liveness_ok_at = self._clock()

    def past_liveness_deadline(self) -> bool:
        """True once the last liveness write is old enough that the key may be
        about to lapse (TTL minus one period): another instance could adopt this
        one's items, so nothing is sent before they are re-claimed."""
        if (
            self.redis_handler is None
            or self._liveness_ok_at is None
            or self._redis_down
        ):
            return False
        grace = self._liveness_ttl_seconds - self._LIVENESS_PERIOD_SECONDS
        return self._clock() - self._liveness_ok_at >= grace

    async def start_liveness(self, redis_handler: RedisHandlerProtocol) -> None:
        """Write the key before the handler is set (persisting starts with the
        handler), then keep it fresh from its own task."""
        try:
            await self._write_liveness(redis_handler)
        except Exception as e:
            self._lapsed = True
            self.logger.warning(f"Failed to write the liveness key: {e}")
        self.redis_handler = redis_handler
        if self._liveness_task is None or self._liveness_task.done():
            self._liveness_task = asyncio.create_task(
                self._liveness_loop(), name=f"guard-agent-liveness-{self.instance_id}"
            )

    async def stop_liveness(self) -> None:
        """Stop refreshing and delete the key; run it after the last flush and the
        persist drain, so the items still unsent become adoptable only then."""
        tasks = [self._liveness_task, self._sweep_task]
        self._liveness_task = self._sweep_task = None
        for task in tasks:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self.redis_handler is None:
            return
        try:
            await self.redis_handler.delete(LIVENESS_NAMESPACE, self.instance_id)
        except Exception as e:
            self.logger.warning(f"Failed to delete the liveness key: {e}")

    async def _liveness_loop(self) -> None:
        beats = 0
        while True:
            await asyncio.sleep(self._LIVENESS_PERIOD_SECONDS)
            beats += 1
            try:
                await self._heartbeat()
                if beats == LIVENESS_PERIODS_PER_TTL + 1:
                    # One more sweep, a task of its own so a slow listing never
                    # delays a heartbeat: an instance that died just before this
                    # one started still held a live key then.
                    self._sweep_task = asyncio.create_task(
                        self._adopt_dead_instances(),
                        name=f"guard-agent-sweep-{self.instance_id}",
                    )
            except Exception as e:
                self.logger.warning(f"Liveness heartbeat failed: {e}")

    async def _heartbeat(self) -> None:
        redis_handler = self._require_redis_handler()
        if await redis_handler.get_key(LIVENESS_NAMESPACE, self.instance_id) is None:
            self._lapsed = True
        if self._lapsed:
            await self._reclaim_if_lapsed()
        else:
            await self._write_liveness(redis_handler)
            await self._delete_unconfirmed()

    async def _adopt_dead_instances(self) -> None:
        redis_handler = self._require_redis_handler()
        try:
            for instance_id in await self.list_persisted_instances():
                if await redis_handler.get_key(LIVENESS_NAMESPACE, instance_id) is None:
                    await self._recover_instance(instance_id, require_dead=True)
        except Exception as e:
            self.logger.warning(f"Failed to adopt the items of dead instances: {e}")

    def _needs_reclaim(self) -> bool:
        return self._lapsed or self.past_liveness_deadline()

    async def _reclaim_if_lapsed(self) -> None:
        """After a lapse, or past the local deadline, re-own every held item
        before any flush sends it.

        The key is rewritten first, so the fresh copies are protected. Each held
        item's own key is then claimed with a delete: removed means still ours
        (persist it again), nothing removed means another instance adopted it
        (drop it here, that instance sends it), unless the key could have
        expired. The flush path takes no lock while the key is held.
        """
        if not self._needs_reclaim():
            return
        async with self._get_recovery_lock():
            if not self._needs_reclaim():
                return
            self._lapsed = True
            try:
                await self._reclaim_all()
            except Exception as e:
                self._note_outage(e)
                return
            self._lapsed = False
            self._redis_down = False

    def _note_outage(self, error: Exception) -> None:
        """Redis cannot be reached for the re-claim: the flush goes on without it,
        sending what no adopter can have (items with no key, and events, which the
        SaaS deduplicates) and holding the persisted metrics until Redis answers."""
        if not self._redis_down:
            self.logger.warning(
                f"Redis is unreachable for the re-claim: {error}; sending without "
                f"it and holding persisted metrics until Redis answers"
            )
        self._redis_down = True

    def _event_kind(self) -> "_Kind[SecurityEvent]":
        return _Kind(
            self._get_event_condition(),
            self.event_buffer,
            self._event_redis_keys,
            self._pending_event_persists,
            self._event_namespace,
            self._persist_event_to_redis,
            self.confirm_event_redis_keys,
        )

    def _metric_kind(self) -> "_Kind[SecurityMetric]":
        return _Kind(
            self._get_metric_condition(),
            self.metric_buffer,
            self._metric_redis_keys,
            self._pending_metric_persists,
            self._metric_namespace,
            self._persist_metric_to_redis,
            self.confirm_metric_redis_keys,
        )

    async def _reclaim_all(self) -> None:
        """Claim every held key, then read the adoption marker, then settle.

        The marker is read only after the claims (a delete that finds nothing
        before an adopter's marker could otherwise be read as lost), and it
        decides what a key that is gone means: with the marker another instance
        took the item, without it Redis lost the key and the item is still ours.
        """
        redis_handler = self._require_redis_handler()
        await self._write_liveness(redis_handler)
        try:
            await self._delete_unconfirmed()
        except Exception as e:
            # Redis answered the liveness write: one key that will not delete is
            # no outage, and the re-claim must not wait for it.
            self.logger.warning(f"Failed to delete a sent item's key: {e}")
        events, metrics = self._event_kind(), self._metric_kind()
        claimed_events = await self._claim_kind(events)
        claimed_metrics = await self._claim_kind(metrics)
        marker = await redis_handler.get_key(ADOPTED_NAMESPACE, self.instance_id)
        await self._settle_kind(events, claimed_events, marker is not None)
        await self._settle_kind(metrics, claimed_metrics, marker is not None)
        if marker is not None:
            await redis_handler.delete(ADOPTED_NAMESPACE, self.instance_id)

    async def _claim_kind(self, kind: "_Kind[T]") -> list[tuple[T, str]]:
        """Claim each held item's own key; the items that were claimed lose their
        key at once, so a failure before they are persisted again leaves them
        keyless (sent from memory, never mistaken for an adopted item)."""
        async with kind.condition:
            held = [(i, kind.keys[id(i)]) for i in kind.buffer if id(i) in kind.keys]
        claimed: list[tuple[T, str]] = []
        for item, key in held:
            outcome = await self._claim_outcome(kind.namespace, key)
            if outcome == _OURS:
                kind.keys.pop(id(item), None)
            claimed.append((item, outcome))
        return claimed

    async def _settle_kind(
        self, kind: "_Kind[T]", claimed: list[tuple[T, str]], adopted: bool
    ) -> None:
        lost = {
            id(item)
            for item, outcome in claimed
            if outcome == _PRESENT or (outcome == _GONE and adopted)
        }
        fresh: dict[int, str] = {}
        for item, _ in claimed:
            if id(item) not in lost:
                fresh_key = await kind.persist(item)
                if fresh_key is not None:
                    fresh[id(item)] = fresh_key
        async with kind.condition:
            self._settle_reclaim(
                kind.buffer,
                kind.keys,
                kind.pending,
                [item for item, _ in claimed],
                lost,
                fresh,
            )
        # Items a flush took while the claims ran: their fresh copy is not needed.
        await kind.confirm(list(fresh.values()))

    @staticmethod
    def _settle_reclaim(
        buffer: "deque[T]",
        keys: dict[int, str],
        pending: dict[int, bool],
        held: list[T],
        lost: set[int],
        fresh: dict[int, str],
    ) -> None:
        """Drop the lost items, track the fresh keys of the ones still buffered."""
        if lost:
            kept = [item for item in buffer if id(item) not in lost]
            buffer.clear()
            buffer.extend(kept)
        present = {id(item) for item in buffer}
        for item in held:
            keys.pop(id(item), None)
            if id(item) in lost:
                pending.pop(id(item), None)
            elif id(item) in present and id(item) in fresh:
                keys[id(item)] = fresh.pop(id(item))


@dataclass(frozen=True)
class _Kind(Generic[T]):
    """What the re-claim needs of events, or of metrics."""

    condition: asyncio.Condition
    buffer: "deque[T]"
    keys: dict[int, str]
    pending: dict[int, bool]
    namespace: str
    persist: Callable[[T], Awaitable[str | None]]
    confirm: Callable[[list[str]], Awaitable[None]]
