# Connect an MCP client

`hub-connect.py` installs a local stdio MCP entry for the personal gateway and checks the real MCP handshake through [`hub-agent.py`](../scripts/hub-agent.py). It supports Claude Desktop, Codex, Cursor, VS Code, OpenCode, Gemini CLI, and Windsurf.

## One-command setup

From the repository root, select the agent you use:

```sh
python3 scripts/hub-connect.py setup --client codex
```

Use `--client claude`, `cursor`, `vscode`, `opencode`, `gemini`, or `windsurf` for those clients. The command merges only a `memory-hub` server entry into that app's user config. It preserves unrelated settings, keeps the existing file mode, and writes atomically. If a different `memory-hub` entry already exists, setup stops without changing it; `--replace` replaces only that named entry. Use `--config /path/to/config` for a non-default config location.

Generated configs launch the current Python interpreter with the absolute path to `scripts/hub-agent.py mcp`. The token is never written into an agent config. The MCP process inherits `HUB_AGENT_URL` and `HUB_AGENT_TOKEN` from the agent app's environment; the URL defaults to `http://127.0.0.1:3122`. Put the actor's limited token in the OS or agent secret manager, then make it available to the MCP subprocess. For a temporary local check, launch the agent from a terminal that already has the variables set. Avoid pasting tokens into shell commands or config files. `hub-agent.py` permits HTTPS URLs and loopback HTTP only.

Restart the agent after setup and choose the `memory-hub` server in its MCP tools. Config locations can vary with profiles and app packaging; pass `--config` if the default user path is not the one your installation reads.

## Check the connection

Set the two environment variables in the same secure environment as the client, then run:

```sh
python3 scripts/hub-connect.py doctor
```

The doctor runs `initialize`, `notifications/initialized`, `tools/list`, and `ping` through `hub-agent.py` against the configured server. It reports the negotiated protocol version, server identity, and discovered tool names. It does not call a tool or change hub data. Authentication, network, or protocol failures exit nonzero; diagnostics never print the token.

For a client that cannot run local stdio commands, use its supported remote Streamable HTTP MCP connection only over a reachable, TLS-protected endpoint. The personal service listens on loopback by default; do not expose it directly to the public internet.

## Authentik and OAuth

The existing Authentik forward-auth setup protects the operator dashboard. The MCP gateway still requires its own bearer token. A browser login cookie or a client-supplied identity header is not an MCP credential, and `hub-connect.py` does not exchange OAuth tokens. See [the optional OAuth bridge](oauth-bridge.md) for remote clients.

The repository does not currently configure an OAuth-protected MCP resource endpoint or map verified Authentik identities to separate actor grants. A generic forward-auth proxy in front of `/mcp` cannot safely provide that mapping by itself. Keep using a distinct limited bearer grant for each local agent. For hosted clients, add an MCP-compatible OAuth gateway only when it can validate Authentik-issued tokens, publish the protected-resource metadata the client expects, and map each verified identity to its own allowlisted grant. Until that exists, use a private reviewed handoff for hosted clients instead of sharing one proxy credential.
