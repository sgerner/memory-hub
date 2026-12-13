# `memorex`

Command-line client for the Personal Memory Hub gateway REST API. Point `MEMOREX_URL`
at the gateway origin or public reverse-proxy origin, not directly at the backend.
Node.js 18 or newer is required; there are no runtime dependencies.

```bash
npm install -g memory-hub-cli
```

```bash
export MEMOREX_URL=https://your-memory-domain.example
export MEMOREX_TOKEN=replace-with-agent-gateway-token

memorex recall "What database migration decisions were made?"
memorex store "Prefer migration scripts to manual ALTER TABLE changes." \
  --kind preference --retention durable --agent codex
memorex list agent --limit 10 --inactive
memorex queue
memorex overview --limit 5
```

The gateway also exposes the same agent flow over Streamable HTTP MCP when you need a
remote device or non-shell client:

```json
{
  "mcpServers": {
    "memory-hub": {
      "url": "https://your-memory-domain.example/mcp",
      "headers": {
        "Authorization": "Bearer replace-with-agent-gateway-token"
      }
    }
  }
}
```

Use `npm pack` to test the distributable package, then change the package scope/name to an
available npm name before publishing.

## Scoped recall

The CLI defaults to three compact hits from agent notes and code. It uses the Git root basename for coding recall and new agent notes. Pass `--project owner/repo` to override the scope for one recall. Set `MEMORY_HUB_PROJECT=owner/repo` to distinguish same-name repositories, or set it to an empty string to disable inference. Explicit categories and non-coding profiles skip Git inference. A configured project remains in force until cleared.

```bash
memorex ready
memorex recall "Why do tests use the pinned runner?"
MEMORY_HUB_PROJECT='' memorex recall "Invoice due dates" --profile email
memorex recall "Release decisions" --category agent --category code --limit 2
memorex get agent 123
memorex read agent 123 --offset 4000 --limit 4000
memorex thread emails 456 --limit 10
memorex open agent 123
```

`read` returns a bounded character slice of one memory (default `--offset 0 --limit 4000`, max limit 16000); page with `--offset` instead of fetching the full record when content may be long. `thread` pages an email thread (emails category only, default `--offset 0 --limit 10`, max limit 30 messages). `open` prints the dashboard link (`{url, ...}`) for a memory. Category and id are URL-encoded; invalid offsets/limits are rejected before any request.

Use `MEMORY_HUB_PROFILE` or `--profile` to select coding, email, personal or all. Use `--full` only when full records are needed. The bundled Node MCP adapters use `full: true` and accept an explicit project. They do not infer a project from the server directory. The hosted Python MCP server uses `compact: false` for full results. Keep queries within 1,000 Unicode characters. A partial response names incomplete categories. A failed request exits nonzero.

Run `node --test memorex-cli/recall.test.mjs` from the repository root after running `npm ci` in both plugin directories. The tests use local fixtures.
