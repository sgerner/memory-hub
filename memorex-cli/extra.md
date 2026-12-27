# Capabilities, personal tools, and batch

The `memorex` CLI can call both the core Memory Hub REST gateway and the personal gateway. Set `MEMOREX_URL` and `MEMOREX_TOKEN` for core memory. Personal calls use `HUB_AGENT_URL` and `HUB_AGENT_TOKEN`. The personal URL defaults to `http://127.0.0.1:3122`. HTTPS is accepted for remote hosts. HTTP is restricted to loopback, except when the configured URL exactly matches `HUB_AGENT_TRUSTED_ORIGIN`. That setting is intended for a known isolated network such as the Docker network used by Hermes.

## Discover capabilities

```sh
memorex capabilities
```

This always reports the CLI's built-in memory command inventory. When `HUB_AGENT_TOKEN` is set, it also requests the personal gateway's authenticated `/capabilities` response, which lists the tools and actions granted to that actor.

## Call a personal tool

```sh
memorex agent knowledge search --args-json '{"query":"deployment decisions","limit":3}'
```

The tool and action are checked for safe names. The gateway enforces the actor's grants and validates tool arguments. JSON can also be sent on stdin when `--args-json` is omitted.

## Run a read-only batch

Batch accepts up to ten calls. Memory CLI calls use arrays whose first string is the command. Personal calls use objects with `tool`, `action`, and optional `args` fields.

```sh
memorex batch --input-json '[
  ["recall", "deployment decisions", "--limit", "3"],
  {"tool":"knowledge","action":"search","args":{"query":"deployment decisions","limit":3}}
]'
```

The batch runner has an explicit read-only allowlist. It rejects memory writes and personal actions such as work creation, feedback, file writes, and mail changes. Batches contain at most ten calls, and combined results are capped at 2 MiB. A JSON array can also be piped to stdin.

Memory batch entries support `health`, `ready`, `overview`, `queue`, `recall`, `context`, `recent`, `list`, `get`, `read`, `thread`, `open`, `history`, and `related`. Personal batch entries support knowledge search/read/open/thread, work brief/list/get/history, files list/read, operations ready/queue/usage, and mail accounts/list/history/preview. The gateway remains responsible for permissions.
