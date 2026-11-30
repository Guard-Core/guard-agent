import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from guard_agent._transport_dispatch import (
    FLUSH_ACCEPTED,
    FLUSH_DROPS,
    FLUSH_PAST_DEADLINE,
    OwnedByTask,
)
from guard_agent._transport_lifecycle import TransportLifecycleMixin
from guard_agent._transport_send import TransportSendMixin
from guard_agent.buffer import EventBuffer
from guard_agent.models import AgentConfig, SecurityEvent, SecurityMetric
from guard_agent.utils import calculate_backoff_delay, fire_error_hook

_PARTIAL_FAILURE_MAX_BACKOFF_SECONDS = 300.0


def _refused_for_quota(transport: object) -> int:
    """The transport's lifetime count of batches the server refused for quota."""
    count = getattr(transport, "batches_refused_for_quota", 0)
    return count if isinstance(count, int) else 0


def _without_dropped(
    items: list, keys: list[str], dropped: list
) -> tuple[list, list[str], list[str]]:
    """The items and keys that stay for a retry, and the keys of the dropped."""
    if not dropped:
        return items, keys, []
    dropped_ids = {id(item) for item in dropped}
    kept: list = []
    kept_keys: list[str] = []
    dropped_keys: list[str] = []
    for item, key in zip(items, keys, strict=True):
        if id(item) in dropped_ids:
            dropped_keys.append(key)
        else:
            kept.append(item)
            kept_keys.append(key)
    return kept, kept_keys, dropped_keys


class _Held:
    """What one flush holds: items, their Redis keys, and the poison reported."""

    def __init__(self, items: list, keys: list[str]) -> None:
        self.items = items
        self.keys = keys
        self.dropped: list = []
        self.counted = 0
        self.drops: dict[str, int] = {}
        self.accepted: list = []
        self.delivered = 0

    def delivered_and_lost(self, kind: str) -> tuple[int, int]:
        """What this flush's accepted batch delivered and what it lost.

        The loss is the drops made while this flush sent, less the poison it
        already counted; it never exceeds what the batch held.
        """
        lost = min(len(self.items), max(0, self.drops.get(kind, 0) - self.counted))
        return len(self.items) - lost, lost

    def take_accepted(self, kind: str) -> tuple[int, int, list[str]]:
        """Take the items the server accepted out of what is held.

        Returns how many were delivered, how many the server then dropped (the
        drops reported so far, less those counted), and their Redis keys.
        """
        kept, kept_keys, accepted_keys = _without_dropped(
            self.items, self.keys, self.accepted
        )
        total = len(accepted_keys)  # only items this flush holds
        self.items, self.keys = kept, kept_keys
        self.accepted.clear()
        lost = min(total, max(0, self.drops.get(kind, 0) - self.counted))
        self.counted += lost
        self.delivered += total
        return total - lost, lost, accepted_keys

    def take_reported_drops(self) -> list[str]:
        """Take the reported poison out of what is held; return their keys."""
        kept, kept_keys, dropped_keys = _without_dropped(
            self.items, self.keys, self.dropped
        )
        self.items, self.keys = kept, kept_keys
        self.counted += len(self.dropped)
        self.dropped.clear()
        return dropped_keys


def _queued_counts(buffer: object) -> tuple[int, int]:
    """Events and metrics waiting in a real buffer; a stand-in buffer holds none."""
    if not isinstance(buffer, EventBuffer):
        return 0, 0
    return len(buffer.event_buffer), len(buffer.metric_buffer)


def _past_deadline(buffer: object) -> Callable[[], bool] | None:
    """The real buffer's local liveness deadline check; a stand-in has none."""
    return buffer.past_liveness_deadline if isinstance(buffer, EventBuffer) else None


class FlushTransport(Protocol):
    async def send_events(self, events: list[SecurityEvent]) -> bool: ...

    async def send_metrics(self, metrics: list[SecurityMetric]) -> bool: ...


class FlushMixin:
    config: AgentConfig
    logger: logging.Logger
    buffer: EventBuffer
    transport: FlushTransport
    events_sent: int
    metrics_sent: int
    events_failed: int
    metrics_failed: int
    _events_failure_streak: int
    _metrics_failure_streak: int
    _events_retry_after: float
    _metrics_retry_after: float
    _quota_refusal_streaks: dict[str, int]

    def _fire_error_hook(
        self, stage: str, exc: BaseException, context: dict[str, object]
    ) -> None:
        fire_error_hook(self.config.on_error, self.logger, stage, exc, context)

    def _retention_description(self, kind: str) -> str:
        """Describe where unsent items wait for retry, based on whether a Redis
        handler is attached to the buffer. Without Redis the items live only in
        the in-memory buffer, so claiming Redis retention would be misleading."""
        has_redis = getattr(self.buffer, "redis_handler", None) is not None
        memory_part = "requeued in memory"
        redis_part = " and retained in Redis" if has_redis else ""
        return f"{memory_part}{redis_part} ({kind})"

    def _events_retention_description(self) -> str:
        return self._retention_description("events")

    def _metrics_retention_description(self) -> str:
        return self._retention_description("metrics")

    async def flush_buffer(self) -> None:
        try:
            await self._flush_events()
            await self._flush_metrics()
        except Exception as e:
            self.logger.error(f"Error during buffer flush: {str(e)}")

    async def _flush_for_stop(self) -> None:
        """The last flush of stop(): one attempt per batch, bounded overall."""
        if isinstance(self.transport, TransportLifecycleMixin):
            self.transport.begin_shutdown()
        try:
            await asyncio.wait_for(self.flush_buffer(), self.config.stop_timeout)
        except asyncio.TimeoutError:
            self.logger.debug("stop(): the last flush hit its deadline")
        await self._account_unsent_at_stop()

    async def _account_unsent_at_stop(self) -> None:
        events, metrics = _queued_counts(self.buffer)
        if not events and not metrics:
            return
        if self.buffer.redis_handler is not None:
            self.logger.warning(
                f"stop(): {events} events and {metrics} metrics are still unsent; "
                f"they stay in Redis (instance {self.buffer.instance_id}) and the "
                f"next start of an agent on this Redis recovers them, until their TTL"
            )
            return
        self.events_failed += events
        self.metrics_failed += metrics
        self.logger.warning(
            f"stop(): {events} events and {metrics} metrics could not be sent "
            f"before the stop deadline and are lost"
        )

    async def _flush_events(self) -> None:
        if time.time() < self._events_retry_after:
            return

        events, event_keys = await self.buffer.flush_events_with_keys()
        if not events:
            return

        exc: BaseException | None = None
        held = _Held(events, event_keys)
        refused_before = _refused_for_quota(self.transport)

        async def settle() -> None:
            await self._settle_dropped_events(held)

        try:
            success = await self._send_events_reporting_drops(held, settle)
        except BaseException as caught:
            success = False
            exc = caught
        dropped_keys = self._take_settled_events(held)
        events, event_keys = held.items, held.keys

        if success:
            sent, lost = held.delivered_and_lost("events")
            self.events_sent += sent
            self.events_failed += lost
            self.logger.debug(f"Flushed {held.delivered + len(events)} events")
            if self._events_failure_streak:
                self.logger.warning(
                    f"Events flush recovered after "
                    f"{self._events_failure_streak} consecutive partial failure(s)"
                )
            self._events_failure_streak = 0
            self._quota_refusal_streaks["events"] = 0
            self._events_retry_after = 0.0
            # Last: a cancellation here has nothing left to skip but the delete.
            await self._confirm_event_keys_shielded(dropped_keys + event_keys)
            return

        await self._confirm_event_keys_shielded(dropped_keys)
        refused = _refused_for_quota(self.transport) > refused_before
        if self._quota_refusal_limit_reached("events", refused):
            await self._drop_events_refused_for_quota(events, event_keys)
        else:
            await self._requeue_and_confirm_events(events, event_keys)
        self._events_failure_streak += 1
        delay = calculate_backoff_delay(
            self._events_failure_streak - 1,
            base_delay=self.config.flush_interval,
            max_delay=_PARTIAL_FAILURE_MAX_BACKOFF_SECONDS,
        )
        self._events_retry_after = time.time() + delay
        if self._events_failure_streak == 1:
            self.logger.warning(
                f"Failed to send {len(events)} events; "
                f"{self._events_retention_description()} for retry; "
                f"backing off up to {delay:.0f}s between attempts"
            )
        if exc is not None:
            self.logger.error(f"Transport raised sending events: {str(exc)}")
            self._fire_error_hook("flush_events", exc, {"batch_size": len(events)})
            raise exc

    async def _flush_metrics(self) -> None:
        if time.time() < self._metrics_retry_after:
            return

        metrics, metric_keys = await self.buffer.flush_metrics_with_keys()
        if not metrics:
            return

        exc: BaseException | None = None
        held = _Held(metrics, metric_keys)
        refused_before = _refused_for_quota(self.transport)

        async def settle() -> None:
            await self._settle_dropped_metrics(held)

        try:
            success = await self._send_metrics_reporting_drops(held, settle)
        except BaseException as caught:
            success = False
            exc = caught
        dropped_keys = self._take_settled_metrics(held)
        metrics, metric_keys = held.items, held.keys

        if success:
            sent, lost = held.delivered_and_lost("metrics")
            self.metrics_sent += sent
            self.metrics_failed += lost
            self.logger.debug(f"Flushed {held.delivered + len(metrics)} metrics")
            if self._metrics_failure_streak:
                self.logger.warning(
                    f"Metrics flush recovered after "
                    f"{self._metrics_failure_streak} consecutive partial failure(s)"
                )
            self._metrics_failure_streak = 0
            self._quota_refusal_streaks["metrics"] = 0
            self._metrics_retry_after = 0.0
            # Last: a cancellation here has nothing left to skip but the delete.
            await self._confirm_metric_keys_shielded(dropped_keys + metric_keys)
            return

        await self._confirm_metric_keys_shielded(dropped_keys)
        refused = _refused_for_quota(self.transport) > refused_before
        if self._quota_refusal_limit_reached("metrics", refused):
            await self._drop_metrics_refused_for_quota(metrics, metric_keys)
        else:
            await self._requeue_and_confirm_metrics(metrics, metric_keys)
        self._metrics_failure_streak += 1
        delay = calculate_backoff_delay(
            self._metrics_failure_streak - 1,
            base_delay=self.config.flush_interval,
            max_delay=_PARTIAL_FAILURE_MAX_BACKOFF_SECONDS,
        )
        self._metrics_retry_after = time.time() + delay
        if self._metrics_failure_streak == 1:
            self.logger.warning(
                f"Failed to send {len(metrics)} metrics; "
                f"{self._metrics_retention_description()} for retry; "
                f"backing off up to {delay:.0f}s between attempts"
            )
        if exc is not None:
            self.logger.error(f"Transport raised sending metrics: {str(exc)}")
            self._fire_error_hook("flush_metrics", exc, {"batch_size": len(metrics)})
            raise exc

    async def _send_events_reporting_drops(
        self, held: _Held, settle: Callable[[], Awaitable[None]]
    ) -> bool:
        """Send what is held; the real transport fills `held.dropped` as it drops.

        A stand-in transport drops nothing.
        """
        if isinstance(self.transport, TransportSendMixin):
            token = FLUSH_DROPS.set(OwnedByTask(held.drops))
            accepted_token = FLUSH_ACCEPTED.set(OwnedByTask(held.accepted))
            deadline_token = FLUSH_PAST_DEADLINE.set(_past_deadline(self.buffer))
            try:
                return await self.transport._send_events_reporting_drops(
                    held.items, held.dropped, settle
                )
            finally:
                FLUSH_DROPS.reset(token)
                FLUSH_ACCEPTED.reset(accepted_token)
                FLUSH_PAST_DEADLINE.reset(deadline_token)
        return bool(await self.transport.send_events(held.items))

    async def _send_metrics_reporting_drops(
        self, held: _Held, settle: Callable[[], Awaitable[None]]
    ) -> bool:
        """Send what is held; the real transport fills `held.dropped` as it drops."""
        if isinstance(self.transport, TransportSendMixin):
            token = FLUSH_DROPS.set(OwnedByTask(held.drops))
            accepted_token = FLUSH_ACCEPTED.set(OwnedByTask(held.accepted))
            deadline_token = FLUSH_PAST_DEADLINE.set(_past_deadline(self.buffer))
            try:
                return await self.transport._send_metrics_reporting_drops(
                    held.items, held.dropped, settle
                )
            finally:
                FLUSH_DROPS.reset(token)
                FLUSH_ACCEPTED.reset(accepted_token)
                FLUSH_PAST_DEADLINE.reset(deadline_token)
        return bool(await self.transport.send_metrics(held.items))

    def _take_dropped_events(self, held: _Held) -> list[str]:
        """Count the events a send dropped for good, once, and take them out of
        what is held; return their Redis keys. Synchronous: no await can cancel
        it between the drop and its count."""
        self.events_failed += len(held.dropped)
        return held.take_reported_drops()

    def _take_settled_events(self, held: _Held) -> list[str]:
        """Count what a send dropped or had accepted, and return those keys."""
        keys = self._take_dropped_events(held)
        sent, lost, accepted_keys = held.take_accepted("events")
        self.events_sent += sent
        self.events_failed += lost
        return keys + accepted_keys

    async def _confirm_event_keys_shielded(self, keys: list[str]) -> None:
        """Delete keys; a cancellation cannot leave one behind."""
        if keys:
            await asyncio.shield(self.buffer.confirm_event_redis_keys(keys))

    async def _settle_dropped_events(self, held: _Held) -> None:
        """Count and delete the events a send dropped for good, once."""
        await self._confirm_event_keys_shielded(self._take_settled_events(held))

    def _take_dropped_metrics(self, held: _Held) -> list[str]:
        """Count the metrics a send dropped for good, once, and take them out of
        what is held; return their Redis keys. Synchronous: no await can cancel
        it between the drop and its count."""
        self.metrics_failed += len(held.dropped)
        return held.take_reported_drops()

    def _take_settled_metrics(self, held: _Held) -> list[str]:
        """Count what a send dropped or had accepted, and return those keys."""
        keys = self._take_dropped_metrics(held)
        sent, lost, accepted_keys = held.take_accepted("metrics")
        self.metrics_sent += sent
        self.metrics_failed += lost
        return keys + accepted_keys

    async def _confirm_metric_keys_shielded(self, keys: list[str]) -> None:
        """Delete keys; a cancellation cannot leave one behind."""
        if keys:
            await asyncio.shield(self.buffer.confirm_metric_redis_keys(keys))

    async def _settle_dropped_metrics(self, held: _Held) -> None:
        """Count and delete the metrics a send dropped for good, once."""
        await self._confirm_metric_keys_shielded(self._take_settled_metrics(held))

    def _quota_refusal_limit_reached(self, kind: str, refused: bool) -> bool:
        """Count consecutive flushes the server refused for quota.

        Past the agent's retry limit the batch is dropped instead of requeued:
        a project over its quota stays over it until the plan changes, so a
        requeue would re-send the same items on every flush and, once the
        buffer is full, evict newer ones to keep them.
        """
        if not refused:
            self._quota_refusal_streaks[kind] = 0
            return False
        self._quota_refusal_streaks[kind] += 1
        if self._quota_refusal_streaks[kind] <= self.config.retry_attempts:
            return False
        self._quota_refusal_streaks[kind] = 0
        return True

    async def _drop_events_refused_for_quota(
        self, events: list[SecurityEvent], event_keys: list[str]
    ) -> None:
        self.logger.warning(
            f"Dropping {len(events)} events: the server refused them for quota "
            f"{self.config.retry_attempts + 1} flushes in a row"
        )
        await self.buffer.confirm_event_redis_keys(event_keys)
        self.events_failed += len(events)

    async def _drop_metrics_refused_for_quota(
        self, metrics: list[SecurityMetric], metric_keys: list[str]
    ) -> None:
        self.logger.warning(
            f"Dropping {len(metrics)} metrics: the server refused them for quota "
            f"{self.config.retry_attempts + 1} flushes in a row"
        )
        await self.buffer.confirm_metric_redis_keys(metric_keys)
        self.metrics_failed += len(metrics)

    async def _requeue_and_confirm_events(
        self, events: list[SecurityEvent], event_keys: list[str]
    ) -> None:
        evicted_event_keys = await self.buffer.requeue_events_in_memory(
            events, event_keys
        )
        if evicted_event_keys:
            await self.buffer.confirm_event_redis_keys(evicted_event_keys)

    async def _requeue_and_confirm_metrics(
        self, metrics: list[SecurityMetric], metric_keys: list[str]
    ) -> None:
        evicted_metric_keys = await self.buffer.requeue_metrics_in_memory(
            metrics, metric_keys
        )
        if evicted_metric_keys:
            await self.buffer.confirm_metric_redis_keys(evicted_metric_keys)
