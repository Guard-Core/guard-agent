# Redis Persistence

## Wiring

`GuardAgentHandler.initialize_redis(redis_handler)` stores the handler and calls `EventBuffer.initialize_redis`, which writes this buffer's liveness key, attaches the handler, starts the liveness task and adopts the items of dead instances (see Liveness and Recovery). Each buffer persists under its own instance id (`EventBuffer.instance_id`, logged at start), so a worker never loads what a live worker still holds. The handler accepts any object implementing `RedisHandlerProtocol` (guard-core's `redis_handler` is the canonical implementation).

## Write Path

On `add_event` / `add_metric`, after appending to the in-memory deque, the buffer persists the item to Redis:

* Key: `event_<time_ns()>_<uuid4 hex[:8]>` (events) or `metric_<time_ns()>_<uuid4 hex[:8]>` (metrics), namespaced per buffer instance under `agent_events:<instance_id>` / `agent_metrics:<instance_id>`.
* Value: `safe_json_serialize(item.model_dump())`.
* TTL: `3600` seconds.
* The buffer records the short key on the item via `id(item)` for later confirmation.

A persist failure increments `redis_persist_failures` and logs a WARNING; the item still lives in the in-memory buffer (durability degraded, not lost).

## Liveness and Recovery

Each buffer writes `agent_alive:<instance_id>` (value `1`, TTL 30 seconds) before it starts persisting and refreshes it every 10 seconds from a task of its own that does nothing else, so a flush or a send that runs for minutes never lets it lapse. `stop()` deletes it after the last flush and the persist drain, which is when what stayed unsent becomes adoptable.

At start the buffer lists the other instances' persisted keys and adopts the items of every instance that has no liveness key, with no call from you; a live instance's items are never touched. One more pass runs 40 seconds after start, as a task of its own, for an instance that died just before.

Adoption moves the item with one atomic `RENAME` of the source key to this instance's namespace, on the raw client that `get_connection()` yields (guard-core's handler yields a `redis.asyncio` client from an async context manager). The loser of a race gets "no such key" and skips the item, so two adopters never both keep it. When the `RENAME` raises or answers nothing usable, `EXISTS` on the destination decides, since only this instance writes it. The `RENAME` keeps the key's remaining TTL, so an item stays recoverable for one hour from its first persist, whoever holds it; no `EXPIRE` is added. The path is chosen once, at `initialize_redis`: `RENAME` when `get_connection()` is an async context manager whose client has `rename`, otherwise (a custom backend without a raw client, an async `get_connection`, or a Redis Cluster that answers CROSSSLOT) the delete claim: the item is written under this instance, its source is deleted, and only the instance whose delete removed the key keeps it; on a delete that returns 0, returns None or raises the source is read again (still there: skipped; gone after a 0: another instance took it; gone after None or an exception: kept). The delete claim cannot close two cases: two processes splitting one item's copy and source at the same moment, and a delete whose answer was lost while another adopter's delete ran. An item whose key this instance already holds is never appended twice: its source is deleted and skipped.

An owner whose own key is gone (its loop was blocked past the TTL, or Redis was lost), or that has not written it for TTL minus one period by its own monotonic clock, writes it back and re-claims every item it holds with a delete: removed means the item is still its own and it is persisted again; nothing removed means another instance adopted it and it is dropped from memory, except for an item old enough to have lost its key to the one hour TTL, which is dropped only if another instance holds the same short key and otherwise kept and persisted again. A flush that takes a batch while a lapse is detected or the deadline has passed waits for that re-claim, and the transport requeues a flush's batch instead of retrying it once the deadline has passed. One HTTP attempt already in flight cannot be called back, and a failed first liveness write counts as a lapse. A crash between a successful send and the delete of its keys is sent again after a restart, as in v3.2.4; events carry an `idempotency_key` the SaaS deduplicates, metrics do not.

* `list_persisted_instances()` (on `EventBuffer`, `GuardAgentHandler` and `SyncGuardAgentHandler`) returns `{instance_id: {"events": n, "metrics": m}}` for every other instance on that Redis, live ones included. It changes nothing.
* `recover_orphaned_instance(instance_id)` adopts that instance's events and metrics the same way, whether or not its key is alive: each is moved to this instance, appended to the in-memory deque and tracked for confirmation. It returns the adopted `(events, metrics)`; this instance's own id adopts nothing.

Listing goes through the handler's `keys()`, limited to one namespace; guard-core's handler implements `keys()` with SCAN, and the agent never issues KEYS itself. Keys written by agent v3.2.4 and earlier (`agent_events:<key>`, no instance id) are not adopted, because a v3.2.4 worker still running in a rolling upgrade holds them; they expire after one hour.

## Delete Path (Success Only)

`flush_events_with_keys` / `flush_metrics_with_keys` pop the items and their keys out of the buffer and return both. The handler calls `transport.send_events` / `send_metrics`:

* `True` (accepted or permanently dropped) → `confirm_event_redis_keys` / `confirm_metric_redis_keys` deletes the Redis keys. The items are gone everywhere.
* `False` (transient failure) → `requeue_events_in_memory` / `requeue_metrics_in_memory` pushes the items back to the front of the deque and re-associates the Redis keys. The Redis keys are retained for the next retry or for explicit recovery.

Redis keys are never deleted on failure. The 3600s TTL is the only failure-case expiry, bounding how long an un-flushed item survives a downed SaaS.

## Clear

`clear_buffer()` wipes both in-memory deques and deletes the `agent_events:<instance_id>:*` / `agent_metrics:<instance_id>:*` keys of this instance only; another worker's persisted items are untouched. Use only when you intend to lose pending telemetry.
