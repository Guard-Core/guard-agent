import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DEBUG=False,
        SECRET_KEY="test-secret-key-0123456789abcdef",
        ALLOWED_HOSTS=["*"],
        ROOT_URLCONF="tests.test_adapter_django",
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": ":memory:",
            }
        },
        INSTALLED_APPS=[
            "django.contrib.contenttypes",
            "django.contrib.auth",
        ],
        MIDDLEWARE=[
            "djangoapi_guard.middleware.DjangoAPIGuard",
        ],
    )
    django.setup()

import ipaddress
import socket
import sys
import threading
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from guard_core.detection_engine.compiler import (
    shared_regex_executor as async_regex_executor,
)
from guard_core.sync.detection_engine.compiler import (
    shared_regex_executor as sync_regex_executor,
)

from guard_agent.buffer import EventBuffer
from guard_agent.client import GuardAgentHandler
from guard_agent.models import AgentConfig, SecurityEvent, SecurityMetric
from tests import thread_guard
from tests.agent_threads import stop_every_running_sync_agent

thread_guard.install()

_NETWORK_VIOLATIONS: list[str] = []
_ALL_VIOLATIONS: list[str] = []
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_current_test: list[str] = ["<outside a test>"]


_HOST_REDIS_PORT = 6379


def _is_loopback(address: object) -> bool:
    if not isinstance(address, tuple):
        return True
    host = str(address[0])
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _refuse_outside_loopback(self: socket.socket, address: object) -> None:
    if not _is_loopback(address):
        _NETWORK_VIOLATIONS.append(
            f"{address!r} from {_current_test[0]} on {threading.current_thread().name}"
        )
        raise OSError(f"tests may not connect outside loopback: {address!r}")
    if (
        isinstance(address, tuple)
        and len(address) >= 2
        and address[1] == _HOST_REDIS_PORT
    ):
        # The host Redis is nobody's test: the suite's Redis lives on 6538.
        _NETWORK_VIOLATIONS.append(
            f"{address!r} from {_current_test[0]} on {threading.current_thread().name}"
        )
        raise OSError(f"tests may not connect to the host Redis: {address!r}")


def _guarded_connect(self: socket.socket, address: Any) -> None:
    _refuse_outside_loopback(self, address)
    _real_connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
    _refuse_outside_loopback(self, address)
    return _real_connect_ex(self, address)


@pytest.fixture(autouse=True, scope="session")
def refuse_sockets_outside_loopback() -> Iterator[None]:
    with (
        patch.object(socket.socket, "connect", _guarded_connect),
        patch.object(socket.socket, "connect_ex", _guarded_connect_ex),
    ):
        yield


@pytest.fixture(autouse=True)
def no_network_outside_loopback(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail the test whose code (or whose leftover thread) connects off-host."""
    _current_test[0] = request.node.nodeid
    yield
    found = _NETWORK_VIOLATIONS.copy()
    _NETWORK_VIOLATIONS.clear()
    _ALL_VIOLATIONS.extend(found)
    assert not found, f"outbound connection outside loopback: {found}"


@pytest.fixture(autouse=True, scope="session")
def stop_the_sync_agents_the_suite_left_running() -> Iterator[None]:
    yield
    stop_every_running_sync_agent()
    # The engine keeps one process-wide regex pool per tree whose non-daemon
    # workers outlive the session; stop them so the thread guard sees only
    # what a test really leaked.
    sync_regex_executor().shutdown(wait=True)
    async_regex_executor().shutdown(wait=True)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if _NETWORK_VIOLATIONS or _ALL_VIOLATIONS:
        session.exitstatus = 1
    leaked = thread_guard.leaked_threads()
    if leaked:
        sys.stderr.write(f"\nthreads the tests left running: {leaked}\n")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture
def agent_config() -> AgentConfig:
    """Create a test agent configuration."""
    return AgentConfig(
        api_key="test-api-key",
        endpoint="http://localhost:8000",
        project_id="test-project",
        buffer_size=10,
        flush_interval=1,
        timeout=5,
        retry_attempts=1,
    )


@pytest.fixture
def mock_redis_handler() -> AsyncMock:
    """Create a mock Redis handler."""
    mock = AsyncMock()
    mock.get_key = AsyncMock(return_value=None)
    mock.set_key = AsyncMock(return_value=True)
    mock.delete = AsyncMock(return_value=0)
    mock.keys = AsyncMock(return_value=[])
    mock.initialize = AsyncMock()
    return mock


@pytest.fixture
def mock_transport() -> AsyncMock:
    """Create a mock HTTP transport."""
    mock = AsyncMock()
    mock.initialize = AsyncMock()
    mock.close = AsyncMock()
    mock.send_events = AsyncMock(return_value=True)
    mock.send_metrics = AsyncMock(return_value=True)
    mock.fetch_dynamic_rules = AsyncMock(return_value=None)
    mock.send_status = AsyncMock(return_value=True)
    return mock


@pytest.fixture
def mock_client() -> AsyncMock:
    """Create a mock httpx client."""
    mock_response = AsyncMock()
    mock_response.status_code = 200
    mock_response.json = MagicMock(return_value={"status": "ok"})
    mock_response.text = "OK"
    mock_response.headers = {}
    mock_response.url = "http://localhost:8000/test"

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_response)
    mock_client.get = AsyncMock(return_value=mock_response)
    mock_client.is_closed = False
    mock_client.aclose = AsyncMock()

    return mock_client


@pytest.fixture
def buffer(agent_config: AgentConfig) -> EventBuffer:
    """Create a test EventBuffer instance."""
    return EventBuffer(config=agent_config)


@pytest.fixture
def security_event() -> SecurityEvent:
    """Create a sample security event."""
    return SecurityEvent(
        timestamp=datetime.now(timezone.utc),
        event_type="ip_banned",
        ip_address="127.0.0.1",
        action_taken="block",
        reason="test",
    )


@pytest.fixture
def security_metric() -> SecurityMetric:
    """Create a sample security metric."""
    return SecurityMetric(
        timestamp=datetime.now(timezone.utc),
        metric_type="request_count",
        value=1.0,
    )


@pytest.fixture(autouse=True)
def settle_redis_persists(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Persist is a background task in production; in tests that assert on
    Redis state right after an add, wait for it. Tests that exercise the
    background behaviour live in test_buffer_redis_reentrancy.py."""
    if request.module.__name__.endswith("test_buffer_redis_reentrancy"):
        return
    import asyncio

    for name in ("add_event", "add_metric"):
        original = getattr(EventBuffer, name)

        def make(orig: Any) -> Any:
            async def wrapper(self: EventBuffer, item: Any) -> None:
                await orig(self, item)
                if self._inflight_persist_tasks:
                    await asyncio.gather(*self._inflight_persist_tasks)

            return wrapper

        monkeypatch.setattr(EventBuffer, name, make(original))


@pytest.fixture
def fresh_agent_singleton() -> Iterator[None]:
    GuardAgentHandler._instance = None
    yield
    GuardAgentHandler._instance = None
