import asyncio
import logging
import uuid
from collections import deque
from collections.abc import Awaitable, Callable

from guard_agent._buffer_liveness import BufferLivenessMixin
from guard_agent._buffer_queue import BufferQueueMixin
from guard_agent._json_types import JsonValue
from guard_agent.models import AgentConfig, SecurityEvent, SecurityMetric
from guard_agent.protocols import BufferProtocol, RedisHandlerProtocol


class EventBuffer(BufferQueueMixin, BufferLivenessMixin, BufferProtocol):
    _DROP_LOG_INTERVAL = 100

    def __init__(
        self,
        config: AgentConfig,
        flush_callback: Callable[[], Awaitable[None]] | None = None,
    ):
        self.config = config
        self.logger = logging.getLogger(__name__)
        self._flush_callback = flush_callback

        self.event_buffer: deque[SecurityEvent] = deque(maxlen=config.buffer_size)
        self.metric_buffer: deque[SecurityMetric] = deque(maxlen=config.buffer_size)

        self.redis_handler: RedisHandlerProtocol | None = None
        self.instance_id = uuid.uuid4().hex[:16]
        self._liveness_task: asyncio.Task[None] | None = None
        self._lapsed = False
        self._liveness_ok_at: float | None = None
        self._sweep_task: asyncio.Task[None] | None = None
        self._rename_adoption = False
        self._unconfirmed: deque[tuple[str, str]] = deque(
            maxlen=10 * config.buffer_size
        )
        self._redis_down = False
        self._recovery_lock: asyncio.Lock | None = None

        self._flush_task: asyncio.Task[None] | None = None
        self._flush_semaphore: asyncio.Semaphore | None = None
        self._running = False
        self._inflight_flush_tasks: set[asyncio.Task[None]] = set()
        self._inflight_persist_tasks: set[asyncio.Task[None]] = set()
        self._persist_overflow_logged = False
        self._pending_event_persists: dict[int, bool] = {}
        self._pending_metric_persists: dict[int, bool] = {}

        self._event_redis_keys: dict[int, str] = {}
        self._metric_redis_keys: dict[int, str] = {}

        self._event_condition: asyncio.Condition | None = None
        self._metric_condition: asyncio.Condition | None = None

        self.events_buffered = 0
        self.metrics_buffered = 0
        self.events_flushed = 0
        self.metrics_flushed = 0
        self.events_dropped = 0
        self.metrics_dropped = 0
        self.redis_persist_failures = 0
        self.last_flush_time: float | None = None

    async def initialize_redis(self, redis_handler: RedisHandlerProtocol) -> None:
        await self.start_liveness(redis_handler)
        await self._choose_adoption_path(redis_handler)
        self.logger.info(
            f"Buffering to Redis as instance {self.instance_id}, alive while "
            f"agent_alive:{self.instance_id} is refreshed; the items of another "
            f"instance are adopted at start only when it has no liveness key, or "
            f"by recover_orphaned_instance() for a named one"
        )
        await self._adopt_dead_instances()

    def get_stats(self) -> dict[str, JsonValue]:
        """Get buffer statistics."""
        return {
            "events_buffered": self.events_buffered,
            "metrics_buffered": self.metrics_buffered,
            "events_flushed": self.events_flushed,
            "metrics_flushed": self.metrics_flushed,
            "events_dropped": self.events_dropped,
            "metrics_dropped": self.metrics_dropped,
            "current_event_buffer_size": len(self.event_buffer),
            "current_metric_buffer_size": len(self.metric_buffer),
            "redis_persist_failures": self.redis_persist_failures,
            "durability_degraded": (
                self.redis_handler is not None and self.redis_persist_failures > 0
            ),
            "last_flush_time": self.last_flush_time,
            "auto_flush_running": self._running,
        }
