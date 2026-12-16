import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest

REPO_ROOT = Path(__file__).parents[2]
MAKEFILE = REPO_ROOT / "Makefile"
COMPOSE_FILE = REPO_ROOT / "compose.yml"
ENV_EXAMPLE = REPO_ROOT / ".env.example"

LIFECYCLE_TARGETS = {
    "up": ["up", "-d", "--build"],
    "down": ["down"],
    "logs": ["logs", "-f", "--tail=200"],
    "ps": ["ps"],
    "rebuild": ["build", "--no-cache"],
}

UNPROFILED_SERVICES = {
    "memory-agent-gateway",
    "memory-dashboard",
    "docs-worker",
    "email-worker",
    "obsidian-worker",
    "github-worker",
    "enricher-worker",
    "enricher-worker-opencode",
    "enricher-worker-email-remote",
}

LOCAL_BACKEND_SERVICES = {
    "search-cache",
    "agentmemory",
    "embedding-worker",
    "backup-stager",
    "reflection-worker",
}

LOCAL_DB_SERVICES = {"memory-db"}
LOCAL_OLLAMA_SERVICES = {"ollama"}
REMOTE_EMBEDDING_SERVICES = {"embedding-worker-remote"}


def _docker_compose_available() -> bool:
    if not shutil.which("docker"):
        return False
    probe = subprocess.run(
        ["docker", "compose", "version"],
        capture_output=True,
        text=True,
    )
    return probe.returncode == 0


def _run_make_dry_run(
    target: str,
    tmp_path: Path,
    *,
    cli_overrides: dict[str, str] | None = None,
    env_file_content: str | None = None,
) -> list[str]:
    """Run `make -n` in an isolated temporary working directory and return the
    tokenized `docker compose ...` command emitted for `target`."""
    if env_file_content is not None:
        (tmp_path / ".env").write_text(env_file_content, encoding="utf-8")

    cmd = ["make", "-n", "-s", "-C", str(tmp_path), "-f", str(MAKEFILE), target]
    if cli_overrides:
        for key, value in cli_overrides.items():
            cmd.append(f"{key}={value}")

    # Strip any LOCAL_* variables from the inherited environment so tests are deterministic.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"LOCAL_BACKEND", "LOCAL_DB", "LOCAL_OLLAMA", "COMPOSE"}
    }
    proc = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    compose_lines = [
        line.strip()
        for line in proc.stdout.splitlines()
        if line.strip().startswith("docker compose")
    ]
    assert len(compose_lines) == 1, (
        f"Expected exactly one docker compose command for target {target!r}, "
        f"got {compose_lines!r} (full output: {proc.stdout!r})"
    )
    return shlex.split(compose_lines[0])


def _extract_profiles(tokens: list[str]) -> list[str]:
    profiles: list[str] = []
    i = 0
    while i < len(tokens):
        if tokens[i] == "--profile" and i + 1 < len(tokens):
            profiles.append(tokens[i + 1])
            i += 2
        else:
            i += 1
    return profiles


@pytest.mark.parametrize("target", sorted(LIFECYCLE_TARGETS))
@pytest.mark.parametrize(
    ("cli_overrides", "expected_profiles"),
    [
        ({}, ["local-backend", "local-db", "local-ollama"]),
        ({"LOCAL_DB": "0"}, ["local-backend", "local-ollama"]),
        ({"LOCAL_OLLAMA": "0"}, ["local-backend", "local-db"]),
        ({"LOCAL_DB": "0", "LOCAL_OLLAMA": "0"}, ["local-backend"]),
        ({"LOCAL_BACKEND": "0"}, ["local-db", "local-ollama"]),
        ({"LOCAL_BACKEND": "0", "LOCAL_DB": "0"}, ["local-ollama"]),
        ({"LOCAL_BACKEND": "0", "LOCAL_OLLAMA": "0"}, ["local-db"]),
        ({"LOCAL_BACKEND": "0", "LOCAL_DB": "0", "LOCAL_OLLAMA": "0"}, []),
    ],
)
def test_make_targets_expand_profiles_consistently(
    tmp_path: Path,
    target: str,
    cli_overrides: dict[str, str],
    expected_profiles: list[str],
):
    tokens = _run_make_dry_run(target, tmp_path, cli_overrides=cli_overrides)
    expected_subcommand = LIFECYCLE_TARGETS[target]

    assert tokens[:2] == ["docker", "compose"]
    assert tokens[-len(expected_subcommand) :] == expected_subcommand

    profiles = _extract_profiles(tokens)
    assert profiles == expected_profiles
    assert len(profiles) == len(set(profiles)), f"Duplicate --profile flags in {tokens!r}"


@pytest.mark.parametrize("target", sorted(LIFECYCLE_TARGETS))
@pytest.mark.parametrize(
    ("env_text", "cli_overrides", "expected_profiles"),
    [
        ("LOCAL_DB=0\n", {}, ["local-backend", "local-ollama"]),
        ("LOCAL_OLLAMA=0\n", {}, ["local-backend", "local-db"]),
        ("LOCAL_DB=0\nLOCAL_OLLAMA=0\n", {}, ["local-backend"]),
        ("LOCAL_BACKEND=0\nLOCAL_DB=0\nLOCAL_OLLAMA=0\n", {}, []),
        # Command-line override should take precedence over .env
        ("LOCAL_DB=0\nLOCAL_OLLAMA=0\n", {"LOCAL_DB": "1"}, ["local-backend", "local-db"]),
    ],
)
def test_make_targets_respect_dotenv_profile_overrides(
    tmp_path: Path,
    target: str,
    env_text: str,
    cli_overrides: dict[str, str],
    expected_profiles: list[str],
):
    tokens = _run_make_dry_run(
        target,
        tmp_path,
        cli_overrides=cli_overrides,
        env_file_content=env_text,
    )
    expected_subcommand = LIFECYCLE_TARGETS[target]

    assert tokens[:2] == ["docker", "compose"]
    assert tokens[-len(expected_subcommand) :] == expected_subcommand
    assert _extract_profiles(tokens) == expected_profiles


@pytest.mark.skipif(
    not _docker_compose_available(),
    reason="docker compose CLI is required to validate compose.yml profile resolution",
)
@pytest.mark.parametrize(
    ("profiles", "expected_services"),
    [
        ([], UNPROFILED_SERVICES),
        (["local-backend"], UNPROFILED_SERVICES | LOCAL_BACKEND_SERVICES),
        (["local-db"], UNPROFILED_SERVICES | LOCAL_DB_SERVICES),
        (["local-ollama"], UNPROFILED_SERVICES | LOCAL_OLLAMA_SERVICES),
        (
            ["local-backend", "local-db"],
            UNPROFILED_SERVICES | LOCAL_BACKEND_SERVICES | LOCAL_DB_SERVICES,
        ),
        (
            ["local-backend", "local-ollama"],
            UNPROFILED_SERVICES | LOCAL_BACKEND_SERVICES | LOCAL_OLLAMA_SERVICES,
        ),
        (
            ["local-db", "local-ollama"],
            UNPROFILED_SERVICES | LOCAL_DB_SERVICES | LOCAL_OLLAMA_SERVICES,
        ),
        (
            ["local-backend", "local-db", "local-ollama"],
            UNPROFILED_SERVICES
            | LOCAL_BACKEND_SERVICES
            | LOCAL_DB_SERVICES
            | LOCAL_OLLAMA_SERVICES,
        ),
        (["remote-embedding"], UNPROFILED_SERVICES | REMOTE_EMBEDDING_SERVICES),
        (
            ["remote-embedding", "local-db"],
            UNPROFILED_SERVICES | REMOTE_EMBEDDING_SERVICES | LOCAL_DB_SERVICES,
        ),
    ],
)
def test_compose_config_resolves_all_profile_combinations(
    profiles: list[str],
    expected_services: set[str],
):
    cmd = ["docker", "compose", "-f", str(COMPOSE_FILE), "--env-file", str(ENV_EXAMPLE)]
    for profile in profiles:
        cmd.extend(["--profile", profile])
    cmd.extend(["config", "--services"])

    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, (
        f"docker compose config failed for profiles={profiles!r}:\n"
        f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
    )
    resolved = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
    assert resolved == expected_services


@pytest.mark.skipif(
    not _docker_compose_available(),
    reason="docker compose CLI is required to inspect rendered depends_on config",
)
def test_compose_cross_profile_dependencies_are_optional_while_local_deps_remain_required():
    cmd = [
        "docker",
        "compose",
        "-f",
        str(COMPOSE_FILE),
        "--env-file",
        str(ENV_EXAMPLE),
        "--profile",
        "local-backend",
        "--profile",
        "local-db",
        "--profile",
        "local-ollama",
        "--profile",
        "remote-embedding",
        "config",
        "--format",
        "json",
    ]
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    services = json.loads(proc.stdout)["services"]

    agentmemory_deps = services["agentmemory"]["depends_on"]
    assert agentmemory_deps["memory-db"]["condition"] == "service_started"
    assert agentmemory_deps["memory-db"]["required"] is False
    assert agentmemory_deps["ollama"]["condition"] == "service_started"
    assert agentmemory_deps["ollama"]["required"] is False
    assert agentmemory_deps["search-cache"]["condition"] == "service_healthy"
    assert agentmemory_deps["search-cache"].get("required", True) is True

    embedding_worker_deps = services["embedding-worker"]["depends_on"]
    assert embedding_worker_deps["memory-db"]["condition"] == "service_started"
    assert embedding_worker_deps["memory-db"]["required"] is False
    assert embedding_worker_deps["ollama"]["condition"] == "service_started"
    assert embedding_worker_deps["ollama"]["required"] is False

    embedding_remote_deps = services["embedding-worker-remote"]["depends_on"]
    assert embedding_remote_deps["memory-db"]["condition"] == "service_started"
    assert embedding_remote_deps["memory-db"]["required"] is False
