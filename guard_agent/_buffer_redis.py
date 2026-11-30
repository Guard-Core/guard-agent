import asyncio
import contextvars
import inspect
import logging
import time
import uuid
from collections import deque
from collections.abc import ValuesView
from contextlib import AbstractAsyncContextManager
from typing import Protocol, cast

from guard_agent.exceptions import GuardAgentError
from guard_agent.models import SecurityEvent, SecurityMetric
from guard_agent.protocols import RedisHandlerProtocol
from guard_agent.utils import safe_json_deserialize, safe_json_serialize

_ALIVE_NAMESPACE = "agent_alive"
ADOPTED_NAMESPACE = "agent_adopted"
_MARKER_TTL_SECONDS = 3600
_OURS = "ours"
_PRESENT = "present"
_GONE = "gone"


class _RawClient(Protocol):
    """The two commands of the raw client the RENAME adoption uses."""

    async def rename(self, source: str, destination: str) -> object: ...

    async def exists(self, *names: str) -> object: ...


def _raw_client(
    redis_handler: RedisHandlerProtocol,
) -> AbstractAsyncContextManager[_RawClient]:
    """The raw client of a handler whose get_connection is a context manager."""
    return cast(
        "AbstractAsyncContextManager[_RawClient]", redis_handler.get_connection()
    )


_PERSISTING: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "guard_agent_redis_persisting", default=False
)


class BufferRedisMixin:
    logger: logging.Logger
    redis_handler: RedisHandlerProtocol | None
    event_buffer: "deque[SecurityEvent]"
    metric_buffer: "deque[SecurityMetric]"
    events_buffered: int
    metrics_buffered: int
    redis_persist_failures: int
    _event_redis_keys: dict[int, str]
    _metric_redis_keys: dict[int, str]
    _pending_event_persists: dict[int, bool]
    _pending_metric_persists: dict[int, bool]
    instance_id: str
    _rename_adoption: bool
    _unconfirmed: "deque[tuple[str, str]]"
    _redis_down: bool
    _lapsed: bool

    @property
    def _event_namespace(self) -> str:
        """Where this instance persists its events: no other instance shares it."""
        return f"agent_events:{self.instance_id}"

    @property
    def _metric_namespace(self) -> str:
        return f"agent_metrics:{self.instance_id}"

    def _note_redis_failure(self) -> None:
        """A persist or a confirm failed: until a re-claim reaches Redis the buffer
        holds persisted metrics and re-claims before it sends, instead of waiting
        for the local deadline to notice."""
        self._redis_down = True
        self._lapsed = True

    def _require_redis_handler(self) -> RedisHandlerProtocol:
        if self.redis_handler is None:
            raise GuardAgentError("Redis handler is not initialized")
        return self.redis_handler

    def _get_recovery_lock(self) -> asyncio.Lock:
        raise NotImplementedError

    def _get_event_condition(self) -> asyncio.Condition:
        raise NotImplementedError

    def _get_metric_condition(self) -> asyncio.Condition:
        raise NotImplementedError

    def _is_event_buffer_full(self) -> bool:
        raise NotImplementedError

    def _is_metric_buffer_full(self) -> bool:
        raise NotImplementedError

    def _forget_oldest_event_key(self) -> str | None:
        raise NotImplementedError

    def _forget_oldest_metric_key(self) -> str | None:
        raise NotImplementedError

    async def _persist_event_to_redis(self, event: SecurityEvent) -> str | None:
        """Persist event to Redis under a globally-unique key; return that key."""
        if not self.redis_handler:
            return None

        try:
            key = f"event_{time.time_ns()}_{uuid.uuid4().hex[:8]}"
            data = event.model_dump() if hasattr(event, "model_dump") else vars(event)
            serialized = await safe_json_serialize(data)
            await self.redis_handler.set_key(
                self._event_namespace,
                key,
                serialized,
                ttl=3600,
            )
            return key
        except Exception as e:
            self.redis_persist_failures += 1
            self._note_redis_failure()
            self.logger.warning(f"Failed to persist event to Redis: {str(e)}")
            return None

    async def _persist_metric_to_redis(self, metric: SecurityMetric) -> str | None:
        """Persist metric to Redis under a globally-unique key; return that key."""
        if not self.redis_handler:
            return None

        try:
            key = f"metric_{time.time_ns()}_{uuid.uuid4().hex[:8]}"
            if hasattr(metric, "model_dump"):
                data = metric.model_dump()
            else:
                data = vars(metric)
            serialized = await safe_json_serialize(data)
            await self.redis_handler.set_key(
                self._metric_namespace,
                key,
                serialized,
                ttl=3600,
            )
            return key
        except Exception as e:
            self.redis_persist_failures += 1
            self._note_redis_failure()
            self.logger.warning(f"Failed to persist metric to Redis: {str(e)}")
            return None

    async def _persist_and_track_event(self, event: SecurityEvent) -> None:
        """Persist an already-buffered event, outside the buffer lock.

        Skipped while a persist is in flight in this context, so a Redis
        failure that emits an event cannot recurse into Redis. If the event
        left the buffer meanwhile (flushed), the new key is deleted instead
        of tracked, so it neither orphans nor replays after a restart. An
        event already gone before the task starts is never written.
        """
        if not self._pending_event_persists.get(id(event)):
            self._pending_event_persists.pop(id(event), None)
            return
        token = _PERSISTING.set(True)
        try:
            key = await self._persist_event_to_redis(event)
        except Exception as e:
            self.logger.error(f"Failed to buffer event: {str(e)}")
            key = None
        finally:
            _PERSISTING.reset(token)
            still_buffered = self._pending_event_persists.pop(id(event), False)
        if key is None:
            return
        if still_buffered:
            self._event_redis_keys[id(event)] = key
        else:
            await self.confirm_event_redis_keys([key])

    async def _persist_and_track_metric(self, metric: SecurityMetric) -> None:
        """Metric twin of _persist_and_track_event."""
        if not self._pending_metric_persists.get(id(metric)):
            self._pending_metric_persists.pop(id(metric), None)
            return
        token = _PERSISTING.set(True)
        try:
            key = await self._persist_metric_to_redis(metric)
        except Exception as e:
            self.logger.error(f"Failed to buffer metric: {str(e)}")
            key = None
        finally:
            _PERSISTING.reset(token)
            still_buffered = self._pending_metric_persists.pop(id(metric), False)
        if key is None:
            return
        if still_buffered:
            self._metric_redis_keys[id(metric)] = key
        else:
            await self.confirm_metric_redis_keys([key])

    async def list_persisted_instances(self) -> dict[str, dict[str, int]]:
        """Count the persisted items of every OTHER buffer instance on this Redis.

        Returns ``{instance_id: {"events": n, "metrics": m}}``. Nothing is loaded
        or changed. A live worker is listed too: only the operator knows which
        instance is dead, so the choice to recover one stays explicit.
        """
        redis_handler = self._require_redis_handler()
        found: dict[str, dict[str, int]] = {}
        for kind, namespace in (
            ("events", "agent_events"),
            ("metrics", "agent_metrics"),
        ):
            for key in await redis_handler.keys(f"{namespace}:*") or []:
                instance_id = key.split(":")[-2]
                if instance_id == self.instance_id or instance_id == namespace:
                    continue
                counts = found.setdefault(instance_id, {"events": 0, "metrics": 0})
                counts[kind] += 1
        return found

    async def recover_orphaned_instance(self, instance_id: str) -> tuple[int, int]:
        """Adopt the persisted events and metrics of another buffer instance.

        The start of every buffer calls this for each instance with no liveness
        key; call it yourself to adopt an instance you know is dead. Before it
        moves anything it writes ``agent_adopted:<instance_id>`` with its own id,
        so that instance's owner can tell an item another instance took from one
        Redis lost. Each item
        is moved: written under this instance, then claimed by deleting it from
        the source, and only the instance whose delete removed it keeps it, so
        two adopters never both send an item. Returns the adopted
        ``(events, metrics)`` counts; this instance's own id adopts nothing.
        """
        return await self._recover_instance(instance_id, require_dead=False)

    async def _recover_instance(
        self, instance_id: str, require_dead: bool
    ) -> tuple[int, int]:
        if not self.redis_handler or instance_id == self.instance_id:
            return 0, 0

        adopted = (0, 0)
        try:
            adopted = await self._move_instance(instance_id, require_dead)
        except Exception as e:
            self.logger.warning(f"Failed to load from Redis: {str(e)}")
        if any(adopted):
            loaded_events = f"Loaded {adopted[0]} events"
            loaded_metrics = f"Loaded {adopted[1]} metrics"
            self.logger.info(
                f"{loaded_events} and {loaded_metrics} from Redis "
                f"(instance {instance_id})"
            )
        return adopted

    async def _move_instance(
        self, instance_id: str, require_dead: bool
    ) -> tuple[int, int]:
        """Write the adoption marker, list the instance's keys, and (when it must
        be dead) read its liveness key again before the first move: an owner that
        came back in between keeps its items and the marker is deleted."""
        redis_handler = self._require_redis_handler()
        previous = await redis_handler.get_key(ADOPTED_NAMESPACE, instance_id)
        written = await redis_handler.set_key(
            ADOPTED_NAMESPACE,
            instance_id,
            self.instance_id,
            ttl=_MARKER_TTL_SECONDS,
        )
        if written is False or (
            written is None
            and await redis_handler.get_key(ADOPTED_NAMESPACE, instance_id)
            != self.instance_id
        ):
            self.logger.warning(
                f"Skipping the adoption of instance {instance_id}: its adoption "
                f"marker could not be written"
            )
            return 0, 0
        event_keys = await redis_handler.keys(f"agent_events:{instance_id}:*") or []
        metric_keys = await redis_handler.keys(f"agent_metrics:{instance_id}:*") or []
        revived = require_dead and (
            await redis_handler.get_key(_ALIVE_NAMESPACE, instance_id) is not None
        )
        if revived or not (event_keys or metric_keys):
            await self._abandon_marker(instance_id, previous)
            return 0, 0
        return (
            await self._adopt_events_from_instance(instance_id, event_keys),
            await self._adopt_metrics_from_instance(instance_id, metric_keys),
        )

    async def _abandon_marker(self, instance_id: str, previous: str | None) -> None:
        """Take back this instance's own marker after it moved nothing. A marker
        that holds another adopter's id is that adopter's, who may have moved the
        keys; when this instance overwrote one, it puts that one back."""
        redis_handler = self._require_redis_handler()
        if await redis_handler.get_key(ADOPTED_NAMESPACE, instance_id) != (
            self.instance_id
        ):
            return
        if previous is None:
            await redis_handler.delete(ADOPTED_NAMESPACE, instance_id)
        else:
            await redis_handler.set_key(
                ADOPTED_NAMESPACE, instance_id, previous, ttl=_MARKER_TTL_SECONDS
            )

    async def _claim_outcome(self, namespace: str, short_key: str) -> str:
        """Win the right to hold the item at ``namespace:short_key``.

        The delete is the claim: it returns 1 for exactly one caller (OURS). On
        0, None or an exception the key is read again: still there is PRESENT
        (not ours); gone after a 0 is GONE (another instance took it, or it
        expired); gone after None or an exception is OURS, since this delete may
        have run.
        """
        redis_handler = self._require_redis_handler()
        removed: int | None
        try:
            removed = await redis_handler.delete(namespace, short_key)
        except Exception as e:
            self.logger.warning(f"Failed to claim Redis key {short_key}: {e}")
            removed = None
        if removed:
            return _OURS
        if await redis_handler.get_key(namespace, short_key) is not None:
            return _PRESENT
        return _OURS if removed is None else _GONE

    async def _choose_adoption_path(self, redis_handler: RedisHandlerProtocol) -> None:
        """Adopt by one atomic RENAME when the handler yields a raw client that has
        one, else by the delete claim; decided once, at initialize."""
        get_connection = getattr(redis_handler, "get_connection", None)
        self._rename_adoption = False
        if get_connection is None or inspect.iscoroutinefunction(get_connection):
            return
        try:
            async with get_connection() as client:
                self._rename_adoption = callable(getattr(client, "rename", None))
        except (TypeError, AttributeError) as e:
            self.logger.debug(f"Adopting by delete claim, no raw client: {e}")
        except Exception as e:
            self.logger.warning(f"Adopting by delete claim, no raw client: {e}")

    async def _adopt_by_rename(
        self, key: str, source_namespace: str, own_namespace: str, short_key: str
    ) -> bool | None:
        """Move the source key to this instance with one RENAME; True when ours.

        RENAME is atomic, so exactly one adopter finds the key; the others get
        "no such key". It keeps the key's remaining TTL, so an item stays
        recoverable for one hour from its first persist, whoever holds it. When
        the RENAME raises or answers nothing usable, EXISTS on the destination
        decides, as only this instance writes it. None: Redis Cluster refused the
        two keys (CROSSSLOT), so the delete claim takes over for good.
        """
        redis_handler = self._require_redis_handler()
        tail = f"{source_namespace}:{short_key}"
        destination = f"{key[: len(key) - len(tail)]}{own_namespace}:{short_key}"
        try:
            async with _raw_client(redis_handler) as client:
                if await client.rename(key, destination):
                    return True
        except Exception as e:
            failure = str(e).lower()
            if "no such key" in failure:
                self.logger.debug(f"Lost the adoption race for Redis key {key}")
                return False
            if "crossslot" in failure:
                self._rename_adoption = False
                return None
            self.logger.warning(f"Failed to rename Redis key {key}: {e}")
        async with _raw_client(redis_handler) as client:
            return bool(await client.exists(destination))

    async def _adopt_by_copy(
        self,
        source_namespace: str,
        own_namespace: str,
        short_key: str,
        data: str,
    ) -> bool:
        """Write ``data`` under this instance, then claim the source by deleting it.

        The delete claim cannot close two things for a custom backend or a
        Redis Cluster: two processes splitting one item's copy and source at
        once, and a delete whose answer was lost while another adopter's ran.
        """
        redis_handler = self._require_redis_handler()
        await redis_handler.set_key(own_namespace, short_key, data, ttl=3600)
        if await self._claim_outcome(source_namespace, short_key) == _OURS:
            return True
        await redis_handler.delete(own_namespace, short_key)
        return False

    async def _move_item(
        self,
        key: str,
        source_namespace: str,
        own_namespace: str,
        data: str,
        tracked: ValuesView[str],
    ) -> bool:
        """Make the item at ``key`` this instance's; True when it is ours now.

        An item this instance already holds (an older copy and its source) is
        never held twice: the source is deleted and skipped.
        """
        short_key = key.split(":")[-1]
        if short_key in tracked:
            await self._require_redis_handler().delete(source_namespace, short_key)
            return False
        if self._rename_adoption:
            renamed = await self._adopt_by_rename(
                key, source_namespace, own_namespace, short_key
            )
            if renamed is not None:
                return renamed
        return await self._adopt_by_copy(
            source_namespace, own_namespace, short_key, data
        )

    async def _adopt_events_from_instance(
        self, instance_id: str, keys: list[str]
    ) -> int:
        self._require_redis_handler()
        source = f"agent_events:{instance_id}"
        adopted = 0
        for key in keys:
            adopted += await self._load_one_event_from_redis(key, source)
        return adopted

    async def _load_one_event_from_redis(self, key: str, source_namespace: str) -> int:
        """Move a single event of ``source_namespace`` into this instance.

        Returns 1 when this instance now holds it. If the buffer is already at
        capacity, the oldest item's key is forgotten and deleted first so the
        deque's own maxlen eviction never orphans a still-tracked Redis record.
        """
        redis_handler = self._require_redis_handler()
        try:
            short_key = key.split(":")[-1]
            event_data = await redis_handler.get_key(source_namespace, short_key)
            if not event_data:
                self.logger.debug(
                    f"Failed to load event from Redis key {key}: No data found for key"
                )
                return 0
            event_dict = await safe_json_deserialize(event_data)
            if not event_dict:
                return 0
            event = SecurityEvent.model_validate(event_dict)
            async with self._get_recovery_lock():
                if not await self._move_item(
                    key,
                    source_namespace,
                    self._event_namespace,
                    event_data,
                    self._event_redis_keys.values(),
                ):
                    return 0
                async with self._get_event_condition():
                    if self._is_event_buffer_full():
                        await self.confirm_event_redis_keys(
                            [self._forget_oldest_event_key() or ""]
                        )
                    self.event_buffer.append(event)
                    self.events_buffered += 1
                    self._event_redis_keys[id(event)] = short_key
            return 1
        except Exception as e:
            self.logger.warning(f"Failed to load event from Redis key {key}: {e}")
            return 0

    async def _adopt_metrics_from_instance(
        self, instance_id: str, keys: list[str]
    ) -> int:
        self._require_redis_handler()
        source = f"agent_metrics:{instance_id}"
        adopted = 0
        for key in keys:
            adopted += await self._load_one_metric_from_redis(key, source)
        return adopted

    async def _load_one_metric_from_redis(self, key: str, source_namespace: str) -> int:
        """Metric twin of _load_one_event_from_redis."""
        redis_handler = self._require_redis_handler()
        try:
            short_key = key.split(":")[-1]
            metric_data = await redis_handler.get_key(source_namespace, short_key)
            if not metric_data:
                self.logger.debug(
                    f"Failed to load metric from Redis key {key}: No data found for key"
                )
                return 0
            metric_dict = await safe_json_deserialize(metric_data)
            if not metric_dict:
                return 0
            metric = SecurityMetric.model_validate(metric_dict)
            async with self._get_recovery_lock():
                if not await self._move_item(
                    key,
                    source_namespace,
                    self._metric_namespace,
                    metric_data,
                    self._metric_redis_keys.values(),
                ):
                    return 0
                async with self._get_metric_condition():
                    if self._is_metric_buffer_full():
                        await self.confirm_metric_redis_keys(
                            [self._forget_oldest_metric_key() or ""]
                        )
                    self.metric_buffer.append(metric)
                    self.metrics_buffered += 1
                    self._metric_redis_keys[id(metric)] = short_key
            return 1
        except Exception as e:
            self.logger.warning(f"Failed to load metric from Redis key {key}: {e}")
            return 0

    async def _delete_matching_redis_keys(
        self, namespace: str, pattern: str, limit: int | None = None
    ) -> None:
        redis_handler = self._require_redis_handler()
        keys = await redis_handler.keys(pattern) or []
        if limit is not None:
            keys = sorted(keys)[:limit]
        for key in keys:
            key_name = key.split(":")[-1]
            await redis_handler.delete(namespace, key_name)

    async def _clear_events_from_redis(self, count: int) -> None:
        """Clear flushed events from Redis."""
        if not self.redis_handler:
            return

        try:
            await self._delete_matching_redis_keys(
                self._event_namespace, f"{self._event_namespace}:*", count
            )
        except Exception as e:
            self.logger.warning(f"Failed to clear events from Redis: {str(e)}")

    async def _clear_metrics_from_redis(self, count: int) -> None:
        """Clear flushed metrics from Redis."""
        if not self.redis_handler:
            return

        try:
            await self._delete_matching_redis_keys(
                self._metric_namespace, f"{self._metric_namespace}:*", count
            )
        except Exception as e:
            self.logger.warning(f"Failed to clear metrics from Redis: {str(e)}")

    async def _clear_redis_buffers(self) -> None:
        """Clear all Redis buffers."""
        if not self.redis_handler:
            return

        try:
            await self._delete_matching_redis_keys(
                self._event_namespace, f"{self._event_namespace}:*"
            )
            await self._delete_matching_redis_keys(
                self._metric_namespace, f"{self._metric_namespace}:*"
            )
            self.logger.info("Cleared all Redis buffers")
        except Exception as e:
            self.logger.warning(f"Failed to clear Redis buffers: {str(e)}")

    async def confirm_event_redis_keys(self, keys: list[str]) -> None:
        """Delete the given event keys from Redis after the transport confirms."""
        if not self.redis_handler:
            return
        for key in keys:
            if not key:
                continue
            try:
                await self.redis_handler.delete(self._event_namespace, key)
            except Exception as e:
                self._unconfirmed.append((self._event_namespace, key))
                self._note_redis_failure()
                self.logger.warning(f"Failed to delete confirmed event key {key}: {e}")

    async def confirm_metric_redis_keys(self, keys: list[str]) -> None:
        """Delete the given metric keys from Redis after the transport confirms."""
        if not self.redis_handler:
            return
        for key in keys:
            if not key:
                continue
            try:
                await self.redis_handler.delete(self._metric_namespace, key)
            except Exception as e:
                self._unconfirmed.append((self._metric_namespace, key))
                self._note_redis_failure()
                self.logger.warning(f"Failed to delete confirmed metric key {key}: {e}")

    async def _delete_unconfirmed(self) -> None:
        """Delete the keys of items already sent whose confirm failed (Redis was
        unreachable), so a later adopter does not send them again. Stops at the
        first failure and leaves the rest for the next time Redis answers."""
        redis_handler = self._require_redis_handler()
        while self._unconfirmed:
            namespace, key = self._unconfirmed[0]
            await redis_handler.delete(namespace, key)
            self._unconfirmed.popleft()
