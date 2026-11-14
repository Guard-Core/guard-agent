import dataclasses
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date, datetime, timezone
from datetime import time as time_of_day
from decimal import Decimal
from enum import Enum
from typing import ParamSpec, Protocol, TypeVar, runtime_checkable

from guard_agent._json_types import JsonValue
from guard_agent.exceptions import PermanentClientError
from guard_agent.models import AgentConfig

_P = ParamSpec("_P")
_R = TypeVar("_R")
_K = TypeVar("_K")


class RateLimitedError(Exception):
    """Raised on HTTP 429; carries server-supplied Retry-After in seconds."""

    def __init__(self, retry_after_seconds: float, message: str | None = None):
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            message or f"Rate limited by server, retry after {retry_after_seconds:.1f}s"
        )


def parse_retry_after_seconds(header_value: str | None, default: float = 60.0) -> float:
    """Parse RFC 7231 Retry-After header (integer seconds) into a float."""
    if header_value is None:
        return default
    try:
        value = float(header_value)
    except (TypeError, ValueError):
        return default
    return max(0.0, value)


def generate_batch_id() -> str:
    """Generate a unique batch ID for event batches."""
    timestamp = str(int(time.time() * 1000))
    random_part = uuid.uuid4().hex[:8]
    return f"{timestamp}-{random_part}"


_MAX_SANITIZE_DEPTH = 10
_MAX_JSON_SCAN_LEN = 8192
_REDACTED = "[REDACTED]"
_TOO_LARGE_TO_SCAN = object()
_SCALAR_PASSTHROUGH_TYPES: tuple[type, ...] = (
    int,
    float,
    bool,
    date,
    time_of_day,
    Decimal,
    uuid.UUID,
    Enum,
)


def sanitize_headers(headers: object, sensitive_headers: list[str]) -> object:
    """Remove sensitive headers from telemetry data.

    Recurses into nested dicts, lists, tuples, sets, and JSON-looking
    string values, up to a bounded depth; a subtree deeper than that, or
    one this cannot safely walk, is redacted wholesale rather than raised.
    Keys are matched case-insensitively after stripping whitespace. A
    bytes key is decoded as UTF-8 (replacing invalid bytes) before the
    match so it cannot bypass detection by stringifying to "b'...'", and a
    bytes value is decoded the same way and redacted like the same text.
    """
    lowered = {_normalize_key(h) for h in sensitive_headers}
    return _sanitize_value(headers, lowered, depth=0)


def _normalize_key(key: object) -> str:
    if isinstance(key, bytes):
        return key.decode("utf-8", errors="replace").strip().lower()
    return str(key).strip().lower()


def _is_unclassifiable_bytes_key(key: object) -> bool:
    if not isinstance(key, bytes):
        return False
    try:
        key.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def _sanitize_value(value: object, lowered_sensitive: set[str], depth: int) -> object:
    try:
        return _sanitize_value_unsafe(value, lowered_sensitive, depth)
    except Exception:
        return _REDACTED


def _sanitize_value_unsafe(
    value: object, lowered_sensitive: set[str], depth: int
) -> object:
    if depth > _MAX_SANITIZE_DEPTH:
        return _REDACTED
    if isinstance(value, str):
        return _sanitize_string_value(value, lowered_sensitive, depth)
    if isinstance(value, (bytes, bytearray, memoryview)):
        text = bytes(value).decode("utf-8", errors="replace")
        return _sanitize_string_value(text, lowered_sensitive, depth)
    if isinstance(value, Mapping):
        return _sanitize_mapping(value, lowered_sensitive, depth)
    if _is_model_like(value):
        return _sanitize_mapping(_model_like_to_dict(value), lowered_sensitive, depth)
    if isinstance(value, (set, frozenset)):
        return _sanitize_set(value, lowered_sensitive, depth)
    if isinstance(value, Sequence):
        return _sanitize_sequence(value, lowered_sensitive, depth)
    if value is None or isinstance(value, _SCALAR_PASSTHROUGH_TYPES):
        return value
    return _REDACTED


def _is_model_like(value: object) -> bool:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return True
    return hasattr(value, "model_dump") and callable(value.model_dump)


@runtime_checkable
class _Dumpable(Protocol):
    def model_dump(self) -> Mapping[str, object]: ...


def _model_like_to_dict(value: object) -> dict[str, object]:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if not isinstance(value, _Dumpable):
        raise TypeError(
            f"expected a dataclass or a model_dump value, got {type(value).__name__}"
        )
    return dict(value.model_dump())


def _rebuild_like(original: object, items: object) -> object:
    return type.__call__(type(original), items)


def _sanitize_mapping(
    value: Mapping[_K, object], lowered_sensitive: set[str], depth: int
) -> object:
    sanitized: dict[_K, object] = {}
    for key, item in value.items():
        if (
            _is_unclassifiable_bytes_key(key)
            or _normalize_key(key) in lowered_sensitive
        ):
            sanitized[key] = _REDACTED
        else:
            sanitized[key] = _sanitize_value(item, lowered_sensitive, depth + 1)
    if isinstance(value, dict):
        return sanitized
    try:
        return _rebuild_like(value, sanitized)
    except Exception:
        return sanitized


def _sanitize_sequence(
    value: Sequence[object], lowered_sensitive: set[str], depth: int
) -> object:
    sanitized = [_sanitize_value(item, lowered_sensitive, depth + 1) for item in value]
    if isinstance(value, list):
        return sanitized
    try:
        return _rebuild_like(value, sanitized)
    except Exception:
        return sanitized


def _sanitize_set(
    value: set[object] | frozenset[object], lowered_sensitive: set[str], depth: int
) -> object:
    sanitized_items = [
        _sanitize_value(item, lowered_sensitive, depth + 1) for item in value
    ]
    try:
        return type(value)(sanitized_items)
    except Exception:
        return _REDACTED


def _sanitize_string_value(value: str, lowered_sensitive: set[str], depth: int) -> str:
    parsed = _parse_json_like(value)
    if parsed is _TOO_LARGE_TO_SCAN:
        return _REDACTED
    if parsed is None:
        return value
    sanitized_parsed = _sanitize_value(parsed, lowered_sensitive, depth + 1)
    try:
        return json.dumps(sanitized_parsed)
    except (TypeError, ValueError):
        return value


def _parse_json_like(value: str) -> object:
    stripped = value.strip()
    if not stripped or stripped[0] not in '{["':
        return None
    if len(stripped) > _MAX_JSON_SCAN_LEN:
        return _TOO_LARGE_TO_SCAN
    try:
        return json.loads(stripped)
    except (TypeError, ValueError):
        return None


def truncate_payload(payload: str, max_size: int) -> str:
    """Truncate payload to maximum size with indicator."""
    if len(payload) <= max_size:
        return payload
    return payload[:max_size] + "...[TRUNCATED]"


def summarize_response_body(text: str, max_length: int = 300) -> str:
    """Collapse an HTTP response body into a bounded, single-line summary.

    Handles HTML/plain-text error pages as well as JSON: whitespace (including
    newlines) is collapsed so one response body can never span more than one
    log line, and the summary is capped at max_length characters with the
    original length noted when truncated.
    """
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_length:
        return collapsed
    return f"{collapsed[:max_length]}... [truncated, {len(text)} chars total]"


def hash_ip(ip: str, salt: str = "") -> str:
    """Hash IP address for privacy-conscious telemetry."""
    combined = f"{ip}{salt}"
    return hashlib.sha256(combined.encode()).hexdigest()[:16]


def get_current_timestamp() -> datetime:
    """Get current UTC timestamp."""
    return datetime.now(timezone.utc)


def fire_error_hook(
    on_error: Callable[[str, BaseException, dict[str, object]], None] | None,
    logger: logging.Logger,
    stage: str,
    exc: BaseException,
    context: dict[str, object],
) -> None:
    """Invoke the user's on_error callback, if any, without ever raising."""
    if on_error is None:
        return
    try:
        on_error(stage, exc, context)
    except Exception as hook_error:
        logger.error(f"on_error hook raised while handling '{stage}': {hook_error}")


def calculate_backoff_delay(
    attempt: int, base_delay: float = 1.0, max_delay: float = 60.0
) -> float:
    """Calculate exponential backoff delay."""
    delay = base_delay * float(2**attempt)
    return min(delay, max_delay)


class SerializationError(Exception):
    """Raised when an object cannot be serialized to JSON for transport."""


async def safe_json_serialize(obj: object) -> str:
    """Serialize object to JSON; raise SerializationError on failure."""
    try:
        return json.dumps(obj, default=str, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError) as e:
        logging.warning(f"Failed to serialize object: {str(e)}")
        raise SerializationError(str(e)) from e


async def safe_json_deserialize(json_str: str) -> dict[str, JsonValue] | None:
    """Safely deserialize JSON string with error handling."""
    try:
        result = json.loads(json_str)
        if isinstance(result, dict):
            return result
        return None
    except (TypeError, ValueError, json.JSONDecodeError) as e:
        logging.warning(f"Failed to deserialize JSON: {str(e)}")
        return None


def validate_config(config: AgentConfig) -> list[str]:
    """Validate agent configuration and return list of errors."""
    errors = []

    if not config.api_key or len(config.api_key) < 10:
        errors.append("api_key must be at least 10 characters long")

    if not config.endpoint.startswith(("http://", "https://")):
        errors.append("endpoint must be a valid HTTP/HTTPS URL")

    if config.buffer_size <= 0:
        errors.append("buffer_size must be greater than 0")

    if config.flush_interval <= 0:
        errors.append("flush_interval must be greater than 0")

    if config.timeout <= 0:
        errors.append("timeout must be greater than 0")

    if config.retry_attempts < 0:
        errors.append("retry_attempts cannot be negative")

    if config.backoff_factor <= 0:
        errors.append("backoff_factor must be greater than 0")

    return errors


class RateLimiter:
    """Simple rate limiter for agent operations."""

    def __init__(self, max_calls: int, time_window: float):
        self.max_calls = max_calls
        self.time_window = time_window
        self.calls: list[float] = []

    async def acquire(self) -> bool:
        """Check if operation is allowed under rate limit."""
        now = time.time()

        self.calls = [
            call_time for call_time in self.calls if now - call_time < self.time_window
        ]

        if len(self.calls) < self.max_calls:
            self.calls.append(now)
            return True

        return False

    def get_retry_after(self) -> float:
        """Get seconds to wait before next allowed call."""
        if not self.calls:
            return 0.0

        oldest_call = min(self.calls)
        return max(0.0, self.time_window - (time.time() - oldest_call))


class CircuitBreaker:
    """Circuit breaker for transport reliability."""

    def __init__(self, failure_threshold: int = 5, recovery_timeout: float = 60.0):
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.failure_count = 0
        self.last_failure_time: float | None = None
        self.state = "CLOSED"

    async def call(
        self,
        func: Callable[_P, Awaitable[_R]],
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> _R:
        """Execute function with circuit breaker protection."""
        if self.state == "OPEN":
            if (
                self.last_failure_time
                and time.time() - self.last_failure_time > self.recovery_timeout
            ):
                self.state = "HALF_OPEN"
            else:
                raise Exception("Circuit breaker is OPEN")

        try:
            result = await func(*args, **kwargs)
            await self._on_success()
            return result
        except PermanentClientError:
            raise
        except Exception as e:
            await self._on_failure()
            raise e

    async def _on_success(self) -> None:
        """Handle successful operation."""
        self.failure_count = 0
        self.state = "CLOSED"

    async def _on_failure(self) -> None:
        """Handle failed operation."""
        self.failure_count += 1
        self.last_failure_time = time.time()

        if self.failure_count >= self.failure_threshold:
            self.state = "OPEN"
