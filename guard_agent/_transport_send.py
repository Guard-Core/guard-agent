import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import TypeVar

from guard_agent._json_types import JsonValue
from guard_agent._transport_dispatch import (
    FLUSH_PAST_DEADLINE,
    NOTHING_POSTED,
    ETaggedResponse,
    NotModifiedResponse,
    TransportDispatchMixin,
)
from guard_agent._version import __version__ as _AGENT_VERSION
from guard_agent.encryption import EncryptionError
from guard_agent.exceptions import (
    AuthenticationRejectedError,
    PayloadTooLargeError,
    PermanentClientError,
)
from guard_agent.models import (
    AgentConfig,
    AgentStatus,
    DynamicRules,
    EventBatch,
    SecurityEvent,
    SecurityMetric,
)
from guard_agent.utils import (
    RateLimitedError,
    RateLimiter,
    SerializationError,
    calculate_backoff_delay,
    generate_batch_id,
    get_current_timestamp,
)

_MAX_RETRY_AFTER_SECONDS = 300.0
_Settle = Callable[[], Awaitable[None]]
_Send = Callable[[list, list, _Settle | None], Awaitable[bool]]
_ENCRYPTION_ERROR_LOG_WINDOW_SECONDS = 300.0
_T = TypeVar("_T")


def _is_a_rule_set(body: Mapping[str, JsonValue]) -> bool:
    """A rules body names its rule and version; an error shape names neither."""
    return isinstance(body.get("rule_id"), str) and isinstance(body.get("version"), int)


class TransportSendMixin(TransportDispatchMixin):
    config: AgentConfig
    logger: logging.Logger
    _held_rules: DynamicRules | None
    _held_rules_etag: str | None
    batches_refused_for_quota: int = 0
    _encryption_config_reported: bool = False

    async def send_events(self, events: list[SecurityEvent]) -> bool:
        """Send security events to the SaaS platform; `events` is never changed.

        Returns True when the batch was durably accepted OR intentionally
        dropped because it is permanently un-sendable (non-retryable 4xx);
        the caller deletes Redis keys and does not requeue in both cases.
        Returns False only on transient failure, so the caller requeues and
        retains the Redis keys for retry.
        """
        return await self._send_events_trimming(list(events), [], None)

    async def _send_events_reporting_drops(
        self,
        events: list[SecurityEvent],
        dropped: list[SecurityEvent],
        settle: _Settle | None,
    ) -> bool:
        """The flush's send: `events` is never changed; each event dropped for
        good is appended to `dropped` at the moment it is dropped, and `settle`
        is awaited whenever drops are known before the network send."""
        return await self._send_events_trimming(list(events), dropped, settle)

    async def _send_events_trimming(
        self,
        events: list[SecurityEvent],
        dropped: list[SecurityEvent],
        settle: _Settle | None,
    ) -> bool:
        """The send; `events` is a working list that loses the items it drops."""
        if not events:
            return True

        try:
            batch = EventBatch(
                project_id=self.config.project_id or "default",
                events=events,
                batch_id=generate_batch_id(),
                created_at=get_current_timestamp(),
                agent_version=_AGENT_VERSION,
                guard_version=self.config.guard_version,
                guard_core_version=self.config.guard_core_version,
            )

            sent = await self._send_batch(
                "/api/v1/events", batch, "events", events, dropped, settle
            )
            if sent:
                self._note_accepted(events)
            return sent

        except PayloadTooLargeError as e:
            return await self._split_or_drop_on_payload_too_large(
                events, e, "events", self._send_events_trimming, dropped, settle
            )
        except PermanentClientError as e:
            self._drop_permanent_rejection(events, e, "events", dropped)
            return True
        except Exception as e:
            self.logger.error(f"Failed to send events: {str(e)}")
            self.requests_failed += 1
            return False

    async def send_metrics(self, metrics: list[SecurityMetric]) -> bool:
        """Send metrics to the SaaS platform; `metrics` is never changed."""
        return await self._send_metrics_trimming(list(metrics), [], None)

    async def _send_metrics_reporting_drops(
        self,
        metrics: list[SecurityMetric],
        dropped: list[SecurityMetric],
        settle: _Settle | None,
    ) -> bool:
        """The flush's send, as `_send_events_reporting_drops` for metrics."""
        return await self._send_metrics_trimming(list(metrics), dropped, settle)

    async def _send_metrics_trimming(
        self,
        metrics: list[SecurityMetric],
        dropped: list[SecurityMetric],
        settle: _Settle | None,
    ) -> bool:
        """The send; `metrics` is a working list that loses the items it drops."""
        if not metrics:
            return True

        try:
            batch = EventBatch(
                project_id=self.config.project_id or "default",
                metrics=metrics,
                batch_id=generate_batch_id(),
                created_at=get_current_timestamp(),
                agent_version=_AGENT_VERSION,
                guard_version=self.config.guard_version,
                guard_core_version=self.config.guard_core_version,
            )

            sent = await self._send_batch(
                "/api/v1/metrics", batch, "metrics", metrics, dropped, settle
            )
            if sent:
                self._note_accepted(metrics)
            return sent

        except PayloadTooLargeError as e:
            return await self._split_or_drop_on_payload_too_large(
                metrics, e, "metrics", self._send_metrics_trimming, dropped, settle
            )
        except PermanentClientError as e:
            self._drop_permanent_rejection(metrics, e, "metrics", dropped)
            return True
        except Exception as e:
            self.logger.error(f"Failed to send metrics: {str(e)}")
            self.requests_failed += 1
            return False

    def _dump_batch(
        self, batch: EventBatch, data_type: str, items: list, dropped: list
    ) -> dict:
        """The batch as a dict; an item whose own dump raises is dropped first.

        `items` is the working list: the dropped items leave it and join
        `dropped`. A failure that no single item explains is raised as before.
        """
        try:
            return batch.model_dump()
        except Exception:
            good = self._without_unserializable_items(items, data_type)
            if len(good) == len(items):
                raise
            kept = {id(i) for i in good}
            dropped.extend(i for i in items if id(i) not in kept)
            items[:] = good
            return batch.model_copy(update={data_type: good}).model_dump()

    async def _send_batch(
        self,
        endpoint: str,
        batch: EventBatch,
        data_type: str,
        items: list,
        dropped: list,
        settle: _Settle | None,
    ) -> bool:
        """Send a batch; whatever the outcome, `items` keeps only the undropped
        and every item dropped on the way is in `dropped`."""
        data = self._dump_batch(batch, data_type, items, dropped)
        if dropped and settle:
            await settle()
        if not items:
            return True
        pairs = list(zip(items, data[data_type], strict=True))
        reported: set[int] = set()

        def note_drops() -> None:
            alive = {id(d) for d in data[data_type]}
            gone = [i for i, d in pairs if id(d) not in alive and id(i) not in reported]
            reported.update(id(i) for i in gone)
            dropped.extend(gone)
            items[:] = [i for i, d in pairs if id(d) in alive]

        async def report_drops() -> None:
            note_drops()
            if settle:
                await settle()

        try:
            return await self._send_with_retry(
                endpoint, data, data_type, on_drop=report_drops
            )
        finally:
            note_drops()

    async def _split_or_drop_on_payload_too_large(
        self,
        items: list,
        error: PayloadTooLargeError,
        data_type: str,
        send_half: _Send,
        dropped: list,
        settle: _Settle | None,
    ) -> bool:
        if len(items) <= 1:
            self.logger.warning(
                f"Dropping {data_type} batch of {len(items)} item; "
                f"payload exceeds size cap even as a single item: {error.detail}"
            )
            self.requests_failed += 1
            self._count_dropped_for_good(len(items), data_type)
            dropped.extend(items)
            self._fire_error_hook(
                "transport_send",
                error,
                {"data_type": data_type, "item_count": len(items)},
            )
            return True
        midpoint = len(items) // 2
        left = await send_half(items[:midpoint], dropped, settle)
        if settle:
            await settle()
        right = await send_half(items[midpoint:], dropped, settle)
        return left and right

    def _drop_permanent_rejection(
        self, items: list, error: PermanentClientError, data_type: str, dropped: list
    ) -> None:
        stage = "transport_send"
        if isinstance(error, AuthenticationRejectedError):
            stage = "transport_auth_rejected"
        else:
            self.logger.warning(
                f"Dropping {data_type} batch of {len(items)} item(s); "
                f"permanently rejected ({error.status_code}): {error.detail}"
            )
        self.requests_failed += 1
        self._count_dropped_for_good(len(items), data_type)
        dropped.extend(items)
        self._fire_error_hook(
            stage,
            error,
            {"data_type": data_type, "item_count": len(items)},
        )

    async def fetch_dynamic_rules(self) -> DynamicRules | None:
        """Fetch dynamic rules from the SaaS platform."""
        try:
            response_data = await self._get_with_retry(
                "/api/v1/rules", **self._conditional_rules_request()
            )

            if isinstance(response_data, NotModifiedResponse):
                return self._held_rules_after_not_modified()

            if response_data:
                if not _is_a_rule_set(response_data):
                    self.logger.warning(
                        "Ignoring a rules response that is not a rule set "
                        "(no rule_id and version)"
                    )
                    return None
                rules = DynamicRules(**response_data)
                self._held_rules = rules
                self._held_rules_etag = (
                    response_data.etag
                    if isinstance(response_data, ETaggedResponse)
                    else None
                )
                return rules

            return None

        except Exception as e:
            self.logger.error(f"Failed to fetch dynamic rules: {str(e)}")
            return None

    def _conditional_rules_request(self) -> dict[str, dict[str, str]]:
        """Headers and params naming the rule set held, empty before the first 200.

        The rule id and version travel together because synthetic rule sets
        reuse versions; the ETag is sent only when the last 200 carried one.
        """
        held = self._held_rules
        if held is None:
            return {}
        request: dict[str, dict[str, str]] = {
            "params": {
                "last_rule_id": held.rule_id,
                "last_rule_version": str(held.version),
            }
        }
        if self._held_rules_etag:
            request["headers"] = {"If-None-Match": self._held_rules_etag}
        return request

    def _held_rules_after_not_modified(self) -> DynamicRules | None:
        if self._held_rules is None:
            self.logger.warning("Rules GET answered 304 but no rules are held")
        return self._held_rules

    async def send_status(self, status: AgentStatus) -> bool:
        """Send agent status/health information."""
        try:
            return await self._send_with_retry(
                "/api/v1/status",
                status.model_dump(),
                "status",
                self.status_rate_limiter,
            )

        except Exception as e:
            self.logger.error(f"Failed to send status: {str(e)}")
            return False

    def _evaluate_send_result(
        self, result: dict[str, JsonValue] | bool, data_type: str
    ) -> bool | None:
        """Return True (accepted), False (partial failure), or None (retry)."""
        if result is NOTHING_POSTED:
            return True
        if isinstance(result, dict):
            self._account_server_verdict(result)
        if isinstance(result, dict) and (
            result.get("success") is False or result.get("errors")
        ):
            self.logger.warning(
                f"Server acknowledged {data_type} batch with partial failure: "
                f"success={result.get('success')!r} errors={result.get('errors')!r}"
            )
            self.requests_failed += 1
            return False
        if result or isinstance(result, dict):
            self.requests_sent += 1
            self.logger.debug(f"Successfully sent {data_type} batch")
            return True
        self.requests_failed += 1
        return None

    def _account_server_verdict(self, result: Mapping[str, JsonValue]) -> None:
        """Count what the server answered besides accepted or failed.

        Events it dropped for a timestamp outside its window come back inside a
        success answer: they are lost, so they count like any other drop.
        A batch it refused because the project is over its quota is counted so
        the flush can stop re-sending it.
        """
        dropped = result.get("events_dropped_invalid_timestamp")
        if isinstance(dropped, int) and not isinstance(dropped, bool) and dropped > 0:
            self.logger.warning(
                f"Server dropped {dropped} event(s) with a timestamp outside its "
                f"accepted window; they are lost"
            )
            self._count_dropped_for_good(dropped, "events")
        if result.get("quota_exceeded") is True:
            self.batches_refused_for_quota += 1

    def _post_retry_attempts(self) -> int:
        return 0 if self.shutting_down else self.config.retry_attempts

    async def _sleep_or_record_giveup(self, attempt: int, delay: float) -> bool:
        """Sleep to retry (return True) or record a final failure (return False)."""
        if attempt < self._post_retry_attempts():
            await asyncio.sleep(delay)
            return True
        self.requests_failed += 1
        return False

    async def _send_with_retry(
        self,
        endpoint: str,
        data: Mapping[str, object],
        data_type: str,
        limiter: RateLimiter | None = None,
        on_drop: _Settle | None = None,
    ) -> bool:
        """Send data with retry logic and circuit breaker.

        `on_drop` is awaited right after poison items leave `data`, before
        the batch is posted.
        """
        limiter = limiter or self.rate_limiter
        try:
            prepared = await self._prepare_encrypted_post(endpoint, data)
        except SerializationError as e:
            return await self._send_after_unserializable(
                endpoint, data, data_type, limiter, e, on_drop
            )
        except EncryptionError as e:
            self._abort_failed_preparation(endpoint, data_type, e)
            return False
        if prepared is not None:
            # The encrypted body is kept for this batch only and dropped when
            # the batch is accepted or given up, so every retry resends the
            # identical ciphertext.
            self._prepared_encrypted_posts[id(data)] = prepared
        try:
            for attempt in range(self._post_retry_attempts() + 1):
                past_deadline = FLUSH_PAST_DEADLINE.get()
                if attempt and past_deadline is not None and past_deadline():
                    return False
                outcome = await self._attempt_send_once(
                    endpoint, data, data_type, limiter, attempt
                )
                if outcome is not None:
                    return outcome
        finally:
            self._prepared_encrypted_posts.pop(id(data), None)

        return False

    async def _send_after_unserializable(
        self,
        endpoint: str,
        data: Mapping[str, object],
        data_type: str,
        limiter: RateLimiter,
        error: SerializationError,
        on_drop: _Settle | None,
    ) -> bool:
        """Drop the poison events and send the rest, or drop the whole batch."""
        if self._drop_unserializable_items_in_place(data):
            if on_drop:
                await on_drop()
            if not (data.get("events") or data.get("metrics")):
                return True
            return await self._send_with_retry(
                endpoint, data, data_type, limiter, on_drop
            )
        # No single event is to blame (the envelope itself failed), so the
        # whole batch is dropped.
        events = data.get("events")
        metrics = data.get("metrics")
        total = (len(events) if isinstance(events, list) else 0) + (
            len(metrics) if isinstance(metrics, list) else 0
        )
        self._drop_unserializable_batch(endpoint, data_type, error, total)
        if isinstance(data, dict):
            data.update({"events": [], "metrics": []})
        return True

    def _abort_failed_preparation(
        self, endpoint: str, data_type: str, error: Exception
    ) -> None:
        """Log, count and hook a batch whose encrypted body could not be built.

        A missing encryptor is a configuration error: it fails every batch the
        same way, so it is logged once per run. Any other encryption failure is
        a property of this batch, logged once per window. The batch stays
        requeued in both cases: the events themselves are valid telemetry, and
        with Redis attached they survive a fix-and-restart until the TTL, while
        without Redis the buffer's maxlen bounds what is kept.
        """
        self.requests_failed += 1
        if self._encryptor is None:
            if self._encryption_config_reported:
                return
            self._encryption_config_reported = True
            note = "configuration error, logged once per run"
        else:
            last = self._encryption_error_logged_at.get("encryption")
            now = time.monotonic()
            if last is not None and now - last < _ENCRYPTION_ERROR_LOG_WINDOW_SECONDS:
                return
            self._encryption_error_logged_at["encryption"] = now
            note = f"logged once per {_ENCRYPTION_ERROR_LOG_WINDOW_SECONDS:.0f}s"
        self.logger.error(
            f"Aborting encrypted POST to {endpoint}; "
            f"payload preparation failed and batch retained: {error}"
            f" ({note})"
        )
        self._fire_error_hook(
            "encryption",
            error,
            {"endpoint": endpoint, "data_type": data_type},
        )

    def _drop_unserializable_batch(
        self, endpoint: str, data_type: str, error: SerializationError, total: int
    ) -> None:
        """Warning, counter and hook for a batch dropped as unserializable."""
        self.requests_failed += 1
        self._count_dropped_for_good(total, data_type)
        self.logger.warning(
            f"Dropping {data_type} batch of {total} item(s); the payload "
            f"cannot be serialized: {error}"
        )
        self._fire_error_hook(
            "encryption",
            error,
            {"endpoint": endpoint, "data_type": data_type, "item_count": total},
        )

    async def _attempt_send_once(
        self,
        endpoint: str,
        data: Mapping[str, object],
        data_type: str,
        limiter: RateLimiter,
        attempt: int,
    ) -> bool | None:
        """One POST attempt: True accepted, False partial failure, None retry."""
        try:
            if not await limiter.acquire():
                retry_after = limiter.get_retry_after()
                self.logger.warning(f"Rate limit exceeded, waiting {retry_after:.1f}s")
                if not self.shutting_down:
                    await asyncio.sleep(retry_after)
                return None

            result = await self.circuit_breaker.call(
                self._make_request, "POST", endpoint, data
            )

            outcome = self._evaluate_send_result(result, data_type)
            if outcome is not None:
                return outcome

        except RateLimitedError as e:
            delay = min(e.retry_after_seconds, _MAX_RETRY_AFTER_SECONDS)
            self.logger.warning(
                f"Server rate-limited {data_type}; sleeping {delay:.1f}s "
                f"per Retry-After"
            )
            await self._sleep_or_record_giveup(attempt, delay)
        except PermanentClientError:
            raise
        except Exception as e:
            self.logger.warning(
                f"Attempt {attempt + 1} failed for {data_type}: {str(e)}"
            )

            delay = calculate_backoff_delay(attempt, self.config.backoff_factor)
            if not await self._sleep_or_record_giveup(attempt, delay):
                self.logger.error(f"All retry attempts failed for {data_type}")
                self._fire_error_hook(
                    "transport_send",
                    e,
                    {"endpoint": endpoint, "data_type": data_type},
                )

        return None

    async def _back_off_after_rate_limited_get(
        self, error: RateLimitedError, endpoint: str, attempt: int
    ) -> None:
        delay = min(error.retry_after_seconds, _MAX_RETRY_AFTER_SECONDS)
        self.logger.warning(
            f"Server rate-limited GET {endpoint}; sleeping {delay:.1f}s per Retry-After"
        )
        if attempt < self.config.retry_attempts:
            await asyncio.sleep(delay)
        else:
            self.requests_failed += 1

    async def _back_off_after_failed_get(
        self, error: Exception, endpoint: str, attempt: int
    ) -> None:
        self.logger.warning(
            f"GET attempt {attempt + 1} failed for {endpoint}: {str(error)}"
        )

        if attempt < self.config.retry_attempts:
            delay = calculate_backoff_delay(attempt, self.config.backoff_factor)
            await asyncio.sleep(delay)
        else:
            self.requests_failed += 1

    async def _get_once_past_rate_limit_and_breaker(
        self,
        endpoint: str,
        headers: dict[str, str] | None,
        params: dict[str, str] | None,
    ) -> dict[str, JsonValue] | bool:
        while not await self.rules_rate_limiter.acquire():
            await asyncio.sleep(self.rules_rate_limiter.get_retry_after())

        return await self.circuit_breaker.call(
            self._make_request,
            "GET",
            endpoint,
            None,
            headers or None,
            params or None,
        )

    async def _back_off_after_non_object_get(self, attempt: int) -> None:
        self.requests_failed += 1
        if attempt < self.config.retry_attempts:
            await asyncio.sleep(
                calculate_backoff_delay(attempt, self.config.backoff_factor)
            )

    async def _get_with_retry(
        self,
        endpoint: str,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, JsonValue] | None:
        """GET request with retry logic and circuit breaker."""
        for attempt in range(self.config.retry_attempts + 1):
            try:
                response_data = await self._get_once_past_rate_limit_and_breaker(
                    endpoint, headers, params
                )

                if isinstance(response_data, dict):
                    self.requests_sent += 1
                    return response_data
                await self._back_off_after_non_object_get(attempt)

            except RateLimitedError as e:
                await self._back_off_after_rate_limited_get(e, endpoint, attempt)
            except PermanentClientError as e:
                if not isinstance(e, AuthenticationRejectedError):
                    self.logger.warning(
                        f"GET {endpoint} permanently rejected ({e.status_code}); "
                        f"not retrying"
                    )
                self.requests_failed += 1
                return None
            except Exception as e:
                await self._back_off_after_failed_get(e, endpoint, attempt)

        return None
