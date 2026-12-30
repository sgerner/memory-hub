import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
import uuid

import pytest

REPO_ROOT = Path(__file__).parents[2]
COMPOSE_FILE = REPO_ROOT / "compose.yml"
ENV_EXAMPLE = REPO_ROOT / ".env.example"
README_FILE = REPO_ROOT / "README.md"
LLM_SETUP_PROMPT_FILE = REPO_ROOT / "LLM_SETUP_PROMPT.md"

PG_DIRECT_ENV_KEYS = {
    "POSTGRES_HOST",
    "POSTGRES_DB",
    "POSTGRES_PASSWORD",
    "PGHOST",
    "PGDATABASE",
    "PGPASSWORD",
}


def _docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    probe = subprocess.run(
        ["docker", "info"],
        capture_output=True,
        text=True,
    )
    return probe.returncode == 0


def _pgvector_image_available() -> bool:
    if not _docker_available():
        return False
    probe = subprocess.run(
        ["docker", "image", "inspect", "pgvector/pgvector:pg16"],
        capture_output=True,
        text=True,
    )
    return probe.returncode == 0


def _load_compose_services() -> dict[str, dict]:
    """Load all services from compose.yml using docker compose config --format json
    when Docker is available, falling back to a lightweight parser of compose.yml."""
    if _docker_available():
        # Discover all profiles referenced in compose.yml so every service is included.
        raw = COMPOSE_FILE.read_text(encoding="utf-8")
        profiles = sorted(
            set(
                m
                for line in raw.splitlines()
                if "profiles:" in line
                for m in re.findall(r'"([^"]+)"|\'([^\']+)\'', line)
                for m in m
                if m
            )
        )
        cmd = ["docker", "compose", "--env-file", str(ENV_EXAMPLE)]
        for profile in profiles:
            cmd.extend(["--profile", profile])
        cmd.extend(["config", "--format", "json"])
        proc = subprocess.run(
            cmd,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)["services"]

    # Fallback parser for environments without Docker daemon.
    services: dict[str, dict] = {}
    lines = COMPOSE_FILE.read_text(encoding="utf-8").splitlines()
    in_services = False
    current_service: str | None = None
    section: str | None = None
    block_indent: int | None = None
    block_lines: list[str] = []

    def _flush_block() -> None:
        nonlocal block_indent, block_lines
        if current_service and section == "command" and block_lines:
            script = "\n".join(block_lines).replace("$$", "$")
            services[current_service]["command"] = [script]
        block_indent = None
        block_lines = []

    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            if block_indent is not None:
                block_lines.append("")
            continue
        indent = len(line) - len(line.lstrip(" "))
        if block_indent is not None:
            if indent >= block_indent:
                block_lines.append(line[block_indent:])
                continue
            _flush_block()

        if indent == 0:
            in_services = line.strip() == "services:"
            current_service = None
            section = None
            continue
        if not in_services:
            continue

        if indent == 2 and line.rstrip().endswith(":"):
            current_service = line.strip()[:-1]
            services[current_service] = {"environment": {}, "profiles": []}
            section = None
            continue
        if current_service is None:
            continue

        stripped = line.strip()
        if indent == 4:
            section = None
            if stripped.startswith("profiles:"):
                found = [
                    a or b
                    for a, b in re.findall(r'"([^"]+)"|\'([^\']+)\'', stripped)
                ]
                services[current_service]["profiles"] = found
            elif stripped.startswith("restart:"):
                services[current_service]["restart"] = stripped.split(":", 1)[1].strip().strip('"\'')
            elif stripped.startswith("shm_size:"):
                services[current_service]["shm_size"] = stripped.split(":", 1)[1].strip().strip('"\'')
            elif stripped.startswith("entrypoint:"):
                found = [
                    a or b
                    for a, b in re.findall(r'"([^"]+)"|\'([^\']+)\'', stripped)
                ]
                services[current_service]["entrypoint"] = found
            elif stripped in ("environment:", "command:", "depends_on:", "volumes:", "healthcheck:"):
                section = stripped[:-1]
                if section == "depends_on":
                    services[current_service]["depends_on"] = {}
                elif section == "volumes":
                    services[current_service]["volumes"] = []
                elif section == "healthcheck":
                    services[current_service]["healthcheck"] = {}
            continue

        if indent == 6 and section == "environment" and ":" in stripped:
            key, val = stripped.split(":", 1)
            services[current_service]["environment"][key.strip()] = val.strip()
        elif indent == 6 and section == "command" and stripped == "- |":
            block_indent = 8
            block_lines = []
        elif indent == 6 and section == "volumes" and stripped.startswith("- "):
            services[current_service]["volumes"].append(stripped[2:].strip())
        elif indent == 6 and section == "healthcheck" and stripped.startswith("test:"):
            services[current_service]["healthcheck"]["test"] = stripped.split(":", 1)[1].strip()

    _flush_block()
    return services


def _extract_db_restore_script() -> str:
    services = _load_compose_services()
    db_restore = services["db-restore"]
    command = db_restore["command"]
    assert isinstance(command, list) and len(command) == 1
    # `docker compose config --format json` preserves compose-level `$$` escapes;
    # unescape to match the literal command string passed to the container entrypoint.
    return command[0].replace("$$", "$")


def _extract_readme_stop_commands() -> list[list[str]]:
    text = README_FILE.read_text(encoding="utf-8")
    commands: list[list[str]] = []
    for block in re.findall(r"```bash\n(.*?)```", text, flags=re.DOTALL):
        if "db-restore" not in block:
            continue
        for line in block.splitlines():
            stripped = line.strip()
            if stripped.startswith("docker compose ") and " stop " in stripped:
                commands.append(shlex.split(stripped))
    return commands


def _active_writer_services(services: dict[str, dict]) -> set[str]:
    """Identify every service in compose.yml that writes to PostgreSQL directly
    or through AGENTMEMORY_URL (excluding memory-db itself and db-restore)."""
    writers: set[str] = set()
    for name, cfg in services.items():
        if name in {"memory-db", "db-restore"}:
            continue
        env = cfg.get("environment") or {}
        env_keys = set(env.keys()) if isinstance(env, dict) else {
            item.split("=", 1)[0] for item in env
        }
        if env_keys & PG_DIRECT_ENV_KEYS or "AGENTMEMORY_URL" in env_keys:
            writers.add(name)
    return writers


def test_compose_db_restore_and_memory_db_contract():
    services = _load_compose_services()

    memory_db = services["memory-db"]
    healthcheck = memory_db.get("healthcheck") or {}
    hc_test = healthcheck.get("test")
    hc_str = " ".join(hc_test) if isinstance(hc_test, list) else str(hc_test)
    assert "pg_isready" in hc_str
    assert "-h 127.0.0.1" in hc_str

    db_restore = services["db-restore"]
    assert db_restore.get("profiles") == ["tools"]
    assert db_restore.get("restart") == "no"
    assert not db_restore.get("depends_on")
    assert db_restore.get("entrypoint") == ["/bin/sh", "-ceu"]

    env = db_restore.get("environment") or {}
    assert "RESTORE_DB_READY_TIMEOUT_SECONDS" in env

    volumes = db_restore.get("volumes") or []
    assert volumes, "db-restore must mount /backups read-only"
    if isinstance(volumes[0], dict):
        assert volumes[0].get("target") == "/backups"
        assert volumes[0].get("read_only") is True
    else:
        assert any(str(v).endswith(":/backups:ro") for v in volumes)

    script = _extract_db_restore_script()
    assert "pg_restore --list" in script
    assert "pg_isready" in script
    assert "--single-transaction" in script
    assert "--exit-on-error" in script
    assert "--clean" in script
    assert "--if-exists" in script


def test_memory_db_shm_size_configuration(tmp_path):
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert "shm_size: ${POSTGRES_SHM_SIZE:-2gb}" in compose_text

    env_example_text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert re.search(r"^POSTGRES_SHM_SIZE=2gb$", env_example_text, flags=re.MULTILINE)

    readme_text = README_FILE.read_text(encoding="utf-8")
    assert "shm_size" in readme_text
    assert "/dev/shm" in readme_text
    assert "maintenance_work_mem" in readme_text
    assert 'PGOPTIONS="-c max_parallel_maintenance_workers=0"' in readme_text

    services = _load_compose_services()
    shm_size = services["memory-db"].get("shm_size")
    assert shm_size is not None, "memory-db must configure shm_size"
    if _docker_available():
        assert int(shm_size) == 2 * 1024 * 1024 * 1024

        # Verify backward compatibility with existing .env files that omit POSTGRES_SHM_SIZE
        env_without_shm = tmp_path / "legacy.env"
        env_without_shm.write_text(
            "\n".join(
                line
                for line in env_example_text.splitlines()
                if not line.startswith("POSTGRES_SHM_SIZE=")
            )
            + "\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                str(env_without_shm),
                "--profile",
                "local-db",
                "config",
                "--format",
                "json",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        resolved = json.loads(proc.stdout)["services"]["memory-db"]
        assert int(resolved["shm_size"]) == 2 * 1024 * 1024 * 1024
    else:
        assert shm_size == "${POSTGRES_SHM_SIZE:-2gb}"


def test_stop_instructions_cover_all_active_writer_services():
    services = _load_compose_services()
    expected_writers = _active_writer_services(services)

    # Sanity check: direct and indirect writers must include embedding-worker-remote
    assert "agentmemory" in expected_writers
    assert "embedding-worker" in expected_writers
    assert "embedding-worker-remote" in expected_writers
    assert "backup-stager" in expected_writers
    assert "memory-db" not in expected_writers

    stop_commands = _extract_readme_stop_commands()
    assert len(stop_commands) >= 2, "Expected stop commands in both Backup and Restore sections of README.md"

    for tokens in stop_commands:
        stop_idx = tokens.index("stop")
        pre_stop = tokens[:stop_idx]
        stopped_services = set(tokens[stop_idx + 1 :])

        # Collect profiles passed before `stop`
        profiles: set[str] = set()
        i = 0
        while i < len(pre_stop):
            if pre_stop[i] == "--profile" and i + 1 < len(pre_stop):
                profiles.add(pre_stop[i + 1])
                i += 2
            else:
                i += 1

        missing_writers = expected_writers - stopped_services
        assert not missing_writers, f"Stop command omits active writer service(s): {sorted(missing_writers)}"
        assert "memory-db" not in stopped_services, "Stop command must not stop memory-db before db-restore"

        # Every stopped service with a compose profile must have its profile enabled
        for svc in stopped_services:
            assert svc in services, f"Stop command references unknown service: {svc}"
            svc_profiles = set(services[svc].get("profiles") or [])
            if svc_profiles:
                assert svc_profiles & profiles, (
                    f"Service {svc} requires one of profiles {sorted(svc_profiles)} "
                    f"but stop command only enables {sorted(profiles)}"
                )

        if _docker_available():
            cmd = ["docker", "compose", "--env-file", str(ENV_EXAMPLE)]
            for profile in sorted(profiles):
                cmd.extend(["--profile", profile])
            cmd.extend(["config", "--services"])
            proc = subprocess.run(
                cmd,
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            resolved = set(proc.stdout.splitlines())
            assert stopped_services <= resolved, (
                f"Stop command services not resolved by compose profiles: {sorted(stopped_services - resolved)}"
            )


def test_restore_docs_preserve_empty_or_disposable_target_limitation():
    for doc_path in (README_FILE, LLM_SETUP_PROMPT_FILE):
        text = doc_path.read_text(encoding="utf-8")
        assert "embedding-worker-remote" in text, f"{doc_path.name} must mention embedding-worker-remote"
        assert "empty or disposable target database" in text, (
            f"{doc_path.name} must preserve the empty or disposable target database limitation"
        )
        assert "only drops and recreates objects present in the dump" in text, (
            f"{doc_path.name} must explain the pg_restore --clean limitation"
        )


def _run_stubbed_db_restore(
    tmp_path: Path,
    *,
    list_exit: int = 0,
    ready_fail_count: int = 0,
    restore_exit: int = 0,
    timeout_env: str = "300",
) -> tuple[subprocess.CompletedProcess, list[str]]:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir(exist_ok=True)
    call_log = tmp_path / "calls.log"
    ready_count_file = tmp_path / "ready-count"
    ready_count_file.write_text("0", encoding="utf-8")

    pg_restore_stub = stub_bin / "pg_restore"
    pg_restore_stub.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'printf "pg_restore %s\\n" "$*" >> "$CALL_LOG"\n'
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "--list" ]; then\n'
        f"    exit {list_exit}\n"
        "  fi\n"
        "done\n"
        f"exit {restore_exit}\n",
        encoding="utf-8",
    )
    pg_restore_stub.chmod(0o755)

    pg_isready_stub = stub_bin / "pg_isready"
    pg_isready_stub.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'printf "pg_isready %s\\n" "$*" >> "$CALL_LOG"\n'
        'count=$(cat "$READY_COUNT_FILE")\n'
        'count=$((count + 1))\n'
        'printf "%s" "$count" > "$READY_COUNT_FILE"\n'
        f'if [ "$count" -le {ready_fail_count} ]; then\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    pg_isready_stub.chmod(0o755)

    sleep_stub = stub_bin / "sleep"
    sleep_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleep_stub.chmod(0o755)

    env = {
        "PATH": f"{stub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "PGHOST": "memory-db",
        "PGPORT": "5432",
        "PGDATABASE": "agentmemory",
        "PGUSER": "admin",
        "PGPASSWORD": "test-password",
        "RESTORE_DB_READY_TIMEOUT_SECONDS": timeout_env,
        "CALL_LOG": str(call_log),
        "READY_COUNT_FILE": str(ready_count_file),
    }

    script = _extract_db_restore_script()
    proc = subprocess.run(
        ["/bin/sh", "-ceu", script],
        env=env,
        capture_output=True,
        text=True,
    )
    calls = call_log.read_text(encoding="utf-8").splitlines() if call_log.exists() else []
    return proc, calls


def test_db_restore_fails_before_db_connection_when_backup_invalid(tmp_path):
    proc, calls = _run_stubbed_db_restore(tmp_path, list_exit=1)
    assert proc.returncode == 1
    assert len(calls) == 1
    assert calls[0] == "pg_restore --list /backups/agentmemory-db"


def test_db_restore_retries_readiness_and_runs_atomic_pg_restore(tmp_path):
    proc, calls = _run_stubbed_db_restore(tmp_path, ready_fail_count=2)
    assert proc.returncode == 0
    assert calls[0] == "pg_restore --list /backups/agentmemory-db"
    assert sum(1 for c in calls if c.startswith("pg_isready ")) == 3
    final_call = calls[-1]
    assert final_call.startswith("pg_restore ")
    for flag in (
        "--dbname=agentmemory",
        "--format=directory",
        "--clean",
        "--if-exists",
        "--no-owner",
        "--no-privileges",
        "--single-transaction",
        "--exit-on-error",
        "/backups/agentmemory-db",
    ):
        assert flag in final_call


def test_db_restore_times_out_when_db_never_ready(tmp_path):
    proc, calls = _run_stubbed_db_restore(tmp_path, ready_fail_count=999, timeout_env="4")
    assert proc.returncode == 1
    assert "Timed out waiting for PostgreSQL at memory-db:5432/agentmemory after 4s" in proc.stderr
    assert not any("--single-transaction" in c for c in calls)


def test_db_restore_sanitizes_non_numeric_timeout(tmp_path):
    proc, calls = _run_stubbed_db_restore(tmp_path, ready_fail_count=1, timeout_env="not-a-number")
    assert proc.returncode == 0
    assert any("--single-transaction" in c for c in calls)


def test_db_restore_propagates_pg_restore_failure(tmp_path):
    proc, calls = _run_stubbed_db_restore(tmp_path, restore_exit=2)
    assert proc.returncode == 2
    assert any("--single-transaction" in c for c in calls)


@pytest.mark.skipif(
    not _pgvector_image_available(),
    reason="Docker daemon with pgvector/pgvector:pg16 image is required for live PostgreSQL rollback test",
)
def test_db_restore_live_postgres_clean_restore_and_atomic_rollback(tmp_path):
    run_id = uuid.uuid4().hex[:8]
    network = f"db-restore-test-net-{run_id}"
    container = f"db-restore-test-pg-{run_id}"
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir(mode=0o755)
    script = _extract_db_restore_script()

    def _psql(dbname: str, sql: str) -> str:
        proc = subprocess.run(
            [
                "docker",
                "exec",
                "-e",
                "PGPASSWORD=testpass",
                container,
                "psql",
                "-h",
                "127.0.0.1",
                "-U",
                "admin",
                "-d",
                dbname,
                "-tAc",
                sql,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    try:
        subprocess.run(["docker", "network", "create", network], check=True, capture_output=True)
        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                container,
                "--network",
                network,
                "-e",
                "POSTGRES_DB=agentmemory",
                "-e",
                "POSTGRES_USER=admin",
                "-e",
                "POSTGRES_PASSWORD=testpass",
                "pgvector/pgvector:pg16",
            ],
            check=True,
            capture_output=True,
        )

        # Wait for TCP readiness
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            probe = subprocess.run(
                [
                    "docker",
                    "exec",
                    "-e",
                    "PGPASSWORD=testpass",
                    container,
                    "psql",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    "admin",
                    "-d",
                    "agentmemory",
                    "-c",
                    "SELECT 1",
                ],
                capture_output=True,
                text=True,
            )
            if probe.returncode == 0:
                break
            time.sleep(0.5)
        else:
            pytest.fail("Timed out waiting for test PostgreSQL container")

        # Seed two tables and take a directory-format backup
        _psql(
            "agentmemory",
            "CREATE TABLE items_a (id int PRIMARY KEY, val text);"
            "CREATE TABLE items_b (id int PRIMARY KEY, val text);"
            "INSERT INTO items_a VALUES (1, 'backup-a');"
            "INSERT INTO items_b VALUES (1, 'backup-b');",
        )
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-u",
                f"{os.getuid()}:{os.getgid()}",
                "--network",
                network,
                "-v",
                f"{backups_dir}:/backups",
                "-e",
                f"PGHOST={container}",
                "-e",
                "PGPORT=5432",
                "-e",
                "PGDATABASE=agentmemory",
                "-e",
                "PGUSER=admin",
                "-e",
                "PGPASSWORD=testpass",
                "pgvector/pgvector:pg16",
                "pg_dump",
                "--format=directory",
                "--file=/backups/agentmemory-db",
                "agentmemory",
            ],
            check=True,
            capture_output=True,
        )

        # 1. Verify clean restore into an empty target database
        _psql("postgres", "CREATE DATABASE empty_target OWNER admin;")
        clean_proc = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                network,
                "-v",
                f"{backups_dir}:/backups:ro",
                "-e",
                f"PGHOST={container}",
                "-e",
                "PGPORT=5432",
                "-e",
                "PGDATABASE=empty_target",
                "-e",
                "PGUSER=admin",
                "-e",
                "PGPASSWORD=testpass",
                "-e",
                "RESTORE_DB_READY_TIMEOUT_SECONDS=30",
                "--entrypoint",
                "/bin/sh",
                "pgvector/pgvector:pg16",
                "-ceu",
                script,
            ],
            capture_output=True,
            text=True,
        )
        assert clean_proc.returncode == 0, clean_proc.stderr
        assert _psql("empty_target", "SELECT val FROM items_a WHERE id = 1;") == "backup-a"
        assert _psql("empty_target", "SELECT val FROM items_b WHERE id = 1;") == "backup-b"

        # 2. Mutate the original populated DB, then corrupt a table data file in the backup
        # (keeping toc.dat intact so pg_restore --list passes and failure happens mid-restore).
        _psql(
            "agentmemory",
            "UPDATE items_a SET val = 'live-a' WHERE id = 1;"
            "UPDATE items_b SET val = 'live-b' WHERE id = 1;",
        )
        corrupt_dir = tmp_path / "corrupt-backups"
        shutil.copytree(backups_dir, corrupt_dir)
        data_files = sorted((corrupt_dir / "agentmemory-db").glob("*.dat*"))
        assert len(data_files) >= 2, f"Expected >=2 table data files, found {data_files}"
        # Corrupt the second table data file so the first table restores before failure triggers
        data_files[-1].write_bytes(b"corrupted-gzip-stream")

        rollback_proc = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                network,
                "-v",
                f"{corrupt_dir}:/backups:ro",
                "-e",
                f"PGHOST={container}",
                "-e",
                "PGPORT=5432",
                "-e",
                "PGDATABASE=agentmemory",
                "-e",
                "PGUSER=admin",
                "-e",
                "PGPASSWORD=testpass",
                "-e",
                "RESTORE_DB_READY_TIMEOUT_SECONDS=30",
                "--entrypoint",
                "/bin/sh",
                "pgvector/pgvector:pg16",
                "-ceu",
                script,
            ],
            capture_output=True,
            text=True,
        )
        assert rollback_proc.returncode != 0, "Expected corrupted dump restore to fail"
        # Atomic rollback must preserve pre-existing rows in BOTH tables
        assert _psql("agentmemory", "SELECT val FROM items_a WHERE id = 1;") == "live-a"
        assert _psql("agentmemory", "SELECT val FROM items_b WHERE id = 1;") == "live-b"
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
        subprocess.run(["docker", "network", "rm", network], capture_output=True)


@pytest.mark.skipif(
    not _pgvector_image_available(),
    reason="Docker daemon with pgvector/pgvector:pg16 image is required for live HNSW restore test",
)
def test_db_restore_live_postgres_hnsw_index_with_2gb_shm(tmp_path):
    run_id = uuid.uuid4().hex[:8]
    network = f"db-restore-hnsw-net-{run_id}"
    container = f"db-restore-hnsw-pg-{run_id}"
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir(mode=0o755)
    script = _extract_db_restore_script()

    def _psql(dbname: str, sql: str) -> str:
        proc = subprocess.run(
            [
                "docker",
                "exec",
                "-e",
                "PGPASSWORD=testpass",
                container,
                "psql",
                "-h",
                "127.0.0.1",
                "-U",
                "admin",
                "-d",
                dbname,
                "-v",
                "ON_ERROR_STOP=1",
                "-tAc",
                sql,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    try:
        subprocess.run(["docker", "network", "create", network], check=True, capture_output=True)
        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                container,
                "--network",
                network,
                "--shm-size=2g",
                "-e",
                "POSTGRES_DB=agentmemory",
                "-e",
                "POSTGRES_USER=admin",
                "-e",
                "POSTGRES_PASSWORD=testpass",
                "pgvector/pgvector:pg16",
                "postgres",
                "-c",
                "maintenance_work_mem=1GB",
            ],
            check=True,
            capture_output=True,
        )

        # Wait for TCP readiness
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            probe = subprocess.run(
                [
                    "docker",
                    "exec",
                    "-e",
                    "PGPASSWORD=testpass",
                    container,
                    "psql",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    "admin",
                    "-d",
                    "agentmemory",
                    "-c",
                    "SELECT 1",
                ],
                capture_output=True,
                text=True,
            )
            if probe.returncode == 0:
                break
            time.sleep(0.5)
        else:
            pytest.fail("Timed out waiting for test PostgreSQL container")

        # Confirm parallel maintenance workers remain enabled by default
        parallel_workers = int(_psql("agentmemory", "SHOW max_parallel_maintenance_workers;"))
        assert parallel_workers > 0

        # Seed a synthetic pgvector table over 8 MB of main heap data with an HNSW index
        row_count = 9000
        _psql(
            "agentmemory",
            "CREATE EXTENSION vector;"
            "CREATE TABLE synthetic_memories ("
            "  id int PRIMARY KEY,"
            "  body text NOT NULL,"
            "  embedding vector(16) NOT NULL"
            ");"
            "ALTER TABLE synthetic_memories ALTER COLUMN body SET STORAGE PLAIN;"
            f"INSERT INTO synthetic_memories (id, body, embedding) "
            f"SELECT g, repeat('x', 1000), "
            f"  (SELECT array_agg(((g * 31 + d) % 100)::float4 / 100.0) FROM generate_series(1, 16) AS d)::vector(16) "
            f"FROM generate_series(1, {row_count}) AS g;"
            "CREATE INDEX synthetic_memories_embedding_hnsw_idx "
            "  ON synthetic_memories USING hnsw (embedding vector_cosine_ops);",
        )
        source_heap_bytes = int(_psql("agentmemory", "SELECT pg_relation_size('synthetic_memories');"))
        assert source_heap_bytes > 8 * 1024 * 1024, (
            f"Expected synthetic table heap > 8 MiB to trigger parallel HNSW build, got {source_heap_bytes} bytes"
        )

        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-u",
                f"{os.getuid()}:{os.getgid()}",
                "--network",
                network,
                "-v",
                f"{backups_dir}:/backups",
                "-e",
                f"PGHOST={container}",
                "-e",
                "PGPORT=5432",
                "-e",
                "PGDATABASE=agentmemory",
                "-e",
                "PGUSER=admin",
                "-e",
                "PGPASSWORD=testpass",
                "pgvector/pgvector:pg16",
                "pg_dump",
                "--format=directory",
                "--file=/backups/agentmemory-db",
                "agentmemory",
            ],
            check=True,
            capture_output=True,
        )

        # Restore into an empty target database using db-restore with default parallel workers
        _psql("postgres", "CREATE DATABASE empty_hnsw_target OWNER admin;")
        restore_proc = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                network,
                "-v",
                f"{backups_dir}:/backups:ro",
                "-e",
                f"PGHOST={container}",
                "-e",
                "PGPORT=5432",
                "-e",
                "PGDATABASE=empty_hnsw_target",
                "-e",
                "PGUSER=admin",
                "-e",
                "PGPASSWORD=testpass",
                "-e",
                "RESTORE_DB_READY_TIMEOUT_SECONDS=30",
                "--entrypoint",
                "/bin/sh",
                "pgvector/pgvector:pg16",
                "-ceu",
                script,
            ],
            capture_output=True,
            text=True,
        )
        assert restore_proc.returncode == 0, restore_proc.stderr
        assert _psql("empty_hnsw_target", "SELECT count(*) FROM synthetic_memories;") == str(row_count)
        restored_heap_bytes = int(_psql("empty_hnsw_target", "SELECT pg_relation_size('synthetic_memories');"))
        assert restored_heap_bytes > 8 * 1024 * 1024
        index_valid = _psql(
            "empty_hnsw_target",
            "SELECT i.indisvalid AND i.indisready "
            "FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = 'synthetic_memories_embedding_hnsw_idx';",
        )
        assert index_valid == "t"
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
        subprocess.run(["docker", "network", "rm", network], capture_output=True)
