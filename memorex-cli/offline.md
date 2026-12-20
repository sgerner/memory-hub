# Offline use

The CLI can optionally use a small local response cache and queue new memory stores for later replay. Both features are opt-in.

## Read cache

Set `MEMOREX_CACHE_TTL_SEC` to a positive number to cache successful `GET` responses for agent, code, document and Obsidian memories. Compact coding-profile recall requests are cached too. The CLI uses fresh local entries before contacting the gateway, including after writes or permission changes. TTL limits reuse, not storage time. Use a short TTL and clear local files when access changes. Cache keys include the gateway URL, a one-way hash of the token, agent, device and exact request. Cache files are stored with owner-only permissions under `~/.cache/memorex/responses`. Set `MEMOREX_CACHE_DIR` to use another local directory.

Email routes, personal or full-profile recalls, writes, source-opening routes, overview, health and queue status are excluded. Cached results can be stale within the configured TTL. Clear the cache by removing its directory. Set `MEMOREX_OFFLINE=1` to force cached eligible reads and queue stores without contacting the gateway. Eligible reads with no fresh cache entry fail immediately.

## Store queue

Set `MEMOREX_OFFLINE=1` before running a `memorex store` command. The store is saved locally and no gateway request is attempted. Uncached network operations fail without sending a request. Queue records are written with owner-only permissions under `~/.local/state/memorex/offline-queue`. `MEMOREX_QUEUE_DIR` can override that location.

After reconnecting, inspect the listed item IDs and replay them explicitly:

```sh
memorex offline status
memorex offline replay --confirm
```

The queue is scoped to the agent, device, gateway and token identity. Replay atomically claims each matching item before sending. A successful response is recorded as completed. If a request fails or the process stops after the claim, that item stays quarantined and is never retried automatically because the server may already have stored it. Replay exits nonzero if any delivery is quarantined. Review the gateway and queue state before deciding what to do with a quarantined item. `memorex offline discard <id>` removes an item from local queue state.

This queue is limited to memory stores. Mail operations are never cached or queued. Replay requires a configured gateway URL and token, and the URL must match the one saved with the queued item.
