#!/usr/bin/env python3
"""Human-approved maintenance actions with plan-hash confirmation.

Only four explicit operator commands exist: snapshot, pump,
worker-health and worker-restart. There is no free-form command
input. Every invocation first prints a deterministic plan and its
SHA-256 hash and runs nothing. Execution happens only when the
operator re-runs the same command with --confirm-hash set to that
exact hash (and without --dry-run). Arguments are always passed
as argv lists to subprocess.run; no shell is involved.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKUP_SCRIPT = ROOT / "backup-personal-state.py"
PUMP_SCRIPT = ROOT / "hub-pump.py"

PLAN_VERSION = 1
ACTIONS = ("snapshot", "pump", "worker-health", "worker-restart")
ACTION_ALIASES = {"health": "worker-health"}

# Root-compose worker services eligible for health checks and for a
# targeted restart. Container names equal service names for each of
# these in compose.yml (verified against the checked-in file). Core
# services such as memory-db and agentmemory are deliberately not
# restart targets of this tool.
#
# DEFAULT_WORKERS are the 9 standard local-stack workers checked by
# default `worker-health`. OPTIONAL_WORKERS (behind optional Compose
# profiles) remain allowlisted for explicit `--worker` checks and
# restarts, but are omitted from default `worker-health`.
DEFAULT_WORKERS = (
    "docs-worker",
    "email-worker",
    "embedding-worker",
    "enricher-worker",
    "enricher-worker-email-remote",
    "enricher-worker-opencode",
    "github-worker",
    "obsidian-worker",
    "reflection-worker",
)
OPTIONAL_WORKERS = ("embedding-worker-remote",)
WORKERS = tuple(sorted(DEFAULT_WORKERS + OPTIONAL_WORKERS))
WORKER_SET = frozenset(WORKERS)
WORKER_CONTAINERS = {name: name for name in WORKERS}

STEP_TIMEOUTS = {
    "snapshot": 3600,
    "pump": 600,
    "worker-health": 30,
    "worker-restart": 300,
}
DEFAULT_TIMEOUT = 120
OUTPUT_HEAD_LIMIT = 2000
_HASH_RE = re.compile(r"[0-9a-f]{64}")


def canonical_bytes(plan) -> bytes:
    return json.dumps(
        plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def compute_plan_hash(plan) -> str:
    return hashlib.sha256(canonical_bytes(plan)).hexdigest()


plan_hash = compute_plan_hash


def validate_worker(name, *, required=False):
    if name is None:
        if required:
            raise ValueError("A worker service is required")
        return None
    if name not in WORKER_SET:
        allowed = ", ".join(WORKERS)
        raise ValueError(f"Unknown worker {name!r}; allowed workers: {allowed}")
    return name


def validate_argv(argv):
    if not isinstance(argv, (list, tuple)) or not argv:
        raise ValueError("Expected a non-empty argv list")
    if any(not isinstance(item, str) for item in argv):
        raise ValueError("argv entries must be strings")
    if any(any(ord(char) < 32 for char in item) for item in argv):
        raise ValueError("argv entries must not contain control characters")
    if argv[0] not in ("docker", sys.executable):
        raise ValueError(f"Program not allowed: {argv[0]!r}")
    return list(argv)


def run_command(argv, timeout=None):
    """Run one allowlisted argv list. This is the only execution seam."""
    checked = validate_argv(argv)
    return subprocess.run(
        checked,
        cwd=ROOT.parent,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def parse_worker_state(stdout, returncode):
    """Read `docker inspect` state JSON; tolerate plain-text status."""
    if returncode != 0:
        return "unavailable", None, False
    text = (stdout or "").strip()
    try:
        state = json.loads(text)
    except (TypeError, ValueError):
        state = None
    if isinstance(state, dict) and isinstance(state.get("Status"), str):
        status = state["Status"]
        health = state.get("Health")
        health_status = health.get("Status") if isinstance(health, dict) else None
        healthy = status == "running" and health_status in (None, "healthy")
        return status, health_status, healthy
    first = text.split()[0].lower() if text.split() else "unknown"
    return first, None, first == "running"


def _head(text, limit=OUTPUT_HEAD_LIMIT):
    value = text or ""
    if len(value) <= limit:
        return value
    return value[:limit] + "...[truncated]"


def _snapshot_plan(source, target, mail_journal):
    source_path = Path(source).expanduser()
    if source_path.is_symlink() or not source_path.is_dir():
        raise ValueError("Snapshot source must be an existing directory")
    target_path = Path(target).expanduser()
    if target_path.is_symlink() or target_path.exists():
        raise ValueError("Snapshot target must be a new path that does not exist")
    resolved_source = source_path.resolve()
    resolved_target = target_path.resolve()
    if resolved_target.is_relative_to(resolved_source):
        raise ValueError("Snapshot target must be outside the source directory")
    if resolved_source.is_relative_to(resolved_target):
        raise ValueError("Snapshot source must not be inside the target path")
    mail_path = None
    if mail_journal is not None:
        mail_path = Path(mail_journal).expanduser()
        if mail_path.is_symlink() or not mail_path.is_dir():
            raise ValueError("Mail journal must be an existing directory")
    argv = [
        sys.executable,
        str(BACKUP_SCRIPT),
        "backup",
        str(source_path),
        str(target_path),
    ]
    if mail_path is not None:
        argv += ["--mail-journal", str(mail_path)]
    params = {
        "source": str(source_path),
        "target": str(target_path),
        "mail_journal": str(mail_path) if mail_path is not None else None,
    }
    return params, [{"label": "backup-personal-state", "argv": argv}]


def _pump_plan(limit, seed, install):
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("Pump limit must be an integer")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("Pump seed must be an integer")
    if not 0 <= limit <= 10000:
        raise ValueError("Pump limit must be between 0 and 10000")
    if seed < 0:
        raise ValueError("Pump seed must not be negative")
    argv = [sys.executable, str(PUMP_SCRIPT)]
    if install:
        argv.append("--install")
    if seed:
        argv += ["--seed", str(seed)]
    argv += ["--limit", str(limit)]
    params = {"limit": limit, "seed": seed, "install": bool(install)}
    return params, [{"label": "hub-pump", "argv": argv}]


def _health_plan(worker):
    validate_worker(worker)
    targets = [worker] if worker is not None else list(DEFAULT_WORKERS)
    steps = []
    for name in targets:
        container = WORKER_CONTAINERS[name]
        steps.append(
            {
                "label": f"inspect {container}",
                "argv": [
                    "docker",
                    "inspect",
                    "--format",
                    "{{json .State}}",
                    container,
                ],
            }
        )
    return {"worker": worker}, steps


def _restart_plan(worker):
    validate_worker(worker, required=True)
    container = WORKER_CONTAINERS[worker]
    params = {"worker": worker}
    steps = [
        {
            "label": f"restart {container}",
            "argv": ["docker", "restart", container],
        }
    ]
    return params, steps


def build_plan(
    action,
    *,
    source=None,
    target=None,
    mail_journal=None,
    limit=100,
    seed=0,
    install=False,
    worker=None,
):
    """Build a deterministic plan dict. Pure: writes nothing, runs nothing."""
    action = ACTION_ALIASES.get(action, action)
    if action == "snapshot":
        if source is None or target is None:
            raise ValueError("Snapshot requires --source and --target")
        params, steps = _snapshot_plan(source, target, mail_journal)
    elif action == "pump":
        params, steps = _pump_plan(limit, seed, install)
    elif action == "worker-health":
        params, steps = _health_plan(worker)
    elif action == "worker-restart":
        params, steps = _restart_plan(worker)
    else:
        raise ValueError(f"Unknown action {action!r}; allowed: {', '.join(ACTIONS)}")
    return {"version": PLAN_VERSION, "action": action, "params": params, "steps": steps}


def run_plan(plan, runner=None):
    """Run a confirmed plan step by step. Returns (results, ok)."""
    run = run_command if runner is None else runner
    timeout = STEP_TIMEOUTS.get(plan["action"], DEFAULT_TIMEOUT)
    results = []
    ok = True
    for step in plan["steps"]:
        argv = validate_argv(step["argv"])
        try:
            completed = run(argv, timeout=timeout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            results.append(
                {
                    "label": step["label"],
                    "argv": argv,
                    "returncode": None,
                    "error": str(exc),
                    "stdout": "",
                    "stderr": "",
                }
            )
            ok = False
            if plan["action"] != "worker-health":
                break
            continue
        stdout = getattr(completed, "stdout", "") or ""
        stderr = getattr(completed, "stderr", "") or ""
        result = {
            "label": step["label"],
            "argv": argv,
            "returncode": completed.returncode,
            "stdout": _head(stdout),
            "stderr": _head(stderr),
        }
        if plan["action"] == "worker-health":
            status, health_status, healthy = parse_worker_state(
                stdout, completed.returncode
            )
            result["worker"] = plan["params"].get("worker") or step["label"].removeprefix(
                "inspect "
            )
            result["status"] = status
            result["health"] = health_status
            result["healthy"] = healthy
            if not healthy:
                ok = False
        elif completed.returncode != 0:
            ok = False
        results.append(result)
        if completed.returncode != 0 and plan["action"] != "worker-health":
            break
    if plan["action"] == "worker-health":
        ok = ok and len(results) == len(plan["steps"]) and all(
            result.get("healthy") for result in results
        )
    return results, ok


def build_parser():
    parser = argparse.ArgumentParser(
        prog="hub-maintenance.py",
        description=(
            "Human-approved maintenance: snapshot, pump, worker-health, "
            "worker-restart. Prints a plan first; execution requires the "
            "exact --confirm-hash of that plan. No arbitrary commands."
        ),
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan only; never execute (overrides --confirm-hash)",
    )
    common.add_argument(
        "--confirm-hash",
        "--confirm-plan-hash",
        dest="confirm_hash",
        metavar="SHA256",
        help="exact plan hash from a prior plan run; required to execute",
    )
    commands = parser.add_subparsers(dest="action", required=True)

    snapshot = commands.add_parser(
        "snapshot",
        parents=[common],
        help="plan a personal-state snapshot via backup-personal-state.py",
    )
    snapshot.add_argument("--source", required=True, help="existing state directory")
    snapshot.add_argument("--target", required=True, help="new snapshot directory")
    snapshot.add_argument("--mail-journal", help="optional mail journal directory")

    pump = commands.add_parser(
        "pump", parents=[common], help="plan one hub-pump.py delivery run"
    )
    pump.add_argument("--limit", type=int, default=100)
    pump.add_argument("--seed", type=int, default=0)
    pump.add_argument("--install", action="store_true")

    health = commands.add_parser(
        "worker-health",
        aliases=["health"],
        parents=[common],
        help="plan docker inspect health probes for one or all default local workers",
    )
    health.add_argument(
        "--worker",
        choices=WORKERS,
        help="single worker (default: all default local workers; pass optional workers explicitly)",
    )

    restart = commands.add_parser(
        "worker-restart",
        parents=[common],
        help="plan a targeted docker restart of one worker container",
    )
    restart.add_argument("--worker", required=True, choices=WORKERS)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    action = ACTION_ALIASES.get(args.action, args.action)
    try:
        plan = build_plan(
            action,
            source=getattr(args, "source", None),
            target=getattr(args, "target", None),
            mail_journal=getattr(args, "mail_journal", None),
            limit=getattr(args, "limit", 100),
            seed=getattr(args, "seed", 0),
            install=getattr(args, "install", False),
            worker=getattr(args, "worker", None),
        )
    except ValueError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 2
    expected = compute_plan_hash(plan)
    if args.dry_run or args.confirm_hash is None:
        print(
            json.dumps(
                {
                    "status": "planned",
                    "dry_run": True,
                    "action": action,
                    "plan": plan,
                    "plan_hash": expected,
                    "executed": False,
                }
            )
        )
        return 0
    if not _HASH_RE.fullmatch(args.confirm_hash) or not hmac.compare_digest(
        expected, args.confirm_hash
    ):
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": (
                        "Plan hash confirmation does not match the current "
                        "plan; nothing was executed."
                    ),
                }
            ),
            file=sys.stderr,
        )
        return 2
    results, ok = run_plan(plan)
    print(
        json.dumps(
            {
                "status": "executed",
                "dry_run": False,
                "action": action,
                "plan": plan,
                "plan_hash": expected,
                "executed": True,
                "ok": ok,
                "results": results,
            }
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
