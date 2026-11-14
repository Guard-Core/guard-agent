from unittest.mock import patch

import httpx
import pytest

from tests.rules_http import fake_clock, make_handler, rules_json

pytestmark = pytest.mark.usefixtures("fresh_agent_singleton")

_INTERVAL = 300


@pytest.mark.asyncio
async def test_a_401_keeps_the_polling_cadence_and_a_fixed_key_restores_rules() -> None:
    key_is_valid = [False]
    polled_at: list[float] = []
    clock = [1000.0]

    def saas(request: httpx.Request) -> httpx.Response:
        polled_at.append(clock[0])
        if key_is_valid[0]:
            return httpx.Response(200, json=rules_json("r1", 7))
        return httpx.Response(401, json={"detail": "invalid api key"})

    handler, _seen = make_handler(saas)
    handler.config.dynamic_rule_interval = _INTERVAL
    handler._running = True
    wakes = 0
    after_rejection: list[object] = []

    async def fake_sleep(seconds: float) -> None:
        nonlocal wakes
        wakes += 1
        if wakes == 1:
            assert seconds == _INTERVAL
        if wakes == 3:
            handler._running = False
            return
        if wakes == 2:
            after_rejection.append(handler._cached_rules)
            key_is_valid[0] = True
        clock[0] += seconds

    with (
        fake_clock(clock),
        patch("guard_agent._client_loops.asyncio.sleep", fake_sleep),
    ):
        await handler._rules_loop()

    assert polled_at == [1000.0 + _INTERVAL, 1000.0 + 2 * _INTERVAL]
    assert after_rejection == [None]
    assert handler._cached_rules is not None
    assert handler._cached_rules.version == 7
    assert handler.rules_fetched == 1
