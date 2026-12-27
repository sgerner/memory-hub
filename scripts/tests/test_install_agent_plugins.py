import json
import os
import stat
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "install-agent-plugins.sh"


def _make_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _create_bare_repo(tmp_path: Path) -> str:
    work = tmp_path / "repo-work"
    (work / "plugins" / "memory-hub" / "scripts").mkdir(parents=True)
    (work / "plugins" / "antigravity-memory-hub" / "scripts").mkdir(parents=True)
    (work / ".opencode" / "plugins").mkdir(parents=True)

    (work / "plugins" / "memory-hub" / "package.json").write_text(
        '{"name": "memory-hub-plugin", "version": "1.0.0"}\n', encoding="utf-8"
    )
    (work / "plugins" / "memory-hub" / "scripts" / "memory-hub-launch.sh").write_text(
        "#!/usr/bin/env bash\necho codex-launch\n", encoding="utf-8"
    )
    (work / "plugins" / "memory-hub" / "scripts" / "memory-hub-launch.sh").chmod(0o644)

    (work / "plugins" / "antigravity-memory-hub" / "package.json").write_text(
        '{"name": "antigravity-memory-hub", "version": "1.0.0"}\n', encoding="utf-8"
    )
    (
        work / "plugins" / "antigravity-memory-hub" / "scripts" / "memory-hub-launch.sh"
    ).write_text("#!/usr/bin/env bash\necho agy-launch\n", encoding="utf-8")
    (
        work / "plugins" / "antigravity-memory-hub" / "scripts" / "memory-hub-launch.sh"
    ).chmod(0o644)

    (work / ".opencode" / "plugins" / "memory-hub.js").write_text(
        "export default function MemoryHubPlugin() {}\n", encoding="utf-8"
    )

    (work / "memorex-cli" / "bin").mkdir(parents=True)
    (work / "memorex-cli" / "bin" / "memorex.js").write_text(
        "console.log([process.env.MEMOREX_URL, process.env.MEMOREX_TOKEN, ...process.argv.slice(2)].join(' '));\n",
        encoding="utf-8",
    )

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(
        ["git", "init", "-b", "main", str(work)],
        check=True,
        capture_output=True,
        env=git_env,
    )
    subprocess.run(
        ["git", "-C", str(work), "add", "."],
        check=True,
        capture_output=True,
        env=git_env,
    )
    subprocess.run(
        ["git", "-C", str(work), "commit", "-m", "initial"],
        check=True,
        capture_output=True,
        env=git_env,
    )

    bare = tmp_path / "bare-repo.git"
    subprocess.run(
        ["git", "clone", "--bare", str(work), str(bare)],
        check=True,
        capture_output=True,
        env=git_env,
    )
    return f"file://{bare}"


def _create_stub_bin(
    tmp_path: Path,
    *,
    npm_exit_code: int = 0,
    clients: tuple[str, ...] = ("codex", "claude", "agy", "opencode"),
) -> tuple[Path, Path]:
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir(exist_ok=True)
    log_file = tmp_path / "stub-calls.log"

    _make_executable(
        bin_dir / "npm",
        f"""#!/usr/bin/env bash
printf 'npm %s (cwd=%s)\\n' "$*" "$PWD" >> "{log_file}"
if [[ "{npm_exit_code}" != "0" ]]; then
  echo "simulated npm failure" >&2
  exit {npm_exit_code}
fi
mkdir -p "$PWD/node_modules"
exit 0
""",
    )

    for client in clients:
        _make_executable(
            bin_dir / client,
            f"""#!/usr/bin/env bash
printf '{client} %s\\n' "$*" >> "{log_file}"
exit 0
""",
        )

    return bin_dir, log_file


def _isolated_env(
    tmp_path: Path, bin_dir: Path, extra: dict[str, str] | None = None
) -> tuple[dict[str, str], Path, Path, Path]:
    home_dir = tmp_path / "home"
    xdg_dir = home_dir / ".config"
    tmp_dir = tmp_path / "tmpdir"
    home_dir.mkdir(exist_ok=True)
    xdg_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(exist_ok=True)

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(home_dir),
        "XDG_CONFIG_HOME": str(xdg_dir),
        "TMPDIR": str(tmp_dir),
        "LANG": "C.UTF-8",
    }
    if extra:
        env.update(extra)
    return env, home_dir, xdg_dir, tmp_dir


def test_piped_execution_clones_installs_and_cleans_temp_dir(tmp_path):
    repo_url = _create_bare_repo(tmp_path)
    bin_dir, log_file = _create_stub_bin(tmp_path)
    env, home_dir, xdg_dir, tmp_dir = _isolated_env(
        tmp_path,
        bin_dir,
        extra={
            "MEMORY_HUB_REPO_URL": repo_url,
            "MEMORY_HUB_REPO_REF": "main",
            "MEMORY_GATEWAY_URL": "http://127.0.0.1:4112",
            "MEMORY_GATEWAY_TOKEN": "test-gateway-token",
        },
    )

    result = subprocess.run(
        ["bash"],
        input=SCRIPT.read_text(encoding="utf-8"),
        text=True,
        capture_output=True,
        env=env,
        start_new_session=True,
        check=False,
    )

    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "unbound variable" not in result.stderr.casefold()
    assert list(tmp_dir.iterdir()) == []

    codex_launch = home_dir / "plugins" / "memory-hub" / "scripts" / "memory-hub-launch.sh"
    agy_launch = (
        home_dir
        / "plugins"
        / "antigravity-memory-hub"
        / "scripts"
        / "memory-hub-launch.sh"
    )
    opencode_plugin = home_dir / ".opencode" / "plugins" / "memory-hub.js"
    assert codex_launch.is_file() and os.access(codex_launch, os.X_OK)
    assert agy_launch.is_file() and os.access(agy_launch, os.X_OK)
    assert opencode_plugin.is_file()

    env_file = xdg_dir / "memory-hub" / "agent.env"
    assert env_file.is_file()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    env_text = env_file.read_text(encoding="utf-8")
    assert "http://127.0.0.1:4112" in env_text
    assert "test-gateway-token" in env_text

    manifest = json.loads(
        (home_dir / "plugins" / "memory-hub" / ".mcp.json").read_text(encoding="utf-8")
    )
    assert manifest["mcpServers"]["memory-hub"]["command"] == str(codex_launch)

    marketplace = json.loads(
        (home_dir / ".agents" / "plugins" / "marketplace.json").read_text(
            encoding="utf-8"
        )
    )
    memory_entries = [p for p in marketplace["plugins"] if p["name"] == "memory-hub"]
    assert len(memory_entries) == 1
    assert memory_entries[0]["source"]["path"] == "./plugins/memory-hub"

    opencode_cfg = json.loads(
        (xdg_dir / "opencode" / "opencode.jsonc").read_text(encoding="utf-8")
    )
    assert str(opencode_plugin) in opencode_cfg["plugin"]

    calls = log_file.read_text(encoding="utf-8")
    assert "codex plugin add memory-hub@personal" in calls
    assert "agy plugin install" in calls


def test_reinstall_keeps_mcp_registration_and_other_env_settings(tmp_path):
    repo_url = _create_bare_repo(tmp_path)
    bin_dir, _ = _create_stub_bin(tmp_path)
    env, home_dir, xdg_dir, _ = _isolated_env(
        tmp_path,
        bin_dir,
        extra={"MEMORY_HUB_REPO_URL": repo_url, "MEMORY_HUB_REPO_REF": "main"},
    )
    env.pop("MEMORY_GATEWAY_URL", None)
    env.pop("MEMORY_GATEWAY_TOKEN", None)
    env_file = xdg_dir / "memory-hub" / "agent.env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text(
        "MEMOREX_TOKEN=cli-token\n"
        "export MEMORY_GATEWAY_URL=http://127.0.0.1:4112\n"
        "MEMORY_GATEWAY_TOKEN=gateway-token\n"
        'export MEMOREX_URL="$MEMORY_GATEWAY_URL"\n',
        encoding="utf-8",
    )
    kept = {
        home_dir / "plugins" / "memory-hub" / ".mcp.json": '{"custom": "codex"}\n',
        home_dir / "plugins" / "antigravity-memory-hub" / "mcp_config.json": '{"custom": "agy"}\n',
    }
    for path, text in kept.items():
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")

    for _ in range(2):
        result = subprocess.run(
            ["bash"],
            input=SCRIPT.read_text(encoding="utf-8"),
            text=True,
            capture_output=True,
            env=env,
            start_new_session=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr

    for path, text in kept.items():
        assert path.read_text(encoding="utf-8") == text
    assert sorted(env_file.read_text(encoding="utf-8").splitlines()) == [
        "MEMOREX_TOKEN=cli-token",
        'export MEMOREX_URL="$MEMORY_GATEWAY_URL"',
        "export MEMORY_GATEWAY_TOKEN=gateway-token",
        "export MEMORY_GATEWAY_URL=http://127.0.0.1:4112",
    ]
    sourced = subprocess.run(
        ["bash", "-uc", '. "$1"; echo "$MEMOREX_URL"', "_", str(env_file)],
        text=True, capture_output=True, env=env, check=True,
    )
    assert sourced.stdout == "http://127.0.0.1:4112\n"


def test_install_opencode_preserves_jsonc_entries_and_permissions(tmp_path):
    bin_dir, _ = _create_stub_bin(tmp_path, clients=("opencode",))
    env, home_dir, xdg_dir, _ = _isolated_env(tmp_path, bin_dir)

    config_dir = xdg_dir / "opencode"
    config_dir.mkdir(parents=True)
    config_path = config_dir / "opencode.jsonc"
    config_path.write_text(
        """{
  // Top-level schema URL contains // inside a string literal
  "$schema": "https://opencode.ai/config.json",
  /* Block comment spanning
     multiple lines */
  "model": "anthropic/claude-sonnet-4-5",
  "provider": {
    "custom": {
      "note": "keep /* literal */ and , } inside string",
      "baseURL": "https://example.invalid/v1", // trailing comma below
    },
  },
  "plugin": [
    "/opt/third-party/plugin.js", // trailing comma in array
  ],
}
""",
        encoding="utf-8",
    )
    config_path.chmod(0o640)

    cmd = f'source "{SCRIPT}" && install_opencode && install_opencode'
    result = subprocess.run(
        ["bash", "-c", cmd],
        text=True,
        capture_output=True,
        env=env,
        start_new_session=True,
        check=False,
    )

    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o640

    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["$schema"] == "https://opencode.ai/config.json"
    assert updated["model"] == "anthropic/claude-sonnet-4-5"
    assert updated["provider"]["custom"]["note"] == "keep /* literal */ and , } inside string"
    assert updated["provider"]["custom"]["baseURL"] == "https://example.invalid/v1"
    expected_plugin = str(home_dir / ".opencode" / "plugins" / "memory-hub.js")
    assert updated["plugin"] == ["/opt/third-party/plugin.js", expected_plugin]
    assert [p.name for p in config_dir.iterdir()] == ["opencode.jsonc"]


def test_config_updaters_fail_closed_on_malformed_or_non_object_json(tmp_path):
    bin_dir, _ = _create_stub_bin(tmp_path, clients=("codex", "opencode"))
    env, home_dir, xdg_dir, _ = _isolated_env(tmp_path, bin_dir)

    opencode_dir = xdg_dir / "opencode"
    opencode_dir.mkdir(parents=True)

    malformed_samples = [
        '{"model": "keep", /* unterminated comment\n',
        '{"model": "keep" "missing_comma": true}\n',
        '["top-level", "array"]\n',
    ]

    opencode_jsonc = opencode_dir / "opencode.jsonc"
    for sample in malformed_samples:
        opencode_jsonc.write_bytes(sample.encode("utf-8"))
        result = subprocess.run(
            ["bash", "-c", f'source "{SCRIPT}" && install_opencode'],
            text=True,
            capture_output=True,
            env=env,
            start_new_session=True,
            check=False,
        )
        assert result.returncode != 0
        assert opencode_jsonc.read_bytes() == sample.encode("utf-8")

    # Also verify fallback to opencode.json fails closed without overwriting
    opencode_jsonc.unlink()
    opencode_json = opencode_dir / "opencode.json"
    bad_json = b'{"model": "keep", "plugin": "not-a-list"}\n'
    opencode_json.write_bytes(bad_json)
    result = subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}" && install_opencode'],
        text=True,
        capture_output=True,
        env=env,
        start_new_session=True,
        check=False,
    )
    assert result.returncode != 0
    assert opencode_json.read_bytes() == bad_json

    marketplace_dir = home_dir / ".agents" / "plugins"
    marketplace_dir.mkdir(parents=True)
    marketplace_file = marketplace_dir / "marketplace.json"
    for sample in malformed_samples:
        marketplace_file.write_bytes(sample.encode("utf-8"))
        result = subprocess.run(
            ["bash", "-c", f'source "{SCRIPT}" && upsert_codex_marketplace'],
            text=True,
            capture_output=True,
            env=env,
            start_new_session=True,
            check=False,
        )
        assert result.returncode != 0
        assert marketplace_file.read_bytes() == sample.encode("utf-8")


def test_upsert_codex_marketplace_honors_custom_install_base_and_preserves_plugins(
    tmp_path,
):
    bin_dir, _ = _create_stub_bin(tmp_path, clients=("codex",))
    custom_base = tmp_path / "custom-install-base"
    env, home_dir, _, _ = _isolated_env(
        tmp_path,
        bin_dir,
        extra={"MEMORY_HUB_INSTALL_BASE": str(custom_base)},
    )

    marketplace_dir = home_dir / ".agents" / "plugins"
    marketplace_dir.mkdir(parents=True)
    marketplace_file = marketplace_dir / "marketplace.json"
    marketplace_file.write_text(
        """{
  // Existing personal marketplace with unrelated plugin and trailing commas
  "name": "personal",
  "interface": {
    "displayName": "My Personal Hub",
  },
  "plugins": [
    {
      "name": "other-plugin",
      "source": { "source": "local", "path": "/opt/other-plugin" },
    },
    {
      "name": "memory-hub",
      "source": { "source": "local", "path": "./plugins/memory-hub" },
    },
  ],
}
""",
        encoding="utf-8",
    )
    marketplace_file.chmod(0o644)

    result = subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}" && upsert_codex_marketplace'],
        text=True,
        capture_output=True,
        env=env,
        start_new_session=True,
        check=False,
    )

    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert stat.S_IMODE(marketplace_file.stat().st_mode) == 0o644

    data = json.loads(marketplace_file.read_text(encoding="utf-8"))
    assert data["interface"]["displayName"] == "My Personal Hub"
    names = [p["name"] for p in data["plugins"]]
    assert names == ["other-plugin", "memory-hub"]
    assert data["plugins"][0]["source"]["path"] == "/opt/other-plugin"

    expected_path = str((custom_base / "plugins" / "memory-hub").resolve())
    assert data["plugins"][1]["source"]["path"] == expected_path
    assert data["plugins"][1]["source"]["path"] != "./plugins/memory-hub"


def test_copy_bundle_leaves_previous_bundle_intact_on_missing_source_or_npm_failure(
    tmp_path,
):
    bin_dir, _ = _create_stub_bin(tmp_path, npm_exit_code=1)
    env, home_dir, _, _ = _isolated_env(tmp_path, bin_dir)

    target_dir = home_dir / "plugins" / "memory-hub"
    target_dir.mkdir(parents=True)
    sentinel = target_dir / "existing-version.txt"
    sentinel.write_text("v1-working\n", encoding="utf-8")

    # 1. Missing source directory
    missing_source = tmp_path / "does-not-exist"
    result_missing = subprocess.run(
        [
            "bash",
            "-c",
            f'source "{SCRIPT}" && copy_bundle "{missing_source}" "{target_dir}"',
        ],
        text=True,
        capture_output=True,
        env=env,
        start_new_session=True,
        check=False,
    )
    assert result_missing.returncode != 0
    assert sentinel.read_text(encoding="utf-8") == "v1-working\n"

    # 2. Failure during ensure_node_modules (stub npm exits 1)
    source_dir = tmp_path / "new-bundle"
    source_dir.mkdir()
    (source_dir / "package.json").write_text('{"name": "v2"}\n', encoding="utf-8")
    (source_dir / "new-version.txt").write_text("v2-broken\n", encoding="utf-8")

    result_npm = subprocess.run(
        [
            "bash",
            "-c",
            f'source "{SCRIPT}" && copy_bundle "{source_dir}" "{target_dir}"',
        ],
        text=True,
        capture_output=True,
        env=env,
        start_new_session=True,
        check=False,
    )
    assert result_npm.returncode != 0
    assert sentinel.read_text(encoding="utf-8") == "v1-working\n"
    assert not (target_dir / "new-version.txt").exists()
    # Ensure no leftover staging or backup directories
    assert [p.name for p in target_dir.parent.iterdir()] == ["memory-hub"]


def test_copy_bundle_rolls_back_previous_bundle_when_swap_fails(tmp_path):
    bin_dir, _ = _create_stub_bin(tmp_path, npm_exit_code=0)
    env, home_dir, _, _ = _isolated_env(tmp_path, bin_dir)

    target_dir = home_dir / "plugins" / "memory-hub"
    target_dir.mkdir(parents=True)
    sentinel = target_dir / "existing-version.txt"
    sentinel.write_text("v1-working\n", encoding="utf-8")

    source_dir = tmp_path / "new-bundle"
    source_dir.mkdir()
    (source_dir / "new-version.txt").write_text("v2-candidate\n", encoding="utf-8")

    # Override mv inside bash so the second mv (staged -> target) fails while backup and rollback succeed.
    script = f"""
source "{SCRIPT}"
mv_calls=0
mv() {{
  mv_calls=$((mv_calls + 1))
  if (( mv_calls == 2 )); then
    return 1
  fi
  command mv "$@"
}}
copy_bundle "{source_dir}" "{target_dir}"
"""
    result = subprocess.run(
        ["bash", "-c", script],
        text=True,
        capture_output=True,
        env=env,
        start_new_session=True,
        check=False,
    )

    assert result.returncode != 0
    assert sentinel.read_text(encoding="utf-8") == "v1-working\n"
    assert not (target_dir / "new-version.txt").exists()
    assert [p.name for p in target_dir.parent.iterdir()] == ["memory-hub"]


def test_headless_execution_env_precedence_and_missing_var_errors(tmp_path):
    bin_dir, _ = _create_stub_bin(tmp_path)

    # 1. Missing both variables without /dev/tty
    env, _, _, _ = _isolated_env(tmp_path, bin_dir)
    res_both = subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}" && prepare_runtime_env'],
        text=True,
        capture_output=True,
        env=env,
        start_new_session=True,
        check=False,
    )
    assert res_both.returncode != 0
    assert "MEMORY_GATEWAY_URL" in res_both.stderr
    assert "MEMORY_GATEWAY_TOKEN" in res_both.stderr

    # 2. Missing token only without /dev/tty
    env_no_token, _, _, _ = _isolated_env(
        tmp_path, bin_dir, extra={"MEMORY_GATEWAY_URL": "http://127.0.0.1:3112"}
    )
    res_no_token = subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}" && prepare_runtime_env'],
        text=True,
        capture_output=True,
        env=env_no_token,
        start_new_session=True,
        check=False,
    )
    assert res_no_token.returncode != 0
    assert "MEMORY_GATEWAY_TOKEN" in res_no_token.stderr

    # 3. Missing URL only without /dev/tty
    env_no_url, _, _, _ = _isolated_env(
        tmp_path, bin_dir, extra={"MEMORY_GATEWAY_TOKEN": "tok-123"}
    )
    res_no_url = subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}" && prepare_runtime_env'],
        text=True,
        capture_output=True,
        env=env_no_url,
        start_new_session=True,
        check=False,
    )
    assert res_no_url.returncode != 0
    assert "MEMORY_GATEWAY_URL" in res_no_url.stderr

    # 4. Caller-exported values override pre-existing agent.env and preserve MEMORY_ADMIN_TOKEN
    env_override, _, xdg_dir, _ = _isolated_env(
        tmp_path,
        bin_dir,
        extra={
            "MEMORY_GATEWAY_URL": "https://new-hub.example.internal",
            "MEMORY_GATEWAY_TOKEN": "new-secret-token",
        },
    )
    env_file = xdg_dir / "memory-hub" / "agent.env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text(
        "export MEMORY_GATEWAY_URL=http://old-hub.example.internal\n"
        "export MEMORY_GATEWAY_TOKEN=old-token\n"
        "export MEMORY_ADMIN_TOKEN=keep-admin-secret\n",
        encoding="utf-8",
    )
    env_file.chmod(0o644)

    res_override = subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}" && prepare_runtime_env'],
        text=True,
        capture_output=True,
        env=env_override,
        start_new_session=True,
        check=False,
    )
    assert res_override.returncode == 0, res_override.stderr
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    env_text = env_file.read_text(encoding="utf-8")
    assert "https://new-hub.example.internal" in env_text
    assert "new-secret-token" in env_text
    assert "keep-admin-secret" in env_text
    assert "old-hub.example.internal" not in env_text
    assert "old-token" not in env_text

    # 5. Detached run succeeds using existing agent.env when caller exports neither
    env_reuse, _, _, _ = _isolated_env(tmp_path, bin_dir)
    res_reuse = subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}" && prepare_runtime_env'],
        text=True,
        capture_output=True,
        env=env_reuse,
        start_new_session=True,
        check=False,
    )
    assert res_reuse.returncode == 0, res_reuse.stderr
    assert "https://new-hub.example.internal" in env_file.read_text(encoding="utf-8")


def _run_installer(tmp_path, env):
    return subprocess.run(
        ["bash"],
        input=SCRIPT.read_text(encoding="utf-8"),
        text=True,
        capture_output=True,
        env=env,
        start_new_session=True,
        check=False,
    )


def test_claude_hooks_and_cli_install_beside_existing_settings(tmp_path):
    repo_url = _create_bare_repo(tmp_path)
    bin_dir, _ = _create_stub_bin(tmp_path)
    _make_executable(
        bin_dir / "codex",
        '#!/usr/bin/env bash\n[[ "$*" == "features list" ]] && echo "hooks    stable    false"\nexit 0\n',
    )
    env, home_dir, _, _ = _isolated_env(
        tmp_path,
        bin_dir,
        extra={
            "MEMORY_HUB_REPO_URL": repo_url,
            "MEMORY_GATEWAY_URL": "http://127.0.0.1:4112",
            "MEMORY_GATEWAY_TOKEN": "test-gateway-token",
        },
    )
    settings = home_dir / ".claude" / "settings.json"
    settings.parent.mkdir()
    other = {"matcher": "", "hooks": [{"type": "command", "command": "other-tool"}]}
    settings.write_text(
        json.dumps({"theme": "dark", "hooks": {"Stop": [other], "PreToolUse": [other]}}),
        encoding="utf-8",
    )
    settings.chmod(0o600)

    for _ in range(2):
        result = _run_installer(tmp_path, env)
        assert result.returncode == 0, result.stderr
    assert "codex features enable hooks" in result.stdout

    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert data["hooks"]["PreToolUse"] == [other]
    assert data["hooks"]["Stop"][0] == other
    assert len(data["hooks"]["Stop"]) == 2
    assert len(data["hooks"]["UserPromptSubmit"]) == 1
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    assert "test-gateway-token" not in settings.read_text(encoding="utf-8")

    hook = home_dir / "plugins" / "memory-hub" / "hooks" / "memory-hub-hook.mjs"
    hook.parent.mkdir()
    hook.write_text(
        "console.log(process.env.MEMORY_GATEWAY_TOKEN, ...process.argv.slice(2));\n",
        encoding="utf-8",
    )
    clean_env = {"PATH": os.environ["PATH"], "HOME": str(home_dir)}
    for event, argument in (("UserPromptSubmit", "user-prompt-submit"), ("Stop", "stop")):
        command = data["hooks"][event][-1]["hooks"][0]["command"]
        output = subprocess.run(
            ["sh", "-c", command], text=True, capture_output=True, env=clean_env, check=True
        ).stdout
        assert output == f"test-gateway-token {argument} claude\n"

    env_file = home_dir / ".config" / "memory-hub" / "agent.env"
    env_text = env_file.read_text(encoding="utf-8")
    env_file.write_text(': "${UNSET_NAME:?}"\n', encoding="utf-8")
    broken = subprocess.run(["sh", "-c", command], capture_output=True, env=clean_env, check=False)
    assert broken.returncode == 1
    env_file.write_text(env_text, encoding="utf-8")

    wrapper = home_dir / ".local" / "bin" / "memorex"
    output = subprocess.run(
        [str(wrapper), "health"], text=True, capture_output=True, env=clean_env, check=True
    ).stdout
    assert output == "http://127.0.0.1:4112 test-gateway-token health\n"
