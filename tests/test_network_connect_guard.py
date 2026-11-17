import socket

import pytest

from tests import conftest


def _recording_lowest_layer(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    reached: list[object] = []
    monkeypatch.setattr(
        conftest, "_real_connect", lambda _self, address: reached.append(address)
    )
    monkeypatch.setattr(
        conftest, "_real_connect_ex", lambda _self, address: reached.append(address)
    )
    return reached


def _a_socket_for(address: tuple[object, ...]) -> socket.socket:
    family = socket.AF_INET6 if ":" in str(address[0]) else socket.AF_INET
    return socket.socket(family)


def test_a_connect_outside_loopback_is_refused_and_recorded() -> None:
    with socket.socket() as sock:
        with pytest.raises(OSError, match="outside loopback"):
            sock.connect(("203.0.113.7", 443))
    recorded = conftest._NETWORK_VIOLATIONS.copy()
    conftest._NETWORK_VIOLATIONS.clear()
    assert len(recorded) == 1
    assert "203.0.113.7" in recorded[0]


def test_connect_ex_outside_loopback_is_refused_and_recorded() -> None:
    with socket.socket(socket.AF_INET6) as sock:
        with pytest.raises(OSError, match="outside loopback"):
            sock.connect_ex(("2001:db8::1", 443, 0, 0))
    recorded = conftest._NETWORK_VIOLATIONS.copy()
    conftest._NETWORK_VIOLATIONS.clear()
    assert len(recorded) == 1


def test_a_connect_to_loopback_is_allowed() -> None:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.socket() as client:
            client.connect(server.getsockname())
    assert not conftest._NETWORK_VIOLATIONS


_LOOPBACK_FORMS_OF_6379 = [
    ("localhost", 6379),
    ("LOCALHOST", 6379),
    ("localhost.localdomain", 6379),
    ("127.0.0.1", 6379),
    ("127.0.0.2", 6379),
    ("127.255.255.254", 6379),
    ("::1", 6379, 0, 0),
    ("::ffff:127.0.0.1", 6379, 0, 0),
    ("::ffff:127.0.0.2", 6379, 0, 0),
]


@pytest.mark.parametrize("address", _LOOPBACK_FORMS_OF_6379)
def test_every_loopback_form_of_port_6379_is_refused_before_the_lowest_layer(
    address: tuple[object, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    reached = _recording_lowest_layer(monkeypatch)
    conftest._NETWORK_VIOLATIONS.clear()
    try:
        with _a_socket_for(address) as client:
            with pytest.raises(OSError, match="host Redis|outside loopback"):
                client.connect(address)
            with pytest.raises(OSError, match="host Redis|outside loopback"):
                client.connect_ex(address)
    finally:
        conftest._NETWORK_VIOLATIONS.clear()
    assert reached == []


@pytest.mark.parametrize("address", [("127.0.0.2", 6538), ("::1", 6538, 0, 0)])
def test_a_loopback_address_on_another_port_reaches_the_lowest_layer(
    address: tuple[object, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    reached = _recording_lowest_layer(monkeypatch)
    conftest._NETWORK_VIOLATIONS.clear()
    try:
        with _a_socket_for(address) as client:
            client.connect(address)
    finally:
        conftest._NETWORK_VIOLATIONS.clear()
    assert reached == [address]


def test_another_host_on_port_6379_is_refused_as_outside_loopback_not_as_host_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reached = _recording_lowest_layer(monkeypatch)
    conftest._NETWORK_VIOLATIONS.clear()
    try:
        with socket.socket() as client:
            with pytest.raises(OSError, match="outside loopback"):
                client.connect(("192.0.2.1", 6379))
    finally:
        conftest._NETWORK_VIOLATIONS.clear()
    assert reached == []


def test_a_loopback_connection_on_another_port_reaches_the_lowest_layer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        reached = _recording_lowest_layer(monkeypatch)
        conftest._NETWORK_VIOLATIONS.clear()
        try:
            with socket.socket() as client:
                client.connect(server.getsockname())
        finally:
            conftest._NETWORK_VIOLATIONS.clear()
    assert len(reached) == 1
