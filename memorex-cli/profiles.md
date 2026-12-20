# Device and agent profiles

`memorex` can keep gateway settings and agent identity in a user config file. By default this is `~/.config/memorex/config.json`. Set `MEMOREX_CONFIG` or pass `--config PATH` to use a different file. The file is created with mode `0600`.

Configure a profile without putting a token on the command line. The token is read from an environment variable whenever the CLI runs.

```sh
memorex setup --profile codex-laptop \
  --url https://memory.example \
  --token-env MEMOREX_CODEX_TOKEN \
  --agent codex --device laptop
```

Set `MEMOREX_CODEX_TOKEN` in the agent's secret manager or launch environment. Setup stores the reference `env:MEMOREX_CODEX_TOKEN`, never the token value. If `--token-env` is omitted, setup references an already available `MEMOREX_TOKEN`. Existing named profiles are updated while retaining fields that were not supplied. The selected profile becomes the default.

Profiles can include a fixed project name with `--project my-repo`, and an optional mail credential reference with `--mail-token-env MEMORY_MAIL_TOKEN`. The selected profile can be overridden for any command:

```sh
memorex --agent-profile codex-laptop recall "refresh token decisions"
memorex doctor --agent-profile codex-laptop
```

`MEMOREX_AGENT_PROFILE` selects a profile for a process or agent configuration. When a named profile is selected, its gateway URL and token reference are applied together so a token from another ambient gateway configuration cannot be sent to that profile's URL. Pass the existing command-level `--url` or `--token` options when you intentionally need to override profile settings. A profile's project setting is used unless `MEMORY_HUB_PROJECT` is set. The existing CLI project inference remains active when neither a project environment value nor a profile project is set.

Run `memorex doctor` to check the selected gateway, token setup, and available service endpoints. It never prints credentials. For an HTTP gateway on a private container network, set `HUB_AGENT_TRUSTED_ORIGIN` to the exact same origin as the configured URL, such as `http://personal-hub:3122`. HTTPS and loopback HTTP work without this setting.

For a personal gateway such as Hermes, configure its URL and optional token separately from the Memory Hub gateway:

```sh
memorex setup --profile hermes --personal-url http://personal-hub:3122 \
  --personal-token-env HUB_AGENT_TOKEN --agent hermes --device skynet
```

Personal gateway settings can also come from `HUB_AGENT_URL` and `HUB_AGENT_TOKEN`. `memorex doctor` uses the personal gateway's `/capabilities` response when a personal URL is configured. For a Memory Hub gateway, it checks `/ready` and `/v1/queue-status` using that profile's MEMOREX token reference. The personal URL validation follows the same HTTPS, loopback, or exact trusted origin rules as the other agent gateway commands.

The CLI can be installed globally from this directory with `npm install -g .`. Agents with shell access can call the CLI directly. Clients that cannot execute local commands can continue to use the MCP connection.
