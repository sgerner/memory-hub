# Offline use

The CLI can optionally use a small local response cache and queue new memory stores for later replay. Both features are opt-in.

## Read cache

Set `MEMOREX_CACHE_TTL_SEC` to a positive number to cache successful `GET` responses for agent, code, document and Obsidian memories. Compact coding-profile recall requests are cached too. The CLI uses fresh local entries before contacting the gateway. Successful local CLI memory mutations (`store`, `patch`, `supersede`, `archive`, `forget`, `restore`, and `offline replay` when at least one store is sent) clear the identity-scoped response cache for the current agent, device, gateway URL and token. Writes from other devices or permission changes still rely on the configured TTL. TTL limits reuse, not storage time. Use a short TTL and clear local files when access changes. Cache entries are stored in identity-scoped subdirectories with owner-only permissions under `~/.cache/memorex/responses`, and cache keys include the gateway URL, a one-way hash of the token, agent, device and exact request. Set `MEMOREX_CACHE_DIR` to use another local directory.

Email routes, personal or full-profile recalls, writes, source-opening routes, overview, health and queue status are excluded. Cached results can still be stale within the configured TTL after writes from other devices or permission changes. Clear the cache manually by removing its directory. Set `MEMOREX_OFFLINE=1` to force cached eligible reads and queue stores without contacting the gateway. Eligible reads with no fresh cache entry fail immediately.

## Store queue

Set `MEMOREX_OFFLINE=1` before running a `memorex store` command. The store is saved locally and no gateway request is attempted. Uncached network operations fail without sending a request. Queue records are written with owner-only permissions under `~/.local/state/memorex/offline-queue`. `MEMOREX_QUEUE_DIR` can override that location.

After reconnecting, inspect the listed item IDs and replay them explicitly:

```sh
memorex offline status
memorex offline status --verbose
memorex offline inspect <id>
memorex offline replay --confirm
```

Each queued store attaches `queued_at` and `offline_queue_id` provenance metadata to the memory body (and replay backfills them for older queued files) while preserving user-supplied metadata keys.

The queue is scoped to the agent, device, gateway and token identity. Replay atomically claims each matching item before sending and records `claimed_at`. A successful response is recorded as completed, retaining the remote `memory_id` and compact summary provenance fields (`created_at`, `queued_at`, `category`, and optional `project`) for `memorex offline status --verbose` and `memorex offline inspect <id>` without keeping `token_hash` or any memory content. If a request fails or the process stops after the claim, that item stays quarantined with `last_error` and `failed_at` recorded on disk and is never retried automatically because the server may already have stored it. Replay exits nonzero if any delivery is quarantined.

Before handling a quarantined item, inspect it with `memorex offline inspect <id>` and check whether it already reached the gateway using its provenance ID:

```sh
memorex recall "<query>" --filter offline_queue_id:=:<id>
```

If the gateway does not have the memory and it is safe to retry, move the quarantined item back to the queue with `memorex offline requeue <id> --confirm` and run `memorex offline replay --confirm`. If it was already stored or is no longer needed, remove it from local queue state with `memorex offline discard <id>`.

This queue is limited to memory stores. Mail operations are never cached or queued. Replay requires a configured gateway URL and token, and the URL must match the one saved with the queued item.
