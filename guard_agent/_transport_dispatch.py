import asyncio
import gzip
import json
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import ClassVar, Generic, NoReturn, TypeVar

import httpx

from guard_agent._json_types import JsonValue
from guard_agent._transport_lifecycle import TransportLifecycleMixin
from guard_agent._version import __version__ as _AGENT_VERSION
from guard_agent.encryption import EncryptionError, dump_encrypted_json
from guard_agent.exceptions import (
    AuthenticationRejectedError,
    GuardAgentError,
    PayloadTooLargeError,
    PermanentClientError,
)
from guard_agent.signing import sign_payload
from guard_agent.utils import (
    RateLimitedError,
    SerializationError,
    generate_batch_id,
    parse_retry_after_seconds,
    safe_json_serialize,
    sanitize_headers,
    summarize_response_body,
)

_NON_RETRYABLE_STATUS_CODES = (400, 403, 404, 413, 422)
# What a plain POST answers when every item of the batch was poison: the
# caller sees success (nothing is left to send) but no request went out.
NOTHING_POSTED: dict[str, JsonValue] = {}


_T = TypeVar("_T")


class OwnedByTask(Generic[_T]):
    """A record of the running flush, writable only by the task that set it.

    A task spawned during the send inherits the ContextVar that holds this, so
    every write checks that it comes from the owner.
    """

    def __init__(self, value: _T) -> None:
        self.owner = asyncio.current_task()
        self.value = value

    def writable(self) -> bool:
        return asyncio.current_task() is self.owner


# The drop counts (by kind) of the flush running in this context: a drop made
# by the flush's own task while it sends is added to it.
FLUSH_DROPS: ContextVar[OwnedByTask[dict[str, int]] | None] = ContextVar(
    "guard_agent_flush_drops", default=None
)
# The items of the running flush whose POST the server accepted, filled as each
# POST returns so a later half's cancellation cannot make them be replayed.
FLUSH_ACCEPTED: ContextVar[OwnedByTask[list] | None] = ContextVar(
    "guard_agent_flush_accepted", default=None
)
# Whether the running flush's owner is past its local liveness deadline: its
# Redis items may be adopted by another instance, so a keyed batch is requeued
# instead of retried (the next flush re-claims them before it sends).
FLUSH_PAST_DEADLINE: ContextVar[Callable[[], bool] | None] = ContextVar(
    "guard_agent_flush_past_deadline", default=None
)
_AUTH_REJECTION_LOG_WINDOW_SECONDS = 300.0


@dataclass(frozen=True)
class _PreparedEncryptedPost:
    """One batch's encrypted wire body, built once and resent for every retry.

    The encrypted_payload inside carries a fresh AES-GCM nonce, so it is built
    a single time per batch: re-encrypting per attempt would resend a different
    ciphertext and defeat the server's replay protection.
    """

    url: str
    body: bytes
    headers: dict[str, str]


def _iterate(value: object) -> Iterable[object]:
    if not isinstance(value, Iterable):
        raise TypeError(
            f"expected an iterable of events or metrics, got {type(value).__name__}"
        )
    return value


class NotModifiedResponse(dict[str, JsonValue]):
    """A GET answered 304: the caller's held copy is still current."""


class ETaggedResponse(dict[str, JsonValue]):
    """A GET body that carries the ETag of the response it came from."""

    def __init__(self, data: dict[str, JsonValue], etag: str | None) -> None:
        super().__init__(data)
        self.etag = etag


def _what_was_refused(response: httpx.Response) -> str:
    try:
        is_get = response.request.method == "GET"
    except RuntimeError:  # httpx: a response built without a request
        return "the batch"
    return "the rules fetch" if is_get else "the batch"


class TransportResponseMixin:
    logger: logging.Logger
    _odd_success_body_warned: bool = False
    _auth_rejection_logged_at: float | None = None

    def _log_request_error(self, method: str, url: str, exc: Exception) -> None:
        """Classify and log a request-level exception."""
        if isinstance(exc, EncryptionError):
            label = "Encryption error"
        elif isinstance(exc, httpx.HTTPError):
            label = "HTTP client error"
        elif isinstance(exc, asyncio.TimeoutError):
            label = "Timeout error"
        else:
            label = "Unexpected error"
        self.logger.error(f"{label} for {method} {url}: {type(exc).__name__}: {exc!r}")

    def _log_auth_rejection_once_per_window(
        self, url: object, reason: str, refused: str
    ) -> None:
        now = time.monotonic()
        last = self._auth_rejection_logged_at
        if last is not None and now - last < _AUTH_REJECTION_LOG_WINDOW_SECONDS:
            return
        self._auth_rejection_logged_at = now
        self.logger.error(
            f"Authentication rejected (401) for {url}: {reason}; dropping "
            f"{refused}, later requests are still sent (logged once per "
            f"{_AUTH_REJECTION_LOG_WINDOW_SECONDS:.0f}s)"
        )

    def _warn_odd_success_body(self, response: httpx.Response, shape: str) -> None:
        if self._odd_success_body_warned:
            return
        self._odd_success_body_warned = True
        self.logger.warning(
            f"{response.status_code} response for {response.url} has {shape} "
            "instead of a JSON object; the ingestion API answers an accepted "
            "batch with a TelemetryResponse or HeartbeatResponse object, so the "
            "batch is counted as delivered. Logged once."
        )

    def _handle_200(self, response: httpx.Response) -> dict[str, JsonValue] | bool:
        try:
            json_data = response.json()
        except Exception as exc:
            self.logger.warning(
                f"200 response with unparseable JSON body for {response.url}: "
                f"{type(exc).__name__}: {exc}"
            )
            self._warn_odd_success_body(
                response, "a body that is not JSON (no success body)"
            )
            return True
        if isinstance(json_data, dict):
            if not json_data:
                self._warn_odd_success_body(
                    response, "an empty JSON object (no success body)"
                )
            success = json_data.get("success")
            errors = json_data.get("errors")
            if success is False or errors:
                self.logger.warning(
                    f"200 response reported partial failure for {response.url}: "
                    f"success={success!r} errors={errors!r}"
                )
            return json_data
        self._warn_odd_success_body(
            response, "a JSON value that is not an object (no success body)"
        )
        return True

    def _raise_for_permanent_error(self, status_code: int, error_text: str) -> NoReturn:
        if status_code == 413:
            raise PayloadTooLargeError(error_text)
        raise PermanentClientError(status_code, error_text)

    async def _handle_response(
        self, response: httpx.Response
    ) -> dict[str, JsonValue] | bool:
        """Handle HTTP response with proper error checking."""
        self.logger.debug(f"Response: {response.status_code} for {response.url}")

        if response.status_code == 200:
            return self._handle_200(response)

        elif response.status_code == 201:
            return True

        elif response.status_code == 429:
            retry_after_seconds = parse_retry_after_seconds(
                response.headers.get("Retry-After"), default=60.0
            )
            raise RateLimitedError(retry_after_seconds)

        elif response.status_code == 401:
            error_text = summarize_response_body(response.text)
            self._log_auth_rejection_once_per_window(
                response.url, error_text, _what_was_refused(response)
            )
            raise AuthenticationRejectedError(error_text)

        elif response.status_code in _NON_RETRYABLE_STATUS_CODES:
            error_text = summarize_response_body(response.text)
            self.logger.error(
                f"Permanent client error {response.status_code} for {response.url}, "
                f"refused {_what_was_refused(response)}: {error_text}"
            )
            self._raise_for_permanent_error(response.status_code, error_text)

        elif response.status_code >= 500:
            error_text = summarize_response_body(response.text)
            raise Exception(
                f"Server error {response.status_code} for {response.url}: {error_text}"
            )

        else:
            error_text = summarize_response_body(response.text)
            self.logger.error(
                f"Client error {response.status_code} for {response.url}: {error_text}"
            )
            return False


class TransportDispatchMixin(TransportResponseMixin, TransportLifecycleMixin):
    _ENCRYPTED_ENDPOINTS: ClassVar[dict[str, str]] = {
        "/api/v1/events": "/api/v1/events/encrypted",
        "/api/v1/metrics": "/api/v1/events/encrypted",
        "/api/v1/status": "/api/v1/status/encrypted",
    }
    _prepared_encrypted_posts: dict[int, _PreparedEncryptedPost]
    items_dropped_permanently: int = 0

    def _note_accepted(self, items: list) -> None:
        accepted = FLUSH_ACCEPTED.get()
        if accepted is not None and accepted.writable():
            accepted.value.extend(items)

    def _count_dropped_for_good(self, count: int, kind: str) -> None:
        self.items_dropped_permanently += count
        flush_drops = FLUSH_DROPS.get()
        if flush_drops is not None and flush_drops.writable():
            counts = flush_drops.value
            counts[kind] = counts.get(kind, 0) + count

    def _without_unserializable_items(self, items: list, data_type: str) -> list:
        """Drop the items the send path could never serialize, keep the rest.

        Each item is checked with the serializer its path uses (the sealed
        JSON when encrypted, the plain default=str dump otherwise), so one
        poison item cannot hold its batch or the events behind it.
        """
        encrypted = self._encryption_enabled
        good: list = []
        first_error: Exception | None = None
        for item in items:
            try:
                dumped = item.model_dump() if hasattr(item, "model_dump") else item
                if encrypted:
                    dump_encrypted_json(dumped)
                else:
                    json.dumps(dumped, default=str)
            except MemoryError:
                raise  # the process is short of memory, not the item at fault
            except Exception as e:  # any other serializer failure makes it poison
                first_error = first_error or e
                continue
            good.append(item)
        if first_error is not None:
            self._drop_unserializable_items(
                data_type, first_error, len(items) - len(good), encrypted
            )
        return good

    def _drop_unserializable_items(
        self, data_type: str, error: Exception, count: int, encrypted: bool
    ) -> None:
        self.requests_failed += 1
        self._count_dropped_for_good(count, data_type)
        self.logger.warning(
            f"Dropping {count} {data_type} item(s) that cannot be serialized: {error}"
        )
        self._fire_error_hook(
            "encryption" if encrypted else "transport_send",
            SerializationError(str(error)),
            {"data_type": data_type, "item_count": count},
        )

    def _drop_unserializable_items_in_place(self, data: Mapping[str, object]) -> bool:
        """Isolate the poison items of a batch whose serialization just failed.

        Runs only after a failure, so a clean flush serializes exactly once.
        Returns True when it dropped items and left `data` holding the rest;
        False when no item is to blame, which ends any retry of the isolation.
        """
        if not isinstance(data, dict):
            return False
        dropped = False
        for kind in ("events", "metrics"):
            items = data.get(kind)
            if not isinstance(items, list):
                continue
            good = self._without_unserializable_items(items, kind)
            if len(good) != len(items):
                data[kind] = good
                dropped = True
        return dropped

    def _build_post_body(self, json_text: str) -> tuple[bytes, dict[str, str]]:
        """Return wire body bytes plus headers (signature, compression) for a POST.

        The signature always covers the uncompressed body: the server
        decompresses the wire body before verifying, so a signature taken
        over gzipped bytes never verifies.
        """
        raw = json_text.encode("utf-8")
        headers: dict[str, str] = {}
        signature = sign_payload(raw, secret=self.config.payload_signing_secret)
        if signature is not None:
            headers["X-Payload-Signature"] = signature
        if (
            self.config.compression_enabled
            and len(raw) >= self.config.compression_threshold
        ):
            headers["Content-Encoding"] = "gzip"
            return gzip.compress(raw), headers
        return raw, headers

    def _redact_sensitive_headers(
        self, data: Mapping[str, object]
    ) -> Mapping[str, object]:
        for event in _iterate(data.get("events", [])):
            if not isinstance(event, dict):
                raise TypeError(f"expected an event object, got {type(event).__name__}")
            metadata = event.get("metadata")
            if isinstance(metadata, dict):
                event["metadata"] = sanitize_headers(
                    metadata, self.config.sensitive_headers
                )
        for metric in _iterate(data.get("metrics", [])):
            if not isinstance(metric, dict):
                raise TypeError(
                    f"expected a metric object, got {type(metric).__name__}"
                )
            tags = metric.get("tags")
            if isinstance(tags, dict):
                metric["tags"] = sanitize_headers(tags, self.config.sensitive_headers)
        return data

    def _is_encrypted_target(
        self, method: str, endpoint: str, data: Mapping[str, object] | None
    ) -> bool:
        return (
            method == "POST"
            and bool(data)
            and self._encryption_enabled
            and endpoint in self._ENCRYPTED_ENDPOINTS
        )

    def _require_client(self) -> httpx.AsyncClient:
        if not self._client:
            raise GuardAgentError("Failed to initialize HTTP client")
        return self._client

    async def _make_request(
        self,
        method: str,
        endpoint: str,
        data: Mapping[str, object] | None,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, JsonValue] | bool:
        """Make HTTP request with proper error handling and optional encryption."""
        await self._ensure_client_for_current_process()

        self._require_client()

        if data:
            data = self._redact_sensitive_headers(data)

        endpoint_base = self.config.endpoint.rstrip("/")
        url = f"{endpoint_base}{endpoint}"
        if self._is_encrypted_target(method, endpoint, data):
            actual_url = f"{endpoint_base}{self._ENCRYPTED_ENDPOINTS[endpoint]}"
        else:
            actual_url = url

        try:
            return await self._dispatch_request(
                method, endpoint, url, data, headers, params
            )
        except PermanentClientError:
            raise  # an expected refusal, already logged where it was raised
        except Exception as e:
            self._log_request_error(method, actual_url, e)
            raise

    async def _dispatch_request(
        self,
        method: str,
        endpoint: str,
        url: str,
        data: Mapping[str, object] | None,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, JsonValue] | bool:
        """Dispatch the HTTP call by method/endpoint without error handling."""
        client = self._require_client()
        if method == "POST" and data:
            if self._is_encrypted_target(method, endpoint, data):
                return await self._post_encrypted(data, endpoint)
            return await self._post_unencrypted(url, data)
        if method == "GET":
            extra: dict[str, object] = {}
            if headers:
                extra["headers"] = headers
            if params:
                extra["params"] = params
            response = await client.get(url, **extra)
            if response.status_code == 304:
                return NotModifiedResponse()
            result = await self._handle_response(response)
            if isinstance(result, dict):
                return ETaggedResponse(result, response.headers.get("ETag"))
            return result
        raise ValueError(f"Unsupported method: {method}")

    def _build_encrypted_payload(
        self, endpoint: str, data: Mapping[str, object]
    ) -> dict[str, object]:
        """Serialize the inner payload for the endpoint's encrypted envelope.

        The status payload decrypts to exactly the AgentStatus dump the plain
        /status route accepts; the events payload keeps its events/metrics list
        shape for /events/encrypted.
        """
        if endpoint == "/api/v1/status":
            return dict(data)
        return {
            "events": [
                event.model_dump(mode="json") if hasattr(event, "model_dump") else event
                for event in _iterate(data.get("events", []))
            ],
            "metrics": [
                metric.model_dump(mode="json")
                if hasattr(metric, "model_dump")
                else metric
                for metric in _iterate(data.get("metrics", []))
            ],
        }

    async def _build_encrypted_post(
        self, endpoint: str, data: Mapping[str, object]
    ) -> _PreparedEncryptedPost:
        """Encrypt one batch into its wire body, once, before any retry.

        A status batch gets a fresh batch_id here too; the server logs it but
        never reads it.
        """
        if not self._encryptor:
            raise EncryptionError("Encryptor not initialized")
        encrypted_url = (
            f"{self.config.endpoint.rstrip('/')}{self._ENCRYPTED_ENDPOINTS[endpoint]}"
        )
        encrypted_data = {
            "encrypted_payload": self._encryptor.encrypt(
                self._build_encrypted_payload(endpoint, data)
            ),
            "batch_id": data.get("batch_id") or generate_batch_id(),
            "agent_version": _AGENT_VERSION,
            "guard_version": self.config.guard_version,
            "guard_core_version": self.config.guard_core_version,
        }
        json_data = await safe_json_serialize(encrypted_data)
        body, headers = self._build_post_body(json_data)
        return _PreparedEncryptedPost(url=encrypted_url, body=body, headers=headers)

    async def _prepare_encrypted_post(
        self, endpoint: str, data: Mapping[str, object]
    ) -> _PreparedEncryptedPost | None:
        """Return the batch's encrypted wire body, or None for a plain POST."""
        if not self._is_encrypted_target("POST", endpoint, data):
            return None
        return await self._build_encrypted_post(endpoint, data)

    async def _post_encrypted(
        self, data: Mapping[str, object], endpoint: str = "/api/v1/events"
    ) -> dict[str, JsonValue] | bool:
        """POST an encrypted payload to the endpoint's encrypted URL.

        The prepared body comes from _send_with_retry's once-per-batch
        preparation, so every attempt of one batch sends byte-identical
        ciphertext; without one (a direct call), the batch is encrypted here.
        """
        prepared = self._prepared_encrypted_posts.get(id(data))
        if prepared is None:
            try:
                prepared = await self._build_encrypted_post(endpoint, data)
            except SerializationError as e:
                encrypted_url = (
                    f"{self.config.endpoint.rstrip('/')}"
                    f"{self._ENCRYPTED_ENDPOINTS[endpoint]}"
                )
                self.logger.error(
                    f"Aborting encrypted POST to {encrypted_url}; "
                    f"payload serialization failed and batch retained: {e}"
                )
                self._fire_error_hook("encryption", e, {"endpoint": encrypted_url})
                return False
        client = self._require_client()
        self.bytes_sent += len(prepared.body)
        response = await client.post(
            prepared.url, content=prepared.body, headers=prepared.headers
        )
        return await self._handle_response(response)

    async def _post_unencrypted(
        self, url: str, data: Mapping[str, object]
    ) -> dict[str, JsonValue] | bool:
        """POST a plain JSON payload."""
        client = self._require_client()
        try:
            json_data = await safe_json_serialize(data)
        except SerializationError as e:
            if self._drop_unserializable_items_in_place(data):
                if not (data.get("events") or data.get("metrics")):
                    return NOTHING_POSTED
                return await self._post_unencrypted(url, data)
            self.logger.error(
                f"Aborting POST to {url}; "
                f"payload serialization failed and batch retained: {e}"
            )
            self._fire_error_hook("transport_send", e, {"endpoint": url})
            return False
        body, headers = self._build_post_body(json_data)
        self.bytes_sent += len(body)
        response = await client.post(url, content=body, headers=headers)
        return await self._handle_response(response)
