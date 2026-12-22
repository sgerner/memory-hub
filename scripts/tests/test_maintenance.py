"""Mocked dry-run tests for hub-maintenance.py. No live actions run:
every execution path goes through a fake runner injected in place
of the module's run_command seam."""

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "hub-maintenance.py"
spec = importlib.util.spec_from_file_location("hub_maintenance", SCRIPT)
maint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(maint)


class FakeRunner:
    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler or (lambda argv: completed(argv, 0, '{"ok": true}'))

    def __call__(self, argv, timeout=None):
        assert isinstance(argv, list), "runner must receive an argv list"
        assert all(isinstance(item, str) for item in argv)
        self.calls.append((list(argv), timeout))
        return self.handler(argv)


def completed(argv, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=list(argv), returncode=returncode, stdout=stdout, stderr=stderr
    )


def install_fake(monkeypatch, handler=None):
    fake = FakeRunner(handler)
    monkeypatch.setattr(maint, "run_command", fake)
    return fake


def plan_via_main(capsys, argv):
    assert maint.main(argv) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "planned"
    assert payload["executed"] is False
    assert payload["dry_run"] is True
    assert len(payload["plan_hash"]) == 64
    return payload


def test_snapshot_plan_runs_nothing_and_creates_nothing(tmp_path, monkeypatch, capsys):
    source = tmp_path / "state"
    source.mkdir()
    target = tmp_path / "snap"
    fake = install_fake(monkeypatch)
    payload = plan_via_main(
        capsys, ["snapshot", "--source", str(source), "--target", str(target)]
    )
    assert fake.calls == []
    assert not target.exists()
    assert payload["plan"]["steps"][0]["argv"] == [
        sys.executable,
        str(SCRIPT.parent / "backup-personal-state.py"),
        "backup",
        str(source),
        str(target),
    ]
    recomputed = hashlib.sha256(
        json.dumps(
            payload["plan"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    assert payload["plan_hash"] == recomputed


def test_snapshot_correct_hash_executes_once(tmp_path, monkeypatch, capsys):
    source = tmp_path / "state"
    source.mkdir()
    target = tmp_path / "snap"
    fake = install_fake(monkeypatch, lambda argv: completed(argv, 0, "Verified entries 3"))
    planned = plan_via_main(
        capsys, ["snapshot", "--source", str(source), "--target", str(target)]
    )
    capsys.readouterr()
    args = [
        "snapshot",
        "--source", str(source),
        "--target", str(target),
        "--confirm-hash", planned["plan_hash"],
    ]
    assert maint.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "executed"
    assert payload["ok"] is True
    assert len(fake.calls) == 1
    argv, timeout = fake.calls[0]
    assert argv[1].endswith("backup-personal-state.py")
    assert argv[2:] == ["backup", str(source), str(target)]
    assert timeout == maint.STEP_TIMEOUTS["snapshot"]
    # The fake runner did not create the target; nothing else may either.
    assert not target.exists()


@pytest.mark.parametrize(
    "bad_hash_kind", ["wrong", "upper", "short", "nonhex", "emptyish"]
)
def test_snapshot_wrong_hash_executes_nothing(
    tmp_path, monkeypatch, capsys, bad_hash_kind
):
    source = tmp_path / "state"
    source.mkdir()
    target = tmp_path / "snap"
    fake = install_fake(monkeypatch)
    planned = plan_via_main(
        capsys, ["snapshot", "--source", str(source), "--target", str(target)]
    )
    capsys.readouterr()
    good = planned["plan_hash"]
    bad = {
        "wrong": "0" * 64,
        "upper": good.upper(),
        "short": good[:63],
        "nonhex": "z" * 64,
        "emptyish": " ",
    }[bad_hash_kind]
    if bad == good:
        bad = "f" * 64
    rc = maint.main(
        [
            "snapshot",
            "--source", str(source),
            "--target", str(target),
            "--confirm-hash", bad,
        ]
    )
    assert rc == 2
    assert json.loads(capsys.readouterr().err)["status"] == "error"
    assert fake.calls == []
    assert not target.exists()


def test_dry_run_overrides_even_correct_hash(tmp_path, monkeypatch, capsys):
    source = tmp_path / "state"
    source.mkdir()
    target = tmp_path / "snap"
    fake = install_fake(monkeypatch)
    planned = plan_via_main(
        capsys, ["snapshot", "--source", str(source), "--target", str(target)]
    )
    capsys.readouterr()
    rc = maint.main(
        [
            "snapshot",
            "--source", str(source),
            "--target", str(target),
            "--dry-run",
            "--confirm-hash", planned["plan_hash"],
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["status"] == "planned"
    assert fake.calls == []
    assert not target.exists()


def test_snapshot_changed_params_invalidate_hash(tmp_path, monkeypatch, capsys):
    source = tmp_path / "state"
    source.mkdir()
    fake = install_fake(monkeypatch)
    planned = plan_via_main(
        capsys,
        ["snapshot", "--source", str(source), "--target", str(tmp_path / "a")],
    )
    capsys.readouterr()
    rc = maint.main(
        [
            "snapshot",
            "--source", str(source),
            "--target", str(tmp_path / "b"),
            "--confirm-hash", planned["plan_hash"],
        ]
    )
    assert rc == 2
    assert fake.calls == []


def test_snapshot_validation_rejects_bad_paths(tmp_path):
    source = tmp_path / "state"
    source.mkdir()
    target = tmp_path / "snap"
    with pytest.raises(ValueError, match="outside"):
        maint.build_plan("snapshot", source=source, target=source / "inner")
    with pytest.raises(ValueError, match="new path"):
        maint.build_plan("snapshot", source=source, target=source)
    target.mkdir()
    with pytest.raises(ValueError, match="new path"):
        maint.build_plan("snapshot", source=source, target=target)
    with pytest.raises(ValueError, match="existing directory"):
        maint.build_plan(
            "snapshot", source=tmp_path / "missing", target=tmp_path / "new"
        )
    link = tmp_path / "link"
    link.symlink_to(source, target_is_directory=True)
    with pytest.raises(ValueError, match="existing directory"):
        maint.build_plan("snapshot", source=link, target=tmp_path / "new2")
    with pytest.raises(ValueError, match="Mail journal"):
        maint.build_plan(
            "snapshot",
            source=source,
            target=tmp_path / "new3",
            mail_journal=tmp_path / "missing",
        )


def test_pump_plan_argv_is_canonical(monkeypatch, capsys):
    fake = install_fake(monkeypatch)
    first = plan_via_main(
        capsys, ["pump", "--limit", "5", "--install", "--seed", "2"]
    )
    assert fake.calls == []
    argv = first["plan"]["steps"][0]["argv"]
    assert argv == [
        sys.executable,
        str(SCRIPT.parent / "hub-pump.py"),
        "--install",
        "--seed", "2",
        "--limit", "5",
    ]
    # Flag order on the command line must not change the plan or hash.
    second = plan_via_main(
        capsys, ["pump", "--seed", "2", "--limit", "5", "--install"]
    )
    assert second["plan"] == first["plan"]
    assert second["plan_hash"] == first["plan_hash"]
    assert maint.compute_plan_hash(first["plan"]) == first["plan_hash"]
    assert maint.plan_hash(first["plan"]) == first["plan_hash"]


def test_pump_correct_hash_executes_and_failure_is_reported(monkeypatch, capsys):
    fake = install_fake(
        monkeypatch, lambda argv: completed(argv, 0, '{"processed": 0, "failed": 0}')
    )
    planned = plan_via_main(capsys, ["pump", "--limit", "7"])
    capsys.readouterr()
    rc = maint.main(["pump", "--limit", "7", "--confirm-hash", planned["plan_hash"]])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert [call[0] for call in fake.calls] == [planned["plan"]["steps"][0]["argv"]]

    failing = install_fake(monkeypatch, lambda argv: completed(argv, 1, "", "boom"))
    capsys.readouterr()
    rc = maint.main(["pump", "--limit", "7", "--confirm-hash", planned["plan_hash"]])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["results"][0]["stderr"] == "boom"
    assert len(failing.calls) == 1


@pytest.mark.parametrize("kwargs", [{"limit": -1}, {"limit": 10001}, {"seed": -1}])
def test_pump_bounds_rejected(kwargs, capsys):
    with pytest.raises(ValueError):
        maint.build_plan("pump", **kwargs)
    argv = ["pump"]
    if "limit" in kwargs:
        argv += ["--limit", str(kwargs["limit"])]
    if "seed" in kwargs:
        argv += ["--seed", str(kwargs["seed"])]
    assert maint.main(argv) == 2
    assert json.loads(capsys.readouterr().err)["status"] == "error"


def test_worker_health_plan_covers_default_workers_without_running(monkeypatch, capsys):
    fake = install_fake(monkeypatch)
    payload = plan_via_main(capsys, ["worker-health", "--dry-run"])
    assert fake.calls == []
    steps = payload["plan"]["steps"]
    assert len(steps) == 8
    assert len(steps) == len(maint.DEFAULT_WORKERS)
    assert "embedding-worker-remote" in maint.OPTIONAL_WORKERS
    assert "embedding-worker-remote" in maint.WORKERS
    assert "embedding-worker-remote" not in maint.DEFAULT_WORKERS
    for step, worker in zip(steps, maint.DEFAULT_WORKERS):
        assert step["argv"] == [
            "docker", "inspect", "--format", "{{json .State}}", worker
        ]


def test_worker_health_default_passes_on_healthy_local_stack(monkeypatch, capsys):
    healthy = json.dumps({"Status": "running"})

    def handler(argv):
        assert argv[-1] != "embedding-worker-remote"
        return completed(argv, 0, healthy)

    fake = install_fake(monkeypatch, handler)
    planned = plan_via_main(capsys, ["worker-health"])
    capsys.readouterr()
    rc = maint.main(["worker-health", "--confirm-hash", planned["plan_hash"]])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert len(payload["results"]) == len(maint.DEFAULT_WORKERS)
    assert len(fake.calls) == len(maint.DEFAULT_WORKERS)


def test_worker_health_explicit_optional_worker(monkeypatch, capsys):
    healthy = json.dumps({"Status": "running"})
    fake = install_fake(monkeypatch, lambda argv: completed(argv, 0, healthy))
    planned = plan_via_main(
        capsys, ["worker-health", "--worker", "embedding-worker-remote"]
    )
    assert planned["plan"]["steps"] == [
        {
            "label": "inspect embedding-worker-remote",
            "argv": [
                "docker", "inspect", "--format", "{{json .State}}",
                "embedding-worker-remote",
            ],
        }
    ]
    capsys.readouterr()
    rc = maint.main(
        [
            "worker-health",
            "--worker", "embedding-worker-remote",
            "--confirm-hash", planned["plan_hash"],
        ]
    )
    assert rc == 0
    assert [call[0] for call in fake.calls] == [
        [
            "docker", "inspect", "--format", "{{json .State}}",
            "embedding-worker-remote",
        ]
    ]


def test_worker_health_alias_matches_canonical_plan(capsys):
    canonical = plan_via_main(capsys, ["worker-health", "--worker", "email-worker"])
    alias = plan_via_main(capsys, ["health", "--worker", "email-worker"])
    assert alias["plan"] == canonical["plan"]
    assert alias["action"] == "worker-health"


def test_worker_health_confirm_parses_running_and_unhealthy(monkeypatch, capsys):
    healthy = json.dumps({"Status": "running", "Health": {"Status": "healthy"}})
    fake = install_fake(monkeypatch, lambda argv: completed(argv, 0, healthy))
    planned = plan_via_main(capsys, ["worker-health", "--worker", "email-worker"])
    capsys.readouterr()
    rc = maint.main(
        [
            "worker-health", "--worker", "email-worker",
            "--confirm-hash", planned["plan_hash"],
        ]
    )
    assert rc == 0
    result = json.loads(capsys.readouterr().out)["results"][0]
    assert result["healthy"] is True
    assert result["status"] == "running"
    assert result["health"] == "healthy"
    assert len(fake.calls) == 1

    sick = json.dumps({"Status": "exited"})
    install_fake(monkeypatch, lambda argv: completed(argv, 0, sick))
    rc = maint.main(
        [
            "worker-health", "--worker", "email-worker",
            "--confirm-hash", planned["plan_hash"],
        ]
    )
    assert rc == 1
    result = json.loads(capsys.readouterr().out)["results"][0]
    assert result["healthy"] is False
    assert result["status"] == "exited"


def test_worker_restart_is_single_targeted_step(monkeypatch, capsys):
    fake = install_fake(monkeypatch, lambda argv: completed(argv, 0, "email-worker"))
    planned = plan_via_main(capsys, ["worker-restart", "--worker", "email-worker"])
    assert fake.calls == []
    assert planned["plan"]["steps"] == [
        {
            "label": "restart email-worker",
            "argv": ["docker", "restart", "email-worker"],
        }
    ]
    capsys.readouterr()
    rc = maint.main(
        [
            "worker-restart", "--worker", "email-worker",
            "--confirm-plan-hash", planned["plan_hash"],
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert [call[0] for call in fake.calls] == [
        ["docker", "restart", "email-worker"]
    ]


def test_worker_restart_profiled_and_missing_container(monkeypatch, capsys):
    fake = install_fake(
        monkeypatch, lambda argv: completed(argv, 0, "embedding-worker\n")
    )
    planned = plan_via_main(
        capsys, ["worker-restart", "--worker", "embedding-worker"]
    )
    assert planned["plan"]["steps"] == [
        {
            "label": "restart embedding-worker",
            "argv": ["docker", "restart", "embedding-worker"],
        }
    ]
    capsys.readouterr()
    rc = maint.main(
        [
            "worker-restart", "--worker", "embedding-worker",
            "--confirm-hash", planned["plan_hash"],
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert [call[0] for call in fake.calls] == [
        ["docker", "restart", "embedding-worker"]
    ]

    missing_err = "Error response from daemon: No such container: embedding-worker-remote"
    missing_fake = install_fake(
        monkeypatch, lambda argv: completed(argv, 1, "", missing_err)
    )
    planned_remote = plan_via_main(
        capsys, ["worker-restart", "--worker", "embedding-worker-remote"]
    )
    capsys.readouterr()
    rc = maint.main(
        [
            "worker-restart", "--worker", "embedding-worker-remote",
            "--confirm-hash", planned_remote["plan_hash"],
        ]
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["results"][0]["returncode"] == 1
    assert "No such container" in payload["results"][0]["stderr"]
    assert [call[0] for call in missing_fake.calls] == [
        ["docker", "restart", "embedding-worker-remote"]
    ]


@pytest.mark.parametrize(
    "worker",
    [
        "memory-db",
        "agentmemory",
        "ollama",
        "personal-hub",
        "all",
        "*",
        "email-worker,email-worker",
        "email-worker; rm -rf /",
        "email-worker && reboot",
        "../email-worker",
        "Email-Worker",
        "email_worker",
        "",
        "-x",
    ],
)
def test_worker_restart_rejects_non_allowlisted_names(worker):
    with pytest.raises(ValueError, match="Unknown worker|required"):
        maint.build_plan("worker-restart", worker=worker)
    with pytest.raises(ValueError, match="Unknown worker"):
        maint.build_plan("worker-health", worker=worker)


def test_worker_restart_requires_exactly_one_worker(capsys):
    with pytest.raises(SystemExit) as excinfo:
        maint.main(["worker-restart"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        maint.main(["worker-restart", "--worker", "memory-db"])
    assert excinfo.value.code == 2
    with pytest.raises(ValueError, match="required"):
        maint.build_plan("worker-restart", worker=None)


def test_runner_failure_is_recorded_not_raised(monkeypatch, capsys):
    def raising(argv, timeout=None):
        raise FileNotFoundError("docker missing")

    monkeypatch.setattr(maint, "run_command", raising)
    planned = plan_via_main(capsys, ["worker-health", "--worker", "docs-worker"])
    capsys.readouterr()
    rc = maint.main(
        [
            "worker-health", "--worker", "docs-worker",
            "--confirm-hash", planned["plan_hash"],
        ]
    )
    assert rc == 1
    result = json.loads(capsys.readouterr().out)["results"][0]
    assert result["returncode"] is None
    assert "docker missing" in result["error"]


def test_plan_hash_changes_with_any_param_change():
    base = maint.build_plan("pump", limit=100, seed=0, install=False)
    assert maint.compute_plan_hash(base) == maint.compute_plan_hash(
        maint.build_plan("pump", limit=100, seed=0, install=False)
    )
    for changed in (
        maint.build_plan("pump", limit=101),
        maint.build_plan("pump", seed=1),
        maint.build_plan("pump", install=True),
        maint.build_plan("worker-restart", worker="docs-worker"),
    ):
        assert maint.compute_plan_hash(changed) != maint.compute_plan_hash(base)


def test_no_arbitrary_command_surface():
    with pytest.raises(SystemExit) as excinfo:
        maint.main(["shell", "echo", "hi"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        maint.main(["pump", "--cmd", "rm -rf /"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        maint.main(["worker-restart", "--worker", "email-worker", "extra"])
    assert excinfo.value.code == 2
    with pytest.raises(ValueError, match="Unknown action"):
        maint.build_plan("rm-rf")
    source = SCRIPT.read_text(encoding="utf-8")
    for needle in ("shell" + "=True", "os" + ".system", "ev" + "al(", "Pop" + "en"):
        assert needle not in source
    assert "subprocess.run" in source


def test_validate_argv_rejects_other_programs_and_controls():
    with pytest.raises(ValueError, match="Program not allowed"):
        maint.validate_argv(["/bin/rm", "-rf", "/"])
    with pytest.raises(ValueError, match="control"):
        maint.validate_argv(["docker", "ps\nid"])
    with pytest.raises(ValueError):
        maint.validate_argv([])
    with pytest.raises(ValueError):
        maint.validate_argv("docker ps")


def test_cli_subprocess_dry_run_snapshot_creates_nothing(tmp_path):
    source = tmp_path / "state"
    source.mkdir()
    target = tmp_path / "snap"
    done = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "snapshot", "--source", str(source), "--target", str(target),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0
    payload = json.loads(done.stdout)
    assert payload["status"] == "planned"
    assert not target.exists()
