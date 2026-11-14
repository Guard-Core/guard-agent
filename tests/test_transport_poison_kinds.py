"""A poison item is counted once, whatever fails to serialize it.

These pins run the real buffer, flush mixin and transport on both send paths
(encrypted and plain): a failed re-send after the drop must not bring the
poison item back, any exception a serializer raises makes an item poison, and a
poison metric no longer takes its good neighbours with it.
"""

import base64
import json
from collections.abc import Callable
from datetime import datetime, timezone
from types import MappingProxyType
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel, field_serializer

from guard_agent.encryption import PayloadEncryptor, dump_encrypted_json
from guard_agent.models import EventBatch, SecurityMetric
from guard_agent.utils import SerializationError, safe_json_serialize
from tests.test_transport_poison_event import (
    _event,
    _poison,
    _setup,
    _Unserializable,
)

# json's C encoder recurses on the C stack from 3.12: 20000 levels still pass there.
_TOO_DEEP = 100_000


class _RaisesWhileDumping(BaseModel):
    x: int = 1

    @field_serializer("x")
    def _boom(self, value: int) -> int:
        raise RuntimeError("boom in serializer")


def _nested(depth: int) -> list[object]:
    root: list[object] = []
    inner = root
    for _ in range(depth):
        deeper: list[object] = []
        inner.append(deeper)
        inner = deeper
    return root


def _metric(**tags: object) -> SecurityMetric:
    # model_construct skips validation: the handler never builds this metric.
    return SecurityMetric.model_construct(
        timestamp=datetime.now(timezone.utc),
        metric_type="request_count",
        value=1.0,
        endpoint=None,
        tags=cast(dict[str, str], tags),
    )


def _service_unavailable() -> AsyncMock:
    response = AsyncMock()
    response.status_code = 503
    response.text = "unavailable"
    response.headers = {}
    response.json = MagicMock(return_value={})
    return response


def _serialization_hooks(captured: list) -> list[str]:
    return [s for s, e, _ctx in captured if isinstance(e, SerializationError)]


@pytest.mark.parametrize("encrypted", [True, False])
async def test_a_failed_resend_after_the_drop_does_not_requeue_the_poison(
    encrypted: bool,
) -> None:
    host, client, captured = _setup(encrypted)
    ok = client.post.return_value
    client.post = AsyncMock(side_effect=[_service_unavailable(), ok, ok])
    for item in (_event("a"), _poison(encrypted), _event("b")):
        await host.buffer.add_event(item)

    await host._flush_events()

    assert [e.reason for e in host.buffer.event_buffer] == ["a", "b"]
    assert host.events_failed == 1

    host._events_retry_after = 0.0
    await host._flush_events()
    host._events_retry_after = 0.0
    await host._flush_events()

    assert host.events_sent == 2
    assert host.events_failed == 1
    assert host.transport.items_dropped_permanently == 1
    assert len(_serialization_hooks(captured)) == 1
    assert len(host.buffer.event_buffer) == 0


@pytest.mark.parametrize("encrypted", [True, False])
@pytest.mark.parametrize("kind", ["recursion", "raising_model_dump"])
async def test_any_exception_a_serializer_raises_makes_the_event_poison(
    encrypted: bool, kind: str
) -> None:
    host, client, captured = _setup(encrypted)
    extra = (
        {"d": _nested(_TOO_DEEP)}
        if kind == "recursion"
        else {"b": _RaisesWhileDumping()}
    )
    for item in (_event("a"), _event("p", extra=extra), _event("b")):
        await host.buffer.add_event(item)

    await host._flush_events()

    assert client.post.await_count == 1
    assert host.events_sent == 2
    assert host.events_failed == 1
    assert host.transport.items_dropped_permanently == 1
    assert len(_serialization_hooks(captured)) == 1
    assert len(host.buffer.event_buffer) == 0

    await host.buffer.add_event(_event("later"))
    host._events_retry_after = 0.0
    await host._flush_events()

    assert client.post.await_count == 2
    assert host.events_sent == 3
    assert host.transport.items_dropped_permanently == 1
    assert len(captured) == 1


async def test_recursion_error_is_a_serialization_error_on_both_serializers() -> None:
    encryptor = PayloadEncryptor(base64.urlsafe_b64encode(b"a" * 32).decode())
    deep = {"d": _nested(_TOO_DEEP)}
    with patch("json.dumps", side_effect=RecursionError("too deep")):
        with pytest.raises(SerializationError):
            encryptor.encrypt(deep)
        with pytest.raises(SerializationError):
            await safe_json_serialize(deep)


@pytest.mark.parametrize("encrypted", [True, False])
async def test_a_poison_metric_is_dropped_alone_and_counted_once(
    encrypted: bool,
) -> None:
    host, client, captured = _setup(encrypted)
    poison = _metric(x=_Unserializable() if encrypted else _nested(_TOO_DEEP))
    for metric in (_metric(a="1"), poison, _metric(b="2")):
        await host.buffer.add_metric(metric)

    await host._flush_metrics()
    host._metrics_retry_after = 0.0
    await host._flush_metrics()

    assert client.post.await_count == 1
    assert host.metrics_sent == 2
    assert host.metrics_failed == 1
    assert host.transport.items_dropped_permanently == 1
    assert len(_serialization_hooks(captured)) == 1
    assert len(host.buffer.metric_buffer) == 0


@pytest.mark.parametrize("encrypted", [True, False])
async def test_a_batch_of_only_undumpable_events_is_dropped_without_a_post(
    encrypted: bool,
) -> None:
    host, client, captured = _setup(encrypted)
    events = [_event(r, extra={"b": _RaisesWhileDumping()}) for r in ("p", "q")]

    sent = await host.transport.send_events(events)

    assert sent is True
    assert len(events) == 2
    assert client.post.await_count == 0
    assert host.transport.items_dropped_permanently == 2
    assert len(_serialization_hooks(captured)) == 1


async def test_a_batch_failure_no_single_event_explains_keeps_its_handling() -> None:
    host, client, captured = _setup(False)
    events = [_event("a"), _event("b")]

    with patch.object(EventBatch, "model_dump", side_effect=RuntimeError("envelope")):
        sent = await host.transport.send_events(events)

    assert sent is False
    assert len(events) == 2
    assert client.post.await_count == 0
    assert host.transport.items_dropped_permanently == 0


async def test_a_batch_without_item_lists_is_not_isolated() -> None:
    host, _client, _captured = _setup(False)

    assert host.transport._drop_unserializable_items_in_place({"status": 1}) is False


async def test_a_batch_that_is_not_a_dict_is_not_isolated() -> None:
    host, _client, _captured = _setup(False)
    batch = MappingProxyType({"events": [_event("a")]})

    assert host.transport._drop_unserializable_items_in_place(batch) is False


@pytest.mark.parametrize("encrypted", [True, False])
async def test_a_failed_resend_after_a_poison_metric_requeues_only_the_good(
    encrypted: bool,
) -> None:
    host, client, captured = _setup(encrypted)
    ok = client.post.return_value
    client.post = AsyncMock(side_effect=[_service_unavailable(), ok])
    poison = _metric(x=_Unserializable() if encrypted else _nested(_TOO_DEEP))
    for metric in (_metric(a="1"), poison, _metric(b="2")):
        await host.buffer.add_metric(metric)

    await host._flush_metrics()

    assert [m.tags for m in host.buffer.metric_buffer] == [{"a": "1"}, {"b": "2"}]
    assert host.metrics_failed == 1

    host._metrics_retry_after = 0.0
    await host._flush_metrics()

    assert host.metrics_sent == 2
    assert host.metrics_failed == 1
    assert host.transport.items_dropped_permanently == 1
    assert len(_serialization_hooks(captured)) == 1


@pytest.mark.parametrize("encrypted", [True, False])
async def test_the_public_sends_never_change_their_argument_after_a_drop(
    encrypted: bool,
) -> None:
    host, client, _captured = _setup(encrypted)
    events = [_event("a"), _poison(encrypted), _event("b")]
    metrics = [
        _metric(a="1"),
        _metric(x=_Unserializable() if encrypted else _nested(_TOO_DEEP)),
    ]
    held_events, held_metrics = list(events), list(metrics)

    assert await host.transport.send_events(events) is True
    assert await host.transport.send_metrics(metrics) is True

    assert host.transport.items_dropped_permanently == 2
    assert client.post.await_count == 2
    assert events == held_events
    assert metrics == held_metrics


@pytest.mark.parametrize("encrypted", [True, False])
async def test_a_memory_error_in_one_items_dump_is_not_poison(
    encrypted: bool,
) -> None:
    host, client, captured = _setup(encrypted)
    events = [_poison(encrypted), _event("mem"), _event("b")]
    # the per-item check's serializer
    real: Callable[..., str] = dump_encrypted_json if encrypted else json.dumps

    def fail_for_mem(obj: object, *args: object, **kwargs: object) -> str:
        if isinstance(obj, dict) and obj.get("reason") == "mem":
            raise MemoryError
        return real(obj, *args, **kwargs)

    target = (
        "guard_agent._transport_dispatch.dump_encrypted_json"
        if encrypted
        else "guard_agent._transport_dispatch.json.dumps"
    )
    with patch(target, side_effect=fail_for_mem):
        sent = await host.transport.send_events(events)

    assert sent is False
    assert len(events) == 3
    assert client.post.await_count == 0
    assert host.transport.items_dropped_permanently == 0
    assert _serialization_hooks(captured) == []
