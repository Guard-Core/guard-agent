"""A send is counted as a request only when a POST went out."""

from tests.test_transport_poison_event import _event, _poison, _setup


async def test_a_flush_of_only_poison_counts_no_request_on_the_plain_path() -> None:
    host, client, _captured = _setup(False)
    await host.buffer.add_event(_poison(False))

    await host._flush_events()

    assert client.post.await_count == 0
    assert host.transport.requests_sent == 0
    assert host.transport.items_dropped_permanently == 1


async def test_a_flush_that_posts_still_counts_its_request() -> None:
    host, client, _captured = _setup(False)
    await host.buffer.add_event(_event("a"))
    await host.buffer.add_event(_poison(False))

    await host._flush_events()

    assert client.post.await_count == 1
    assert host.transport.requests_sent == 1
