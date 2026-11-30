Release Notes
=============

___

Unreleased
----------

- **Fixed** - **Every shipped dependency declares a lower bound with no known advisory.** The base install declares `cryptography>=50.0.0` (the first release with no advisory), `httpx>=0.27.0` and `pydantic>=2.12.0`, and the `redis` extra `redis>=5.0.1` (none had a lower bound). The suite passes with every direct dependency at its floor on Python 3.10 and 3.11, and the CVE gate scans these floors with no open advisory. An install pinned below `cryptography` 50.0.0 must move up to it. `semgrep` leaves the `dev` extra and `make semgrep` runs it from its own isolated tool environment (`uvx --from 'semgrep>=1.100,<2' semgrep`), so its `mcp` and `opentelemetry-api` pins no longer enter the lock and the five suppressions for them are gone.
- **Fixed** - **A batch that can never be serialized is dropped instead of retried at every flush (release note, behavior change).** With encryption on, a batch whose encrypted body failed to serialize used to return a transient failure, so it was requeued and failed again at every flush with an error log and an `on_error` call each time. The agent now drops that batch as a permanent rejection (counted in `items_dropped_permanently`, one warning naming the cause and the item count), never requeues it, and still fires `on_error` with the stage `encryption`. A missing encryptor is a configuration error logged once per run, and any other encryption failure once per 300 seconds, with `on_error` firing at the same rate as the log. These batches stay queued (Redis keeps them until the 3600 second TTL, so a corrected key recovers them after a restart).
- **Fixed** - **One event that cannot be serialized no longer holds its batch or the events behind it (release note, behavior change).** The flush sends the whole buffer as one batch, so a single event with a field that cannot be serialized (an object the encrypted path rejects, or a self-referencing value) used to keep every event in the batch queued and failing again at each flush. When a batch fails to serialize, the agent now checks each event with the serializer its send path uses (a clean batch is serialized once, as before), drops only the event that cannot be serialized (counted in `items_dropped_permanently`, one warning with the cause and the count), and sends the rest. `on_error` fires with the stage `encryption` when encryption is on and `transport_send` otherwise, and a payload that cannot be serialized inside the encryptor now raises `SerializationError` instead of `EncryptionError`.
- **Fixed** - **A dropped poison item is counted once, and any serializer failure makes an item poison (release note, behavior change).** When the re-send after an isolation failed transiently (a 503), the flush requeued its original list, poison item included, so the next flush dropped it again and counted it twice. The transport now tells the flush which items it dropped, whatever the send's outcome (the public `send_events` and `send_metrics` still return a bool and never change the list they are given), and the flush requeues only the others, deletes the dropped items' Redis keys and counts them in `events_failed` or `metrics_failed` once. An item is now poison when dumping or serializing it raises any exception (a `RecursionError` from a deeply nested value, an exception raised by a pydantic serializer; a `MemoryError` is not a verdict on the item and keeps the batch handling), where only `TypeError` and `ValueError` counted before and the rest kept every event of the batch queued at each flush. The isolation also covers metrics, so one poison metric no longer drops its good neighbours. A failure that no single item explains keeps its previous handling.
- **Fixed** - **A dropped poison item is never counted twice, across a cancellation, a restart or a 413 split (release note, behavior change).** The flush now owns a list the transport fills at the moment of each drop, so an exception after a drop (a cancelled flush included) no longer requeues the dropped item or counts it again: the flush removes it from the requeue, counts it in `events_failed` or `metrics_failed` once and deletes its Redis key, the delete shielded from a second cancellation. An item the agent finds unserializable before the POST starts has its Redis key deleted before the network send, so a restart after a cancellation recovers only the events still owed. A 413 that splits a batch sends each half through the same path, so an item dropped inside one half (a poison item, a permanent rejection or a single item over the size cap) stays dropped when the other half fails and the batch is requeued. The public `send_events` and `send_metrics` still return a bool and never change the list they are given.
- **Fixed** - **A flush that sent nothing is no longer counted as a sent request (release note, behavior change).** When every event of a plain flush was poison and there were no metrics, the transport answered success without a POST and still added one to `requests_sent`. It now answers the same success and counts no request, so `requests_sent` counts only requests that went out.
- **Fixed** - **Each flush counts its own drops, and a delivered batch is counted before a cancellation can land (release note, behavior change).** A flush used to read the transport's shared drop counter, so another flush's drops (a poison event while a metrics flush was in its POST, a server answer for another batch) were counted against it, and a server answer reporting more dropped events than were sent made `events_sent` negative. Each flush now owns the drops made while it sends, split per kind, and `events_sent` and `metrics_sent` never go below zero. A cancellation after the server accepted a batch used to leave its events uncounted with their Redis keys unconfirmed, so a restart replayed them; the count is now made before the first await that can be cancelled and the key delete is shielded.
- **Fixed** - **A restarted agent recovers the unsent events and metrics of a crashed one, and sends each once (release note, behavior change).** The agent in this release could not recover anything after a crash or restart: the items a dead instance left in Redis sat there until their 3600 second TTL, because nothing called `recover_orphaned_instance()`, and v3.2.4's load of every key had double-sent whatever a live worker still held. Each buffer now keeps `agent_alive:<instance_id>` fresh from its own task (every 10 seconds, expiring after 30, whatever a flush or a send is doing) and writes it before it starts persisting. At start the buffer adopts, with no call from you, the persisted events and metrics of every other instance that has no liveness key, and never those of a live one; one more pass runs 40 seconds after start for an instance that died just before. An item is moved with one atomic `RENAME` on the handler's raw client (guard-core's handler provides one) and the loser of a race skips it, so two workers starting together never both send it; a handler without a raw client, or a Redis Cluster, keeps a delete claim that cannot close two processes splitting one item's copy and source. An adopter writes `agent_adopted:<dead id>` before it moves anything. An owner that finds its own key gone, or has not refreshed it for 20 seconds, re-claims what it holds before it sends: a key that is gone counts as adopted (and the item is dropped) only when that marker exists, otherwise Redis lost it (a restart, an eviction) and the item is kept and persisted again. When Redis cannot be reached for the re-claim the agent keeps sending, every item with no Redis key and every persisted event, and holds only the persisted metrics until Redis answers; the keys of what it sent are deleted then. The 40 second pass runs as a task of its own, and a failed first liveness write counts as a lapse. `stop()` deletes the key after its last flush, so what stayed unsent is adopted at the next start. Items a v3.2.4 process left under the old namespace (`agent_events:<key>`, no instance id) are not adopted after the upgrade, and a v3.2.4 worker still running in a rolling upgrade still holds them: they expire after one hour. The Redis cost is one read and one write of the liveness key per 10 seconds per process, two key listings and one read per other instance at start, and per adopted item one read and one rename, plus one marker write per adopted instance and one marker delete when its owner settles.

Behavior changes since v3.2.4
-----------------------------

### Changed

- **With encryption on, agent status goes to `/api/v1/status/encrypted` and every batch is encrypted once, before the retry loop (release note, behavior change).** The encrypted status post used to go to the plain `/api/v1/status` URL, so an encryption-mandatory project never received agent status; the encrypted URL map now sends events and metrics to `/api/v1/events/encrypted` and status to `/api/v1/status/encrypted`, and the encrypted body carries the `EncryptedTelemetryRequest` shape (`encrypted_payload`, `batch_id`, `agent_version`, `guard_version`, `guard_core_version`) whose payload decrypts to the same `AgentStatus` dump the plain route accepts (`batch_id` is a log field on the status route, never read there). The encrypted payload is also built once per batch, before the retry loop: re-encrypting per attempt minted a fresh AES-GCM nonce per retry and defeated the server's replay protection, while now every retry resends a byte-identical `encrypted_payload`. The body is kept for the batch's attempts and dropped once the batch is accepted or given up; a confirmed duplicate still answers 200 and is accepted, and a 429 with `Retry-After` resends the identical body after the wait. A batch whose encrypted body cannot be built (encryptor missing, encryption or serialization error) is aborted at once with no futile re-encryption retries, and such local crypto failures no longer count against the circuit breaker.
- **A 403 and a 401 are permanent rejections (release note, behavior change).** A 403 from the ingestion API (an encrypted-only project refusing a plain batch, a source IP outside the project allowlist) used to raise a bare `Exception('Authentication failed: 403')`, so the agent retried the batch on every flush and kept it queued forever. It is now treated like a 400: the status and the server's reason are logged (bounded, never the batch), the batch is dropped and counted in `events_failed`, `on_error` fires with the `transport_send` stage and a `PermanentClientError` whose `status_code` is 403, and the agent keeps running. A 401 (an invalid key or a payload signature mismatch) is dropped the same way, logged once per 5 minutes, and fires `on_error` with the stage `transport_auth_rejected` and an `AuthenticationRejectedError`; later batches still go out, so a corrected key recovers at once. A 429 still honors `Retry-After`.
- **Dependency lock and supply chain.** The lock moves `certifi` to 2026.10.18 (the emSign root removal) and resolves `tornado` 6.6 on Python 3.11 and later. Advisories with no lockable fix (`mcp` and `opentelemetry-api`, both reachable only through the dev-only `semgrep`; `tornado` 6.5.10 on Python 3.10, where 6.6 does not install) are suppressed per advisory in `osv-scanner.toml` with a reason and an expiry. A new CVE gate (`cve-scan.yml`, run on every pull request, push, daily and before a release) fails on any open advisory in the lock, in the declared dependency floors and in the published image, and every workflow action and tool install is pinned to a commit or version.
- **`DynamicRules.emergency_whitelist_only` now defaults to `True`.** A rules payload that does not carry the field now keeps a lockdown on instead of lifting it. Operators who relied on the old default of `False` must send `emergency_whitelist_only: false` explicitly. No upgrade weakens a lockdown, and the engines and agents of every family share this default.
- **`DynamicRules.ttl` is clamped into 60..86400 seconds and a `null` ttl reads as 300.** The default is unchanged at 300. A value outside the range is moved to the nearest bound instead of being kept as sent, and the ttl is also the offline grace period for the cached rules.
- **The `block` overflow policy no longer waits indefinitely.** A full buffer under `buffer_overflow_policy="block"` now waits at most `buffer_block_timeout` seconds (new `AgentConfig` field, default 1.0) and then drops the new entry with a sampled warning, so an unreachable agent cannot hang the request path.
- **Rule fetches and status calls have their own rate budgets.** Rule fetches and status each get 10 calls per 60 seconds, telemetry keeps 100 per 60 seconds. On the rules path a limiter wait no longer consumes a retry attempt, and a permanently rejected rules GET (a 4xx the server will not change) is no longer retried.
- **Wrong-shape payloads raise `TypeError`, a missing Redis handler or HTTP client raises `GuardAgentError`.** These guards were `assert` statements that vanish under `python -O`, and the client initialization failure was a bare `Exception`. The dispatch path still catches them, so a malformed batch fails the same way. Code that caught `AssertionError` or matched on the bare `Exception` type must catch `TypeError` or `GuardAgentError`.
- **`on_error` and `SecurityEvent.metadata` are typed `dict[str, object]` instead of `dict[str, Any]`.** Runtime behavior is unchanged. Type checkers now require narrowing a value before use.
- **A rules response is held only when it is a rule set.** A 200 JSON body must carry a string `rule_id` and an integer `version`; an error shape such as `{"success": false, "errors": [...]}` is logged and ignored, and the rules held so far stay in force, instead of becoming a default rule set that later polls reported as `last_rule_id=default-rule`.
- **`stop()` cancels and awaits the in-flight rules request** before it closes the transport, so a shutdown no longer leaves the shared request running against a closed client.
- **A sync Redis handler method that returns an awaitable is awaited.** A plain function whose result is a coroutine is classified as sync and used to store the un-awaited coroutine; the wrapper now awaits it.
- **`typing-extensions` needs 4.10.0 or newer** (`TypeIs`), where the dependency had no floor.
- **The install id is stored once, atomically, and an override is checked like a stored id.** Several processes resolving a missing install id at the same moment each returned their own id and only the last write survived; the first write now goes to a temp file that is linked into place only if nothing is there yet, a loser reads the winner's id, and every concurrent caller returns the one stored id. An `install_id` override that is not a lowercase UUID 4 is ignored with one WARNING (`install_id.override_invalid`) instead of being sent as the `X-Agent-Install-Id` header.
- **`SyncGuardAgentHandler.stop()` closes its event loop** once the loop thread has ended, so a stopped handler no longer leaves an unclosed event loop (a `ResourceWarning` at garbage collection).
- **`events_failed` counts events lost for good, and status and health follow current delivery.** A batch requeued after a failed send used to be added to `events_failed` again on every failed flush, so ten events delivered after three failed flushes read as 30 failed and a lifetime failure rate kept `health_check()` False and `get_status()` degraded after recovery. `events_failed` and `metrics_failed` now count only items the transport dropped permanently (a permanent 4xx rejection or a single item over the size cap) and `events_sent` no longer counts them; `get_status()` reports `degraded` with "Delivery is failing: N consecutive flush failure(s)" while the last flush failed, and `health_check()` is False after 3 consecutive failed flushes and healthy again after the first flush that delivers.
- **`AgentConfig` refuses out-of-range numbers.** `buffer_size`, `flush_interval`, `timeout` and `backoff_factor` must be greater than 0, `retry_attempts` and `compression_threshold` at least 0, `max_concurrent_flushes` at least 1 and `high_watermark_ratio` in (0, 1], the bounds the TypeScript agent enforces in `validateAgentConfig`. The first five used to be checked only when a handler was constructed; every documented default passes.
- **`setup_agent_logging` reference updated** (the `references/logging.md` skill file) for the handler ownership and `log_file` behavior of the previous entry.
- **A 2xx answer without a JSON object body is counted as delivered, not re-sent.** The ingestion API answers an accepted batch with a `TelemetryResponse` or `HeartbeatResponse` object, so a 200 whose body is empty, `{}`, not JSON or not an object can only come from something in between. The agent used to treat it as "retry now" and POSTed the batch `retry_attempts + 1` times back to back, then requeued it for the next flush. It now counts the batch as delivered and logs one WARNING per transport naming the odd body. A body with `success: false` or `errors` is still a partial failure, and a rules GET answered 200 without a JSON object now sleeps the configured backoff between its attempts instead of repeating at once.
- **The install id never stops the agent from starting, and only an id the agent wrote is trusted.** When the home directory cannot be resolved, created or read, the agent keeps an in-memory install id for the process and logs one WARNING, where construction used to raise. A stored value that is not a lowercase UUID 4 (a multi-line or hand-edited file, which httpx refuses to send as the `X-Agent-Install-Id` header) is replaced with a new id, written back to the file, and logged as one WARNING.
- **`JsonFormatter` keeps `exc_info` and `stack_info`.** A record logged with `logger.exception(...)` now carries an `exception` key with the traceback, and a record with `stack_info` a `stack` key, as the text format already printed them. Records without either are unchanged.
- **`setup_agent_logging` leaves handlers it did not attach alone.** `reconfigure=True` used to close and remove every handler on the `guard_agent` logger, including a host's; it now removes only the agent's own. With a host handler present, the agent adds no console handler of its own, and a `log_file` is honored in both modes (a file handler is added once) where `reconfigure=False` used to ignore it.
- **Persisted events and metrics are kept per agent instance, and another instance's are loaded only when that instance is dead or on request.** Every buffer instance gets its own id (`EventBuffer.instance_id`, logged at start) and persists under `agent_events:<id>` and `agent_metrics:<id>`. A worker that starts later no longer loads, and so no longer sends a second time, the events another worker still holds, `clear_buffer()` deletes only its own keys, and the listing behind it is limited to one namespace (through the handler's `keys()`, which guard-core implements with SCAN; the agent never issues KEYS itself). The v3.2.4 startup load of every key is gone: a starting buffer adopts only the items of an instance whose liveness key is gone (the entry on restart recovery above), `recover_orphaned_instance(instance_id)` (also on `GuardAgentHandler` and `SyncGuardAgentHandler`) adopts a named instance on request, and `list_persisted_instances()` lists the other ids with their counts. Keys written by v3.2.4 and earlier (`agent_events:<key>`) expire on their own after one hour and are not recovered.
- **A batch the SaaS refuses for quota is dropped after the retry limit, and events the SaaS drops for their timestamp count as lost.** The ingestion API answers a batch of a project over its event quota with HTTP 200, `success: false` and `quota_exceeded: true`. The agent used to requeue it on every flush for good and, once the buffer was full, evict newer events to keep it. It now backs off as for any failed flush and drops the batch once `retry_attempts + 1` flushes in a row were refused for quota, counting the items in `events_failed` / `metrics_failed` and deleting their Redis keys. Events answered with `events_dropped_invalid_timestamp` (older than the SaaS window) were counted as sent; they now count in `events_failed`, not `events_sent`.
- **`AgentConfig.api_key` refuses an empty key and a key under 10 characters at construction.** Only a handler construction checked it before; the TypeScript, Go, Rust and PHP agents refuse it when their config is resolved. A config built around the model check (`model_construct`) is still refused by the handler.
- **A stopped `SyncGuardAgentHandler` releases its singleton.** `stop()` clears the sync singleton and the async handler it wrapped, so `SyncGuardAgentHandler(config)` and `guard_agent(config)` after a stop build a working agent where they used to return the stopped one.
- **`SecurityEvent.route_template`.** A new optional field, `str | None = None`, carries the route template the engine resolved for the request (for example `/orgs/{org}/old/{year}/`), so the SaaS no longer guesses which path segments are identifiers. It is sent in the event payload next to `endpoint`; an event without one sends `null`. An older SaaS keeps accepting the payload because `SecurityEvent` allows extra fields, and rows from agents that do not send it keep the endpoint-based form.
- **`RedisHandlerProtocol.keys()` and `SyncRedisHandlerProtocol.keys()` document that an implementation iterates with SCAN and never sends KEYS.** The agent sends no Redis command itself; it calls the handler's `keys()`, which guard-core implements with `scan_iter`. Docstring only, no signature change.
- **A call on a stopped `SyncGuardAgentHandler` closes its coroutine before raising.** `send_event`, `send_metric` and the other sync methods built the coroutine, then failed to schedule it on the closed loop and left it un-awaited (a `RuntimeWarning` at garbage collection, an error under `-W error`). They still raise `RuntimeError`.
- **`stop()` has a bounded last flush.** The flush `stop()` runs sent every batch through the full retry and backoff loop: against a refused endpoint it took 14.6 s and against a black hole about 64 s. It now sends each batch once, without retries, backoff or limiter waits, inside an overall deadline of `AgentConfig.stop_timeout` seconds (new field, default 5.0). What is still unsent after the attempt or the deadline stays in Redis when it is configured (one WARNING names the buffer instance for `recover_orphaned_instance()`), and is counted in `events_failed` / `metrics_failed` with one WARNING otherwise.
- **`AgentHandlerProtocol` declares `get_stats()`.** The engine's protocol declares the sync `get_stats()` and the agent's declared only the async `get_status()`; both exist on the handler and the engine calls both, so the agent's protocol now declares both. A custom handler that satisfies the protocol must provide `get_stats()` (release note, behavior change).

### Added

- **Conditional rules polling.** The agent sends `If-None-Match` and `last_rule_id` / `last_rule_version` on the rules GET and treats a 304 as unchanged. The rules are also checked on every call with one shared in-flight request, and the cached rules are served when a fetch fails.
- **`AgentStatus.rules_stale` and `AgentStatus.rules_last_checked`.** `rules_stale` is true when the SaaS has failed for longer than the rules ttl.
- **`DynamicRules.is_platform_default`**, which the SaaS sends on its platform default rule shape and which the model used to drop.
- **Event types** `ip_ban_refused`, `ip_ban_evicted`, `behavior_bucket_evicted`, `auth_verifier_error` and `response_body_unavailable` are accepted in `KNOWN_EVENT_TYPES`.
- **`SyncRedisHandlerProtocol`**, exported from `guard_agent`. `SyncGuardAgentHandler` now drives the sync engine's Redis handler without awaiting it.
- **Python 3.15 support** (`requires-python` is now `>=3.10,<3.16`).

### Fixed

- **`TransportProtocol` and `BufferProtocol` declare every member the agent calls, so a custom transport or buffer written to the protocols alone runs `start()`, `stop()` and `get_stats()`.** `agent.start()` awaits `transport.initialize()` and `buffer.start_auto_flush()`, `agent.stop()` awaits `buffer.stop_auto_flush()` and `transport.close()`, `agent.get_stats()` and the status read `buffer.get_stats()`, and `initialize_redis`, `list_persisted_instances`, `recover_orphaned_instance`, `redis_handler` and `instance_id` are read off the buffer, but the protocols declared none of them, so an object that implemented every member of a protocol failed with `AttributeError`. `TransportProtocol` now declares `initialize` and `close`, `BufferProtocol` declares those members, `HTTPTransport` and `EventBuffer` satisfy both, and a test builds a transport and a buffer from the protocols' members alone and runs `start()`, `stop()`, `get_stats()`, `get_status()` and the recovery calls on them. The `docs/index.md` custom transport example implements `initialize` and `close`.

- **`TransportProtocol` declares `get_stats`, so a custom transport written to the protocol works with `agent.get_stats()`.** `agent.get_stats()`, `agent.get_status()` and `agent.health_check()` read the transport's statistics (`circuit_breaker_state` is required, `"OPEN"` marks the agent degraded), but the protocol did not declare `get_stats`, so a transport that implemented every method of the protocol failed with `AttributeError: 'CustomTransport' object has no attribute 'get_stats'`. The protocol now declares `get_stats() -> dict[str, JsonValue]`, `HTTPTransport` satisfies it, `JsonValue` is exported from `guard_agent` for the annotation, and a test builds a transport from the protocol's members alone and calls `agent.get_stats()`. The `docs/index.md` example and the `get_stats` signatures of `docs/api/overview.md` match.

- **Every shipped Markdown example and stated default matches the 5.0.0 API, and a test keeps it true.** `tests/test_markdown_python_blocks.py` parses every Python block of the README, `docs/` and the packaged skill file, runs the blocks of each file one after another in a sandbox with no network (under one running event loop for a page that awaits), checks every guard-agent and guard-core import, call, keyword and attribute against the installed objects, compares every default a table or bullet states with `AgentConfig`, and checks the signature and model listings. It failed on the old pages, and the pages now show what the agent accepts: an `api_key` placeholder of at least 10 characters (`AgentConfig` refuses `"sk-..."`), no `SecurityMiddleware.configure_cors` (CORS is configured through `SecurityConfig`), a `CustomTransport` example with the `get_stats()` that `agent.get_stats()` calls on the transport (the custom transport no longer replaces the transport that the circuit breaker example reads), the FastAPI `lifespan` hook in place of the deprecated `@app.on_event`, a geo source for `block_countries`, and Python 3.10 to 3.15 in the contributing guide.
- **`buffer_overflow_policy="raise"` now reaches the caller.** `send_event` and `send_metric` caught every exception, so the `BufferFullError` the policy raises never left them and the documented policy did nothing. It now propagates from `send_event`, `send_metric` and their sync wrappers; the `drop` and `block` policies and every other failure are unchanged. Under guard-core a send never fails a request, because the engine guards every send site and logs the error, so the policy is for code that calls the agent directly (release note, behavior change).

- **Redaction reaches bytes values.** `sanitize_headers` returned a `bytes` value untouched, and the JSON encoder then wrote its `b'...'` text with every secret in it, so a request body held as bytes in `SecurityEvent.metadata` was sent unredacted. A `bytes`, `bytearray` or `memoryview` value is now decoded as UTF-8 (invalid bytes replaced, as for a bytes key) and redacted like the same text, and it comes out as text. Metric tags are `dict[str, str]`, so bytes cannot reach them (release note, behavior change).

- **The `fastapi-guard-agent` alias installs guard-agent 4.x.** Version 1.4.0 of the alias depends on `guard-agent>=4.0.0,<5.0.0`. The last published alias, 1.2.0, pins `guard-agent>=2.0.0,<3.0.0` (1.3.0 was prepared but never published), so an install through the old name resolved to guard-agent 2.x. `make bump-version` now moves the alias's range to the new agent major and bumps the alias version, and a test keeps the range admitting this agent and excluding the next major. The README and docs state the new range (release note, behavior change).

### If you stay on guard-core 4.x

Guard-agent 4.0.0 has no guard-core runtime requirement, so a guard-core 4.x install keeps working and takes these changes from the agent alone.

- **A full `block` buffer no longer hangs the request path.** With `agent_buffer_overflow_policy="block"` (which guard-core 4.x passes through), the agent waits at most 1.0 second for space and then drops the new entry with a sampled warning. guard-core 4.x does not forward `buffer_block_timeout`, so the 1.0 default applies unless you build the `AgentConfig` yourself.
- **The rules `ttl` is clamped into 60..86400 seconds and `null` reads as 300.** The agent uses it only as the staleness threshold: past it, the rules count as stale while the agent keeps serving them; nothing expires the held rules on `ttl`. guard-core 4.x does not read `ttl` itself.
- **`DynamicRules.emergency_whitelist_only` defaults to `True`.** Of the emergency fields, guard-core 4.x reads only `emergency_mode` and `emergency_whitelist`, so its lockdown behavior does not change. The new default is visible to code that reads the rules from the agent directly.
- **Rule fetches and status calls have their own rate budgets** (10 per 60 seconds each, telemetry keeps 100), a limiter wait no longer uses up a retry, and a permanently rejected rules GET is not retried.
- **Rules polling is conditional.** The agent sends `If-None-Match` and `last_rule_id` / `last_rule_version` and treats a 304 as unchanged.
- **`AgentStatus` reports `rules_stale` and `rules_last_checked`**, and the agent logs a warning at most once an hour while the rules are stale. The warning's advice to set `purge_dynamic_rules_on_start` applies to guard-core 5.0.0: guard-core 4.x has no such field and ignores it with a warning.
- **Wrong-shape payloads raise `TypeError` and a missing Redis handler or HTTP client raises `GuardAgentError`**, where `assert` statements stood before.
- **`SyncGuardAgentHandler.initialize_redis` accepts a blocking Redis handler** (`SyncRedisHandlerProtocol`), and the five event types `ip_ban_refused`, `ip_ban_evicted`, `behavior_bucket_evicted`, `auth_verifier_error` and `response_body_unavailable` are in `KNOWN_EVENT_TYPES`.
- **Python 3.15 is supported** (`requires-python` is `>=3.10,<3.16`).

___

v3.2.4 (2026-10-15)
-------------------

Redis persistence off the request path
--------------------------------------

Persisting events and metrics to Redis no longer happens under the buffer lock. The in-memory append stays on the request path and the Redis write runs as a tracked background task that `stop_auto_flush` drains, so a slow or failing Redis no longer delays requests. A Redis failure can no longer re-enter persistence, which removes a deadlock that blocked every later `send_event` once Redis started failing. In-flight writes are capped at `buffer_size`: past the cap an item stays in memory only, counts as a persist failure, and one warning is logged per backlog episode. Items flushed or evicted before their write starts are never written, and a failed write no longer leaves tracking state behind. Unpadded base64url project keys are accepted, and the startup encryption error now includes the underlying cause. Lockstep release with the agent family at 3.2.4.

___

v3.2.3 (2026-10-12)
-------------------

Version reporting fix
---------------------

The 3.2.2 wheel shipped `guard_agent/_version.py` at 3.2.1, so 3.2.2 installs reported 3.2.1 to the Guard SaaS. Every version location now reads 3.2.3. Lockstep release with the agent family at 3.2.3.

___

v3.2.2 (2026-10-08)
-------------------

Guard-Core org migration
------------------------

Metadata release: PyPI project URLs, the docs canonical domain, and all repository links moved to the Guard-Core org. No code changes.

___

v3.2.1 (2026-10-07)
-------------------

The lockstep release: version alignment with the engines at 4.3.1 (v3.2.1)
--------------------------------------------------------------------------

No agent behavior changes. Shipped so the agents family moves in lockstep with the engines at 4.3.1 while guard-agent-ts carries the js/polynomial-redos fix (linear `stripTrailingSlashes` replacing anchored quantifier regexes in `config.ts`/`transport.ts`, CodeQL HIGH).

___

v3.2.0 (2026-10-01)
-------------------

Buildable dev resolution, Slack-free CI, and an enforced 100% coverage gate (v3.2.0)
------------------------------------------------------------------------------------

### Fixed

- **`guard-agent[dev]` installs resolve again (#65).** The repo commits no uv.lock, so every `uv sync --extra dev` re-resolves fresh; with fastapi in the dev extra, that fresh resolution backtracked semgrep all the way to 0.86.3, whose sdist `setup.py` aborts without a system semgrep-core binary. That broke `guard-agent[dev]` installs in guard-agent's own CI and in the guard-core ecosystem-gate consumer jobs, and shipped in the 3.1.0 metadata. semgrep is now floored at `>=1.100,<2`, so resolution lands on a wheel release (1.178.0) and the dev extra installs cleanly again.

### Changed

- **CI no longer posts Slack notifications (#64).** The Slack notification steps were removed from ci.yml, code-ql.yml, docs.yml, release-shim.yml, release.yml and scheduled-lint.yml.
- **The 100% coverage gate is now enforced in CI (#64).** The test job runs pytest with `--cov-fail-under=100`, so a coverage regression fails the build instead of only being reported; this matches the project's 100%-coverage target.
- **github/codeql-action bumped from 4.38.1 to 4.38.2 (#63).**

___

v3.1.0 (2026-09-27)
-------------------

The parity release: agent feature surface locked across all four language ports (v3.1.0)
----------------------------------------------------------------------------------------

### About this release

- **This is the parity release for the Guard agent family.** The 3.1.0 wave (Python, TypeScript, Go, PHP, Rust) ships the same feature surface in every port. Note: the earlier 4.1.0 family tags were a version-accuracy error and were yanked/unpublished; 3.1.0 is the correct version for this train.
- The conformance corpus (219 cases, spec 4.1.0) validates the shared surface across the ports.

### Added (3.0.2 -> 3.1.0 feature list)

- **AES-256-GCM encrypted ingest.** Event batches can be encrypted end to end with an AES-256-GCM key; the server decrypts after transport-level TLS, so batch contents are opaque to intermediaries even on the wire.
- **Sensitive-header redaction.** Authorization, Cookie, Set-Cookie, and other configured sensitive headers are redacted at ingest and again at egress, so secrets never leave the process in plaintext form.
- **Dynamic rules.** The agent polls the guard-core server for dynamic rate-limit and ban rules on a configurable interval and enforces them locally, emitting `dynamic_rule_applied`, `dynamic_rule_updated`, and `dynamic_rule_violation` events.
- **Local rate limiters.** Rule-driven local rate limiting with auto-ban support, usable without a Redis round trip on every event.
- **Helpers.** Shared helpers for event construction, batching, and redaction are exported for adapter authors building custom ingest paths.

___

v3.0.2 (2026-09-23)
-------------------

Payload signatures now cover the uncompressed body (v3.0.2)
-----------------------------------------------------------

### Fixed

- **The payload signature was computed over the compressed wire body, so every compressed request failed server-side verification.** When gzip compression kicked in (payload at or above `compression_threshold` with `compression_enabled`), `X-Payload-Signature` was an HMAC over the gzipped bytes, while the server verifies after decompressing; compressed batches were therefore rejected as signature-invalid. The signature now always covers the uncompressed body, matching the server contract and all four agent ports (Go, PHP, Rust, TypeScript). Regression tests verify the signature equals the HMAC over the decompressed wire body on both the encrypted and unencrypted POST paths.
- **The package version and the reported agent version could drift apart.** The 3.0.1 release updated `pyproject.toml` but left `guard_agent/_version.py` (the "single source of truth" used for the User-Agent and `agent_version` on every batch) at 3.0.0. Both are now 3.0.2, the bump script remains the canonical way to change the version, and a new consistency test fails if the two files ever diverge again.

### Changed

- **The deprecated `fastapi-guard-agent` alias now resolves to guard-agent 3.x.** Its dependency pin was still `guard-agent>=2.0.0,<3.0.0` from the 2.0.0 rename, so installs through the alias kept resolving to 2.x after 3.0.0 shipped. The pin is now `>=3.0.0,<4.0.0` and the shim version is 1.3.0 (not published); the shim itself publishes via the manual `release-shim.yml` workflow after the main release.

___

v3.0.1 (2026-09-23)
-------------------

Partial-failure warning no longer claims Redis retention without Redis (v3.0.1)
-------------------------------------------------------------------------------

### Fixed

- **The flush loop's partial-failure warning was misleading during incidents.** When a batch was partially rejected, the warning claimed items were "requeued in memory and retained in Redis for retry" even when Redis persistence was disabled; the true disposition without Redis is the in-memory buffer only. The warning now names the backend that actually holds the requeued items, and regression tests cover both the Redis-disabled and Redis-enabled warnings.

___

v3.0.0 (2026-09-04)
-------------------

Recursive header and metadata redaction, an atomic block-policy buffer, and a maintainability split (v3.0.0)
------------------------------------------------------------------------------------------------------------

### Breaking Changes

- **`BufferProtocol.requeue_events_in_memory` and `requeue_metrics_in_memory` are now async.** A failed send's requeue now shares the same lock as every other buffer mutation, so both methods on the protocol (and on `EventBuffer`) must be awaited. A custom `BufferProtocol` implementation needs to change its signatures to `async def`; `GuardAgentHandler`'s own buffer and `FlushMixin` already call them with `await`.
- **`sanitize_headers` now redacts what it cannot safely classify instead of letting it through.** A JSON-looking string over 8192 characters, a value of a type it does not recognize (a generator, an arbitrary object), and a bytes header key that fails to decode as UTF-8 previously passed through unchanged or matched nothing; all three now become `[REDACTED]`. A payload that relied on that pass-through will see `[REDACTED]` there instead.

### Added

- **`sanitize_headers` recurses into every container and into JSON-looking strings, including a double-encoded JSON string.** Dicts, lists, tuples, sets, frozensets and JSON string bodies are all walked (up to a bounded depth), not just the top-level mapping; a JSON string whose decoded value is itself a JSON string is unwrapped and sanitized too, then re-encoded the same way.
- **`datetime`, `date`, `time`, `Decimal`, `UUID` and `Enum` values pass through unchanged.** They are legitimate scalar metadata, not unrecognized objects to redact.
- **A dataclass instance or a pydantic model passed as metadata is walked field by field, like a mapping**, via `dataclasses.asdict` / `model_dump`, instead of being collapsed to `[REDACTED]` wholesale.
- **The default `sensitive_headers` set now matches guard-core's**: `proxy-authorization` joins `authorization`, `cookie` and `x-api-key`.
- **`KNOWN_EVENT_TYPES` gained `ip_ban_failed`, `rate_limit_script_reloaded`, `pattern_anomaly_timeout`, `pattern_anomaly_statistical_anomaly` and `route_unresolved`**, aligning with guard-core 4.0.0's event catalogue. A version-gated test skips until the installed `guard_core` reaches 4.0.0 and fails on any other drift once it does.
- **`tests/test_maintainability_rank.py` enforces radon MI rank A on every module in `guard_agent`.**
- **`on_error` also fires at the flush boundary** (`stage='flush_events'` / `'flush_metrics'`), once per failed batch, with the exception and `{"batch_size": N}`, through the same `fire_error_hook` helper `HTTPTransport` uses. Previously it only fired inside the transport's own retry paths.

### Fixed

- **A bytes header key no longer bypasses the sensitive-header match.** `b"authorization"` is decoded as UTF-8 before the case-insensitive comparison instead of being stringified to the literal `"b'authorization'"`, which never matched anything.
- **The event and metric buffers each serialize their overflow-check-and-append, flush, requeue and clear through one `asyncio.Lock`.** Two concurrent `add_event` (or `add_metric`) calls at capacity could previously both evict the same slot, appending past it and orphaning the other call's Redis record; the check and the append are now one atomic step.
- **The block overflow policy waits on an `asyncio.Condition` bound to that same lock and re-checks at least once every 0.5 seconds.** A requeue after a failed send always keeps its slot (durability over a new writer), and a blocked writer no longer depends solely on an explicit signal that a send-failure backoff (up to 300 seconds) can delay past.
- **`clear_buffer` now clears the Redis-key maps along with the buffers.** Previously only the deques were cleared, so a later event or metric object could inherit a stale or foreign key once CPython reused its `id()`.
- **A Redis record is deleted on a requeue eviction and on an overflow drop without racing the buffer it was tracked against.**
- **The Makefile's `semgrep` target scans `guard_agent` with `--no-git-ignore`**, so a new, not-yet-tracked file is scanned deterministically instead of depending on git state.
- **A `BaseException` from the transport (an `asyncio.CancelledError`, not an `Exception` subclass) no longer skips the batch's requeue and failure bookkeeping.** `_flush_events`/`_flush_metrics` catch `BaseException`, requeue the popped batch and advance the failure streak and backoff before re-raising, so a cancellation still propagates but never silently drops the batch.
- **Loading persisted events/metrics from Redis at startup no longer races live `add_event`/`add_metric` traffic.** Each load now runs under its buffer's own condition lock, and forgets the oldest tracked key before its own append would otherwise evict an item past capacity, so a startup load can never orphan a Redis record or corrupt the key map racing a concurrent write.

Internal (v3.0.0)
-----------------

- `buffer.py`, `client.py` and `transport.py` were split into focused mixins (`_buffer_lifecycle`, `_buffer_overflow`, `_buffer_queue`, `_buffer_redis`; `_client_flush`, `_client_ingest`, `_client_loops`, `_client_status`; `_transport_dispatch`, `_transport_lifecycle`, `_transport_send`), each independently testable and each rank A.
- `anyio<4.15` and `semgrep` were added to the `dev` extra.

___


v2.10.0 (2026-09-01)
--------------------

Agent logs that identify themselves (v2.10.0)
---------------------------------------------

### Added

- **guard-agent log lines now carry an origin prefix.** `setup_agent_logging` attaches guard-core's standard formatter (`[guard_agent.client] 2026-09-01 12:00:00 - WARNING - ...`) to the `guard_agent` logger tree, so agent records such as `Events flush recovered after N consecutive partial failure(s)` are identifiable in hosted log viewers instead of arriving bare. It runs automatically when a `GuardAgentHandler` or `SyncGuardAgentHandler` is constructed, and the function is exported for explicit host use: `setup_agent_logging(log_file=..., log_format="json")`.
- **JSON output and an optional file sink.** `log_format="json"` emits `{"timestamp", "level", "logger", "message"}`; `log_file=...` adds a `FileHandler` alongside the console handler. A console handler is only attached when the root logger has no handlers, matching guard-core's yield-to-host contract, so records still reach host-configured logging through propagation.

### Changed

- **The automatic setup is non-destructive: hosts keep their logging configuration.** Constructing the handler attaches at most one console handler, never changes a level the host set, and never removes a host-configured file handler or formatter, no matter how many times the handler is constructed. Hosts reconfigure by calling `setup_agent_logging(...)` explicitly, which re-applies intent (agent handlers are cleared first).
- **The old async `setup_agent_logging` stub in `guard_agent.utils` is gone.** It was never called and had zero consumers across the ecosystem, and its export now points at the real implementation in `guard_agent.logging_utils`. The signature changed from `async (log_level: str)` to `(log_file: str | None, log_format: str, *, reconfigure: bool)`.

Internal (v2.10.0)
------------------

- pytest now runs with `filterwarnings = ["error"]`, so any warning, including one raised at import/collection time, fails the suite instead of passing silently.
- That escalation surfaced a real resource leak: `tests/test_adapter_fastapi.py`'s `SecurityConfig` didn't disable Redis, leaving an unclosed async Redis socket to raise a `ResourceWarning` at a later, unrelated test's garbage collection. Added `enable_redis=False`, the same fix already applied to `test_performance.py` in v2.3.0 to eliminate ResourceWarning pollution.

___

v2.9.1 (2026-08-28)
-------------------

Carry the auto-ban overrides guard-core 3.13.0+ reads off DynamicRules (v2.9.1)
-------------------------------------------------------------------------------

### Fixed

- **`DynamicRules` now defines `auto_ban_threshold`, `auto_ban_duration` and `enable_rate_limit_auto_ban`.** guard-core 3.13.0 started reading all three during rule application, but this model never declared them (Pydantic default `extra=ignore` dropped them from the backend payload), so on guard-core 3.13.0 and later every poll ended in `Failed to apply dynamic rules: 'DynamicRules' object has no attribute 'enable_rate_limit_auto_ban'` and guard-core restored its pre-apply config snapshot, discarding the rest of the push. Reproduced live on guard-core 3.15.0 against a fresh project before any rule was pushed. All three are optional overrides defaulting to `None`, so guard-core skips them when unset and applies them when the backend sends them (#44).
- **The two integer overrides are floored at `1`.** guard-core's own `DynamicRules` mirror and its `SecurityConfig` revalidator reject `auto_ban_threshold` and `auto_ban_duration` below `1`, so a push carrying `0` would have failed mid-apply and rolled the whole rule back the same way. The floor is enforced at parse time instead.

___

v2.9.0 (2026-08-25)
-------------------

Carry guard_core_version on telemetry so the SaaS can identify vulnerable guard-core releases (v2.9.0)
------------------------------------------------------------------------------------------------------

### Added

- **`AgentConfig` and `EventBatch` now carry `guard_core_version`, and `HTTPTransport` sends it on all three send paths.** guard-core 3.13.0 sets `guard_core_version` to the running `guard_core.__version__` when it builds the agent config at init, so the SaaS can identify deployments running a vulnerable guard-core release independently of the wrapper's own version. guard-agent 2.8.1 had no such field and silently dropped the value (Pydantic default `extra=ignore`), so it never reached the platform. The field is now accepted, carried on the two `EventBatch` constructions and the encrypted-payload dict, and sent alongside `guard_version`.

___

v2.8.1 (2026-08-09)
-------------------

Documentation accuracy sweep: six snippets showed middleware that never attaches (v2.8.1)
-----------------------------------------------------------------------------------------

### Fixed

- **Six documented snippets built a middleware that was never installed.** `SecurityMiddleware(app, config=config)` constructs the middleware and discards it; only `app.add_middleware(SecurityMiddleware, config=config)` installs it, which is observable as `len(app.user_middleware)` staying at zero. This affected `docs/tutorial/getting-started.md` in three places, including the block labelled "The recommended deployment", plus `docs/api/overview.md`, `docs/installation.md`'s configuration-verification script (which printed a success message regardless of whether anything was wired), and `examples/basic_usage.py`. Anyone copying them ran an application with no security middleware and no telemetry, with nothing to indicate it.
- **`examples/basic_usage.py` presented the duplicate-singleton anti-pattern as recommended.** It hand-built an `AgentConfig` and wired its own lifespan, which creates an agent handler that never receives traffic and leaves the dashboard empty. It now uses the supported path, where `SecurityConfig`'s `agent_*` fields drive the agent the middleware itself builds.
- **`buffer_size` guidance contradicted itself.** The README showed `5000` while the in-wheel skill said keep the default of 100. The 256 KiB request body cap is real and enforced server side, and no client side batch count limit exists anywhere in the agent. All surfaces now agree on 100.
- **The pydantic plugin mute was described as unconditional.** It is not. An `ImportError` on `guard_agent.models` returns silently with nothing logged, all three models share one `try`/`except` so a failure on the first leaves the rest unmuted, and it runs once at import with no retry, making a failure permanent for the process. The documentation now states what actually holds, and describes the mute in the README and `docs/index.md` for the first time.
- **`make lint-docs` was scanning almost nothing.** Repeated `-e` flags do not accumulate in pymarkdownlnt, so every exclusion but the last was silently discarded, and YAML front matter was being misparsed as heading content. Exclusions moved to `[tool.pymarkdown.system] exclude_path`, with the package directory deliberately left in scope so the shipped in-wheel skill is linted. The gate now exits zero against a real scan.
- **`guard_agent.__version__` reported the wrong version.** `guard_agent/_version.py` was left at `2.7.1` when 2.8.0 was released, while `pyproject.toml` said `2.8.0`. That file is the single source of truth imported by `guard_agent.__init__`, and it feeds the transport's User-Agent header and `EventBatch.agent_version`, so telemetry emitted by 2.8.0 identified itself as 2.7.1 to the platform. It is now `2.8.1`, matching the package metadata.
- **Rendered list structure in the troubleshooting and validation sections.** Code fences separated from their list items by a blank line need a four space indent for python-markdown to keep them inside the item; at three spaces each item fractured into its own single-item list with the fence orphaned beside it. Neither pymarkdownlnt nor `mkdocs build --strict` detects this, so it was verified against the built HTML.

### Documentation

- Roughly sixteen further corrections across the README, `docs/`, the in-wheel skill and the example, each verified against the code as shipped rather than against neighbouring documentation. No runtime behaviour changed in this release.

___

v2.8.0 (2026-08-03)
-------------------

Split-or-drop on 413, drop on permanent 4xx, standalone logfire mute, library-skills skill (v2.8.0)
---------------------------------------------------------------------------------------------------

### Fixed

- **413 poison flush loop closed.** The SaaS platform caps request bodies at 256 KiB, so an oversized batch always 413s; guard-agent retried 4xx blindly and requeued the whole batch, producing an infinite serialize+encrypt+POST loop on the event loop. On `PayloadTooLargeError` the batch is now halved and each half retried recursively; a single item that still 413s is dropped (it will never fit). Permanent 4xx (auth, quota, etc.) drops the whole batch via `_drop_permanent_rejection` instead of requeuing forever.
- **Permanent 4xx no longer trips the circuit breaker.** A permanent 4xx is a healthy server rejecting a payload, not a transient failure. `CircuitBreaker.call` now re-raises `PermanentClientError` before the `except Exception` that increments `failure_count`. Without this, five consecutive 413s opened the breaker; split halves then hit the plain `Exception("Circuit breaker is OPEN")`, which `_send_with_retry` treats as transient, flipping `return left and right` to `False` and requeuing the entire original batch forever. The split fix alone did not close the loop; this one-line guard in the shared function fixes every caller.

### Added

- **Standalone logfire mute.** When guard-core is not imported, guard-agent now mutes its own telemetry pydantic models (`SecurityEvent` / `SecurityMetric` / `EventBatch`) at import via pydantic `plugin_settings`, mirroring guard-core v3.8.1's mute. Closes the standalone-guard-agent edge case where a host's bare `instrument_pydantic()` emitted guard-event validation spans.
- **Library-skills skill** embedded at `guard_agent/.agents/skills/guard-agent/SKILL.md` so `uvx library-skills --claude` discovers guard-agent from the installed wheel.

### Internal

- `examples/basic_usage.py` import-path, async-handler, and typing bugs fixed.

### Behaviour changes

- Oversized batches that 413 are now split and dropped instead of requeued forever; permanent-4xx batches are dropped instead of retried. Callers that relied on infinite requeue will see batches drop (the intended behavior).

___

v2.7.1 (2026-07-30)
-------------------

Bounded response-body logging and partial-failure backoff (v2.7.1)
------------------------------------------------------------------

### Fixed

- **Unbounded response bodies no longer flood logs.** A branded HTML maintenance page served during a 5xx window caused `response.text` - the full, untruncated body - to be embedded verbatim in exception messages and log lines on every retry, filling a customer's hosting logs with thousands of lines of HTML and inline CSS per request. New `summarize_response_body()` (`guard_agent/utils.py`) collapses all whitespace/newlines into a single line and caps the summary at 300 characters with a truncation-plus-original-length indicator, and is now used at every site in `HTTPTransport._handle_response` where a response body reached a log line or exception message: the non-retryable 4xx path (`PermanentClientError` detail and its log line), the 5xx path (which now also includes the URL, previously missing), and the generic client-error log path. Status code and URL are always kept in the message.
- **A permanently-rejected 200 (e.g. quota exceeded) no longer retries every 30 seconds forever.** The SaaS platform can answer HTTP 200 with `success=False` for conditions a retry cannot fix (e.g. `"Event quota exceeded. Upgrade your plan."`), which the existing 4xx `PermanentClientError` handling does not cover, so the agent re-sent and re-logged the same rejected batch on every flush indefinitely. `GuardAgentHandler` now tracks consecutive partial failures per data type (events/metrics) and backs off the next attempt with `calculate_backoff_delay` (capped at 5 minutes), resetting on the first success - no reliance on parsing the error message, so it also covers future rejection reasons. The "failed to send" and "recovered" log lines now fire once per streak transition instead of once per flush. Buffered events/metrics are left untouched during the backoff window - never dropped beyond the buffer's existing overflow policy - and are retried once the backoff elapses.

### Internal

- Tests added in `tests/test_client_backoff.py`, `tests/test_transport.py`, and `tests/test_utils.py` covering the bounded-body summarizer (short text unchanged, whitespace/newline collapsing, truncation with original length) and the backoff behavior (skips repeat attempts, logs once per transition, resets on success, preserves buffered events/metrics across the backoff window). Full suite at 406 passed / 2 skipped, coverage maintained at 100% line + 100% branch.

___

v2.7.0 (2026-06-23)
-------------------

Observable transport errors and documented Protocols (v2.7.0)
-------------------------------------------------------------

### Added

- **`AgentConfig.on_error` hook for observable delivery failures.** New optional `on_error: Callable[[str, BaseException, dict[str, Any]], None]`. `HTTPTransport` fires it at the real failure points - serialization/encryption (`stage="encryption"`), unencrypted serialization and delivery (`stage="transport_send"`), on a permanent client error, and after retry exhaustion - so a host can observe that telemetry could not be shipped. The hook is best-effort and guaranteed never to propagate into the send path: a hook that raises is caught and logged, never destabilizing the application.

### Documentation

- **Documented the integrator-facing Protocols.** `RedisHandlerProtocol`, `TransportProtocol`, `BufferProtocol`, and `AgentHandlerProtocol` upgraded from thin one-line class docstrings to WHAT/WHEN/HOW class contracts plus a per-method docstring on every method, documenting the previously implicit semantics: `send_*` returns `bool` meaning *accepted* (caller requeues on `False`), `None`-on-miss for reads, the buffer's drain → confirm-on-success / requeue-on-failure at-least-once handshake, and TTL in seconds. Docstrings only - no signature, name, or `@runtime_checkable` change.

### Internal

- Refactored `_send_with_retry` / `_handle_response` into smaller helpers (`_evaluate_send_result`, `_sleep_or_record_giveup`, `_handle_200`) to satisfy the complexity gate, and enabled branch coverage. Behavior-preserving.

___

v2.6.0 (2026-05-14)
-------------------

Configurable rules and status loop intervals (v2.6.0)
-----------------------------------------------------

- **Added** - `AgentConfig.dynamic_rule_interval: int` (default 300, ge=60) - interval in seconds between dynamic rule polls.
- **Added** - `AgentConfig.status_interval: int` (default 300, ge=60) - interval in seconds between agent status reports.
- **Changed** - `_rules_loop` now sleeps `self.config.dynamic_rule_interval` instead of a hardcoded `300`. `_status_loop` now sleeps `self.config.status_interval` instead of a hardcoded `300`. Both loops were previously ignoring any caller-configured value, so `SecurityConfig.dynamic_rule_interval` (and the new `SecurityConfig.agent_status_interval` in guard-core >= 3.1.0) had no effect on the agent's poll cadence. The fields are now honored end-to-end.
- Tests added in `tests/test_loop_intervals.py` covering field defaults, persistence, lower-bound rejection (`ge=60`), and end-to-end assertions that both loops invoke `asyncio.sleep` with the configured value.

___

v2.5.0 (2026-05-07)
-------------------

Install ID fingerprinting and optional HMAC payload signing (v2.5.0)
--------------------------------------------------------------------

- **Added** - Persistent install ID. Each agent process now resolves a stable UUID per installation (default storage at `~/.guard-agent/install-id`, override via `AgentConfig.install_id`), sent on every request as `X-Agent-Install-Id`. The server uses this to detect when a single API key is being used from many distinct installs (a signal that the key has leaked or is being shared across hosts). Auto-creates the file on first call; OSError on read or write is logged via `logger.exception` and falls through to a fresh UUID rather than failing the start-up. New module: `guard_agent.install_id` exposing `resolve_install_id(*, state_path, override)`.
- **Added** - Opt-in HMAC-SHA256 payload signing. When `AgentConfig.payload_signing_secret` is set, every outbound request carries `X-Payload-Signature: v1=<hex>` computed over the exact bytes that go on the wire - post-gzip and post-encryption - so the server can verify integrity against `request.body()` without re-decoding. No header is sent when the secret is unset, preserving the existing default behavior. New module: `guard_agent.signing` exposing `sign_payload(body, *, secret)`.
- **Added** - Two new fields on `AgentConfig`: `install_id: str | None` (override the auto-resolved install ID) and `payload_signing_secret: str | None` (HMAC secret; both default to `None`).
- **Changed** - Transport sets the install-ID header once on the cached `httpx.AsyncClient` default headers (applies to every request) and computes the signature per-request inside both encrypted and unencrypted send paths.
- Tests added for both modules, full suite at 363 passed / 2 skipped.

___

v2.4.1 (2026-04-29)
-------------------

Diagnostic-friendly transport error logging (v2.4.1)
----------------------------------------------------

- **Fixed** - `HTTPTransport._log_request_error` now formats the captured exception as `<ClassName>: <repr>` instead of `str(exc)`. Several httpx exception classes raised on transport-level connection drops (`RemoteProtocolError`, `WriteError`, some `httpcore` wrappers) carry no message body, so `str(exc)` rendered empty and the previous error line was `HTTP client error for POST <url>:` with no diagnostic suffix. Operators chasing a CloudFlare/origin RST storm could not tell which httpx class actually fired without attaching a debugger. The new format always shows the class identity even when the message is empty, e.g. `HTTP client error for POST https://example/api/v1/events/encrypted: RemoteProtocolError: RemoteProtocolError('')`. No behavior change beyond log accuracy. Coverage on `guard_agent/transport.py` maintained at 100% line + 100% branch.

___

v2.4.0 (2026-04-29)
-------------------

Per-event idempotency keys, configurable overflow policy, and framework-version reporting (v2.4.0)
--------------------------------------------------------------------------------------------------

### Added

- **`SecurityEvent.idempotency_key: UUID`** - every emitted event now carries a stable per-event identifier (default `uuid4()` via `default_factory`). Combined with the existing batch-stable `batch_id`, this lets the SaaS dedup at the event level when an ACK is lost mid-batch and the batch is retried. The field is named `idempotency_key`, not `event_id`, to avoid collision with the SaaS API's existing `event_id` (the prefixed external id, e.g. `evt_abc123`). Backward-compatible: callers that don't set the field automatically get a generated one.
- **`AgentConfig.guard_version: str | None`** - new optional config field set by the framework adapter (e.g. fastapi-guard middleware) at agent init time, identifying the wrapper package's version. Default `None` for callers that construct `AgentConfig` directly without going through a framework wrapper. Framework adapters should set `config.guard_version = framework_package.__version__` immediately before passing the config to `GuardAgentHandler`.
- **`EventBatch.guard_version: str | None`** - propagated through the wire payload on both the plaintext (`/api/v1/events`, `/api/v1/metrics`) and encrypted (`/api/v1/events/encrypted`) ingestion paths. Sourced from `AgentConfig.guard_version`. The SaaS persists this on the project record so analytics can attribute telemetry to the wrapper version, not just the agent version. Without this field the SaaS could only see `agent_version` (guard-agent's own version) and had no way to know which middleware version the customer was running.
- **`encryption._default_json_handler`** now serializes `UUID` values to their string form alongside the existing `datetime` → `isoformat()` branch. Required for the encrypted-payload path to handle events carrying the new `idempotency_key`.
- **`AgentConfig.buffer_overflow_policy: Literal["drop", "block", "raise"] = "drop"`** - operators can now choose how the in-memory event/metric buffer behaves at capacity:
  - `drop` (default) - silent eviction of the oldest entry; preserves prior behavior verbatim. Production-safe for high-throughput; loses events when the SaaS is unreachable.
  - `block` - backpressures the caller until a flush frees space. Appropriate when event integrity is critical. Use only when `start_auto_flush` is wired or a flush callback is in place; otherwise `clear_buffer` is the manual escape hatch.
  - `raise` - `BufferFullError` propagates to the caller. Appropriate for tests or strict environments where dropping events is unacceptable.
- **`BufferFullError(GuardAgentError)`** exception class added in `guard_agent.exceptions` and re-exported from the top-level `guard_agent` module.

### Fixed

- **`HTTPTransport._make_request` was logging the wrong URL on POST failures.** When encryption was enabled, the actual request hit `/api/v1/events/encrypted` but the error log printed the unencrypted endpoint string (`url = f"{endpoint}{plain_path}"`). Operators chasing down 503s and decrypt errors saw `POST .../api/v1/events` in their logs even though the wire request went to `/api/v1/events/encrypted`. Fix: compute the actual posted URL (encrypted vs plain) up-front and pass that to `_log_request_error`. No behavior change beyond log accuracy.

### Compatibility

- Default behavior unchanged for callers that don't opt into either feature: `idempotency_key` has a `default_factory`, and `buffer_overflow_policy` defaults to `"drop"` (which preserves prior eviction semantics including the silent-overflow counter and warning-every-100th log).
- SaaS-side coordination: this release is paired with the SaaS dedup work that ships the `idempotency_key` column on `security_events`, the unique constraint, and the `pg_insert ... on_conflict_do_nothing` ingest path. SaaS deployments that don't yet recognize the field treat it as an unknown column and silently drop the bytes - no behavior change to those callers.

___

v2.3.0 (2026-04-27)
-------------------

Production Safety (v2.3.0)
--------------------------
- **Fork-safe `GuardAgentHandler` singleton.** Class-level `_instance` survived `os.fork()`, so Gunicorn pre-fork workers all inherited a stale `_initialized=True` flag and dead asyncio task handles from the parent loop. Calling `start()` in the child was a silent no-op and the child never connected to the agent endpoint. Register an `os.register_at_fork(after_in_child=...)` hook that resets `_initialized` and clears inherited task references. Add a per-call PID guard for non-fork-aware multiprocessing setups. Companion fix to the transport-level fork-safety shipped in 2.2.0.
- **Real watermark-driven early flush.** `EventBuffer._flush_if_needed` was previously a no-op marker - bursts that filled the buffer continued dropping events for the entire flush_interval window even though the early-flush task was scheduled. Trigger a real async flush when buffer occupancy exceeds the high-watermark ratio (default 80%). Cap concurrent flushes via an `asyncio.Semaphore` (default 1) to prevent runaway parallel sends under sustained pressure. New `AgentConfig` fields: `high_watermark_ratio: float = 0.8`, `max_concurrent_flushes: int = 1`. `EventBuffer.stop_auto_flush()` now awaits in-flight watermark-triggered flushes before returning, eliminating data loss on shutdown.
- **Hard-fail on encryption init.** When the `project_encryption_key` round-trip failed at startup, transport logged a warning and proceeded with plaintext over the wire. Operators got no signal stronger than a log line and could ship traffic encrypted in the dashboard's mind but not on the network. Now raises `EncryptionConfigError` on any startup encryption failure. No plaintext fallback. Operators get a loud failure they can react to.

Internal (v2.3.0)
-----------------
- Test coverage maintained at **100%** line + branch across `guard_agent/buffer.py`, `client.py`, `encryption.py`, `models.py`, `protocols.py`, `transport.py`, `utils.py` (1135 statements, 0 missed).
- Added test coverage to verify `EventBatch.batch_id` is stable across retries (the underlying behavior was already correct in 2.2.0 - the new tests pin it down so future refactors can't regress).
- Performance tests (`test_agent_performance_impact`, `test_memory_usage`) hardened against coverage-instrumentation noise: `gc.collect()` before RSS baseline, coverage-aware overhead threshold, `enable_redis=False` in test apps to eliminate ResourceWarning pollution.
- Fixed pre-existing typing gaps in test mocks; all resolved at the root without any suppression directives.

___

v2.2.0 (2026-04-25)
-------------------

Production Safety (v2.2.0)
--------------------------
- **Fork-safe transport.** `HTTPTransport.__init__` registers an `os.register_at_fork(after_in_child=...)` hook that resets the inherited `httpx.AsyncClient`, `CircuitBreaker`, and `RateLimiter` in every forked child. A pid-drift check runs on every send so spawn-style workers (uvicorn `--workers` without `--preload`) get the same protection. Fixes a class of bugs where Gunicorn `--preload` workers would corrupt the shared socket between parent and child.
- **Observable buffer drops.** `EventBuffer` now exposes `events_dropped` and `metrics_dropped` counters via `get_stats()`. The first drop and every 100th drop log a `WARN`. Previously the deque silently evicted the oldest event when full.
- **Honor server `Retry-After`.** A 429 response now raises `RateLimitedError(retry_after_seconds=...)`, and `_send_with_retry` / `_get_with_retry` sleep that exact value (capped at 300s) instead of falling back to client-side exponential backoff. Prevents the agent from hammering an already-overloaded SaaS.
- **Persist-confirm Redis recovery.** Redis persist keys are now `event_{ns}_{uuid8}` / `metric_{ns}_{uuid8}` so two events arriving in the same millisecond no longer collide. Deletion happens only after the transport confirms via the new `confirm_event_redis_keys` / `confirm_metric_redis_keys` helpers, and `requeue_events_in_memory` / `requeue_metrics_in_memory` push unsent events back to the front of the buffer on transport failure. Previously a transport failure cleared both deque and Redis simultaneously, dropping the events permanently.
- **`BufferProtocol` adds new methods.** `flush_events_with_keys`, `flush_metrics_with_keys`, `confirm_event_redis_keys`, `confirm_metric_redis_keys`, `requeue_events_in_memory`, `requeue_metrics_in_memory`. Custom buffer implementations need to implement these or fall back to the bundled `EventBuffer`.

Compression (v2.2.0)
--------------------
- **Gzip compression of outgoing batch bodies** above `compression_threshold` (default 1024 bytes). When the body exceeds the threshold the agent compresses with gzip and sends `Content-Encoding: gzip`; the Guard Core SaaS decompresses request bodies via its `GzipRequestMiddleware` before pydantic validation. Smaller bodies skip compression and ship as plain JSON.
- **Default is ON.** `AgentConfig.compression_enabled=True`. Set `compression_enabled=False` if you are pointing the agent at an ingestion endpoint that does not handle `Content-Encoding: gzip` request bodies (e.g. a custom backend without a decompression middleware).
- `EventBatch.compressed` field now reflects whether the body was actually compressed.

Versioning hygiene (v2.2.0)
---------------------------
- `agent_version` in HTTP request headers (`User-Agent`) and batch payloads now derives from `guard_agent.__version__` instead of the hardcoded `"1.1.0"` string the previous releases were sending. SaaS-side analytics that key off `agent_version` will now see the real installed version.

Test coverage (v2.2.0)
----------------------
- Test coverage raised to **100%** across `guard_agent/buffer.py`, `client.py`, `encryption.py`, `models.py`, `protocols.py`, `transport.py`, `utils.py` (1053 statements, 0 missed). Adds the previously-missing branches for the fork-hook unavailable path, the Retry-After exhausted-attempts path, the GET retry-after path, the buffer overflow drop accounting, the empty-key forget paths, the Redis-failure swallowing in `confirm_event_redis_keys` / `confirm_metric_redis_keys`, and the `requeue_metrics_in_memory` end-to-end + overflow-drop paths.

___

v2.1.0 (2026-04-24)
-------------------

Multi-Adapter Coverage (v2.1.0)
-------------------------------
- Added per-adapter integration smoke tests: `tests/test_adapter_fastapi.py`, `test_adapter_flask.py`, `test_adapter_django.py`. Each verifies `SecurityConfig.to_agent_config()` roundtrip and request delivery through the adapter's middleware with `enable_agent=True`.
- Added per-adapter documentation pages under `docs/adapters/`: FastAPI, Flask, Django, Tornado. Each page covers install, minimal example, and agent wiring specific to that framework.
- `mkdocs.yml` navigation updated with a new top-level **Adapters** section.

Dependency Changes (v2.1.0)
---------------------------
- Added `django`, `djapi-guard>=2.0.0`, `flask`, `flaskapi-guard>=2.0.0`, `tornado` to `[project.optional-dependencies].dev` so the test suite can exercise every adapter.
- `tornadoapi-guard` is not yet included in dev extras - it has not been published to PyPI (only a yanked 0.0.1 exists). Integration tests for Tornado are stubbed with `pytest.mark.skip` in `tests/test_adapter_tornado.py`. Re-enable once the adapter ships a 1.0.0+ release.

___

v2.0.0 (2026-04-24)
-------------------

Package Rename (v2.0.0)
-----------------------
- **Renamed on PyPI**: `fastapi-guard-agent` → `guard-agent`. The Python import path (`from guard_agent import ...`) is unchanged - no code changes are required in consuming applications.
- Repositioned as a framework-agnostic telemetry agent serving `fastapi-guard`, `flaskapi-guard`, `djapi-guard`, and `tornadoapi-guard`.
- **Legacy name preserved**: a meta-package `fastapi-guard-agent==1.2.0` is published alongside this release, whose only dependency is `guard-agent>=2.0.0,<3.0.0`. Existing `pip install fastapi-guard-agent` invocations continue to resolve correctly and pull the renamed distribution transitively.
- Repository renamed on GitHub: `rennf93/fastapi-guard-agent` → `rennf93/guard-agent`. GitHub auto-redirects the old URLs.
- Documentation site moved to `https://rennf93.github.io/guard-agent/`.

Dependency Changes (v2.0.0)
---------------------------
- Removed `fastapi` and `fastapi-guard` from runtime dependencies - the agent is framework-agnostic and speaks HTTP to the dashboard, not to any web framework.
- Runtime deps are now: `cryptography`, `httpx`, `pydantic`, `typing-extensions`.
- `fastapi` and `fastapi-guard` remain as dev extras so the existing test suite keeps passing. Each framework adapter brings its own web framework.
- Dropped `Framework :: FastAPI` classifier; development status promoted from `Alpha` to `Beta`.

Breaking Changes (v2.0.0)
-------------------------
- **None in Python API** - `from guard_agent import ...`, `GuardAgentHandler`, `AgentConfig`, and every public symbol behave identically.
- **Distribution name change only**: scripts, Dockerfiles, and lockfiles that install `fastapi-guard-agent` directly should migrate to `guard-agent`. The shim keeps old commands working but new projects should install `guard-agent` directly.

Migration Guide (v2.0.0)
------------------------
- Existing code: no changes.
- Install commands (uv): replace `uv add fastapi-guard-agent` with `uv add guard-agent` at your leisure - both resolve to the same underlying package.
- Poetry / pip equivalents: `poetry add guard-agent` / `pip install guard-agent`.
- Lockfiles: running `uv lock`, `poetry lock`, or `pip-compile` after bumping will transparently update entries to `guard-agent`.

___

v1.1.1 (2026-03-11)
-------------------

Bug Fixes (v1.1.1)
------------------
- Fixed misalignment on documentation headers and model parameters.
- Added support for Python 3.14.

Maintenance (v1.1.1)
--------------------
- Code alignment and cleanup.

___

v1.1.0 (2025-10-14)
-------------------

New Features (v1.1.0)
---------------------
- Added end-to-end payload encryption for secure telemetry transmission using AES-256-GCM.
- Implemented `PayloadEncryptor` class with project-specific encryption keys.
- Added encrypted endpoint support for events and metrics (`/api/v1/events/encrypted`).
- Integrated automatic datetime serialization in encrypted payloads via custom JSON handler.
- Added encryption key verification during transport initialization.

Technical Details (v1.1.0)
--------------------------
- Encryption uses AES-256-GCM with 96-bit nonces and 128-bit authentication tags.
- Pydantic models are serialized using `.model_dump(mode="json")` before encryption.
- Custom `_default_json_handler` ensures datetime objects are properly ISO-formatted.

___

v1.0.2 (2025-09-12)
-------------------

Enhancements (v1.0.2)
---------------------
- Added dynamic rule updated event type.

___

v1.0.1 (2025-08-07)
-------------------

Enhancements (v1.0.1)
---------------------
- Added path_excluded event type.

___

v1.0.0 (2025-07-24)
-------------------

Official Release
----------------

___

v0.1.1 (2025-07-09)
-------------------

Enhancements (v0.1.1)
---------------------
- Standardized Redis Protocl/Manager methods across libraries.

___

v0.1.0 (2025-07-08)
-------------------

Enhancements (v0.1.0)
---------------------
- Switched from aiohttp to httpx for HTTP client.
- Completed implementation.
- 100% test coverage.

___

v0.0.1 (2025-06-27)
-------------------

New Features (v0.0.1)
---------------------
- Initial release FastAPI Guard Agent.
