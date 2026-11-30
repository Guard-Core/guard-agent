import asyncio
import time
from collections.abc import Callable, Coroutine
from typing import TypeVar

from guard_agent._buffer_lifecycle import BufferLifecycleMixin
from guard_agent._buffer_liveness import BufferLivenessMixin
from guard_agent._buffer_overflow import BLOCK_POLICY_POLL_INTERVAL, BufferOverflowMixin
from guard_agent._buffer_redis import _PERSISTING
from guard_agent.models import SecurityEvent, SecurityMetric

T = TypeVar("T")


class BufferQueueMixin(BufferOverflowMixin, BufferLifecycleMixin, BufferLivenessMixin):
    events_flushed: int
    metrics_flushed: int
    redis_persist_failures: int
    _persist_overflow_logged: bool
    _redis_down: bool
    _pending_event_persists: dict[int, bool]
    _pending_metric_persists: dict[int, bool]

    def _spawn_persist(
        self,
        persist: Callable[[T], Coroutine[object, object, None]],
        item: T,
        pending: dict[int, bool],
    ) -> None:
        """Run a Redis persist as a tracked background task so the request
        path never waits on Redis; stop_auto_flush drains it. Nothing is
        spawned without a Redis handler, or while a persist is in flight in
        this context (a Redis failure reporting an event must not recurse)."""
        if not self.redis_handler or _PERSISTING.get():
            return
        if len(self._inflight_persist_tasks) >= self.config.buffer_size:
            self.redis_persist_failures += 1
            if not self._persist_overflow_logged:
                self._persist_overflow_logged = True
                self.logger.warning(
                    "Redis persist backlog at buffer_size="
                    f"{self.config.buffer_size}; buffering in memory only "
                    "until it drains"
                )
            return
        pending[id(item)] = True
        task = asyncio.create_task(persist(item))
        self._inflight_persist_tasks.add(task)
        task.add_done_callback(self._persist_done)

    def _persist_done(self, task: "asyncio.Task[None]") -> None:
        self._inflight_persist_tasks.discard(task)
        if not self._inflight_persist_tasks:
            self._persist_overflow_logged = False

    async def add_event(self, event: SecurityEvent) -> None:
        """Add security event to buffer honoring the configured overflow
        policy.

        Under the block policy, a requeue after a failed send always keeps
        its slot (durability wins over a new writer); this waiter never
        stalls past BLOCK_POLICY_POLL_INTERVAL before re-checking for space.
        """
        condition = self._get_event_condition()
        deadline = time.monotonic() + self.config.buffer_block_timeout
        async with condition:
            while True:
                must_wait = await self._resolve_event_overflow()
                if not must_wait:
                    self.event_buffer.append(event)
                    self.events_buffered += 1
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._drop_blocked_event()
                    return
                try:
                    await asyncio.wait_for(
                        condition.wait(),
                        timeout=min(BLOCK_POLICY_POLL_INTERVAL, remaining),
                    )
                except asyncio.TimeoutError:
                    pass

        self._spawn_persist(
            self._persist_and_track_event, event, self._pending_event_persists
        )

        if (
            len(self.event_buffer)
            >= self.config.buffer_size * self.config.high_watermark_ratio
        ):
            task: asyncio.Task[None] = asyncio.create_task(self._flush_if_needed())
            self._inflight_flush_tasks.add(task)
            task.add_done_callback(self._inflight_flush_tasks.discard)

    async def add_metric(self, metric: SecurityMetric) -> None:
        """Add metric to buffer honoring the configured overflow policy.

        See add_event for the block-policy starvation rule.
        """
        condition = self._get_metric_condition()
        deadline = time.monotonic() + self.config.buffer_block_timeout
        async with condition:
            while True:
                must_wait = await self._resolve_metric_overflow()
                if not must_wait:
                    self.metric_buffer.append(metric)
                    self.metrics_buffered += 1
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._drop_blocked_metric()
                    return
                try:
                    await asyncio.wait_for(
                        condition.wait(),
                        timeout=min(BLOCK_POLICY_POLL_INTERVAL, remaining),
                    )
                except asyncio.TimeoutError:
                    pass

        self._spawn_persist(
            self._persist_and_track_metric, metric, self._pending_metric_persists
        )

        if (
            len(self.metric_buffer)
            >= self.config.buffer_size * self.config.high_watermark_ratio
        ):
            task = asyncio.create_task(self._flush_if_needed())
            self._inflight_flush_tasks.add(task)
            task.add_done_callback(self._inflight_flush_tasks.discard)

    async def flush_events(self) -> list[SecurityEvent]:
        """Flush events and immediately forget Redis keys (legacy semantics)."""
        events, keys = await self.flush_events_with_keys()
        await self.confirm_event_redis_keys(keys)
        return events

    async def flush_metrics(self) -> list[SecurityMetric]:
        """Flush metrics and immediately forget Redis keys (legacy semantics)."""
        metrics, keys = await self.flush_metrics_with_keys()
        await self.confirm_metric_redis_keys(keys)
        return metrics

    async def flush_events_with_keys(
        self,
    ) -> tuple[list[SecurityEvent], list[str]]:
        """Flush events plus their Redis keys (one entry per event, "" when the
        event was never persisted to Redis); keys stay aligned with events so
        a failed send can requeue correctly with or without Redis configured."""
        await self._reclaim_if_lapsed()
        condition = self._get_event_condition()
        async with condition:
            events = list(self.event_buffer)
            for item in events:
                if id(item) in self._pending_event_persists:
                    self._pending_event_persists[id(item)] = False
            keys = [self._event_redis_keys.pop(id(event), "") for event in events]
            self.event_buffer.clear()
            self.events_flushed += len(events)
            self.last_flush_time = time.time()
            if events:
                condition.notify_all()
        return events, keys

    def _holds_for_outage(self, metric_id: int) -> bool:
        """While Redis is unreachable a persisted metric stays buffered: metrics
        carry no idempotency key, so sending one could count it twice."""
        return self._redis_down and metric_id in self._metric_redis_keys

    async def flush_metrics_with_keys(
        self,
    ) -> tuple[list[SecurityMetric], list[str]]:
        """Flush metrics plus their Redis keys (one entry per metric, "" when
        the metric was never persisted to Redis); keys stay aligned with
        metrics so a failed send can requeue correctly with or without Redis
        configured."""
        await self._reclaim_if_lapsed()
        condition = self._get_metric_condition()
        async with condition:
            metrics = list(self.metric_buffer)
            held = [m for m in metrics if self._holds_for_outage(id(m))]
            held_ids = {id(m) for m in held}
            metrics = [m for m in metrics if id(m) not in held_ids]
            for item in metrics:
                if id(item) in self._pending_metric_persists:
                    self._pending_metric_persists[id(item)] = False
            keys = [self._metric_redis_keys.pop(id(metric), "") for metric in metrics]
            self.metric_buffer.clear()
            self.metric_buffer.extend(held)
            self.metrics_flushed += len(metrics)
            self.last_flush_time = time.time()
            if metrics:
                condition.notify_all()
        return metrics, keys

    async def requeue_events_in_memory(
        self, events: list[SecurityEvent], keys: list[str]
    ) -> list[str]:
        """Push unsent events back to the front of the buffer; keep Redis
        keys. appendleft evicts from the tail when the buffer is full, so
        that is the side whose key gets forgotten; the caller must confirm
        (delete) the returned keys so their Redis records do not orphan."""
        evicted_keys: list[str] = []
        async with self._get_event_condition():
            for event, key in zip(reversed(events), reversed(keys), strict=True):
                if self._is_event_buffer_full():
                    self.events_dropped += 1
                    evicted_key = self._forget_newest_event_key()
                    if evicted_key:
                        evicted_keys.append(evicted_key)
                self.event_buffer.appendleft(event)
                if id(event) in self._pending_event_persists:
                    self._pending_event_persists[id(event)] = True
                if key:
                    self._event_redis_keys[id(event)] = key
        return evicted_keys

    async def requeue_metrics_in_memory(
        self, metrics: list[SecurityMetric], keys: list[str]
    ) -> list[str]:
        """Push unsent metrics back to the front of the buffer; keep Redis
        keys. appendleft evicts from the tail when the buffer is full, so
        that is the side whose key gets forgotten; the caller must confirm
        (delete) the returned keys so their Redis records do not orphan."""
        evicted_keys: list[str] = []
        async with self._get_metric_condition():
            for metric, key in zip(reversed(metrics), reversed(keys), strict=True):
                if self._is_metric_buffer_full():
                    self.metrics_dropped += 1
                    evicted_key = self._forget_newest_metric_key()
                    if evicted_key:
                        evicted_keys.append(evicted_key)
                self.metric_buffer.appendleft(metric)
                if id(metric) in self._pending_metric_persists:
                    self._pending_metric_persists[id(metric)] = True
                if key:
                    self._metric_redis_keys[id(metric)] = key
        return evicted_keys

    async def clear_buffer(self) -> None:
        """Clear all buffers, including the Redis-key maps so a later
        object cannot inherit a stale or foreign key via id() reuse."""
        event_condition = self._get_event_condition()
        async with event_condition:
            self.event_buffer.clear()
            self._event_redis_keys.clear()
            self._pending_event_persists.clear()
            event_condition.notify_all()

        metric_condition = self._get_metric_condition()
        async with metric_condition:
            self.metric_buffer.clear()
            self._metric_redis_keys.clear()
            self._pending_metric_persists.clear()
            metric_condition.notify_all()

        if self.redis_handler:
            await self._clear_redis_buffers()
