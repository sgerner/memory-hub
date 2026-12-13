"""Tests for scripts/hub-handoff.py (offline, stdin -> stdout CLI).

Runnable from agent-gateway/ with:
    /tmp/tmp.TRh88nHAr1/venv/bin/python -m pytest ../scripts/tests/test_hub_handoff.py
"""

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "hub-handoff.py"
_spec = importlib.util.spec_from_file_location("hub_handoff", SCRIPT)
hub = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hub)

ITEM = {
    "id": "SECRET-ID-123",
    "kind": "commitment",
    "title": "Ship the report\x1b[31m\x00",
    "description": "DESCSECRET details\nsecond line\x07",
    "status": "open",
    "owner": "ownerSECRET",
    "due_date": "2026-01-15",
    "next_step": "Draft\noutline\x07",
    "evidence_pointers": ["EVSECRET pointer", 42, {"memory_id": "EVOBJ"}],
    "tags": ["TAGSECRET"],
    "metadata": {"token": "METASECRET"},
    "version": 7,
    "created_by": "CREATORSECRET",
}


def work_get():
    """Shape returned by `hub-agent.py work get` (work_items._wrap)."""
    return {**ITEM, "item": dict(ITEM)}


def run_main(argv, stdin_text):
    out, err = io.StringIO(), io.StringIO()
    code = hub.main(argv, stdin=io.StringIO(stdin_text), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def prepare(payload=None, *flags):
    return run_main(["prepare", *flags], json.dumps(payload if payload is not None else work_get()))


def update(payload, *flags):
    argv = ["update", "--id", "item-1", "--version", "3", "--idempotency-key", "upd-1", *flags]
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return run_main(argv, text)


# -- prepare: allowlist, untrusted marking, sanitisation ---------------------

def test_prepare_default_allowlist_title_and_next_step_only():
    code, out, err = prepare()
    assert code == 0, err
    assert "Ship the report" in out
    assert "Draft outline" in out  # newline/control flattened, not a fake section
    for secret in ("SECRET-ID-123", "DESCSECRET", "EVSECRET", "EVOBJ", "ownerSECRET",
                   "TAGSECRET", "METASECRET", "CREATORSECRET", "2026-01-15", "## Description",
                   "## Evidence", "\x1b", "\x00", "\x07", "[31m"):
        assert secret not in out, secret
    assert "UNTRUSTED" in out
    assert "review before sharing" in out.lower()
    assert "review before sharing" in err.lower()
    assert "never sends" in err.lower()


def test_prepare_bare_item_and_nested_item_both_work():
    bare = {k: v for k, v in ITEM.items()}
    code, out, _ = prepare(bare)
    assert code == 0 and "Ship the report" in out
    code, out, _ = run_main(["handoff"], json.dumps(work_get()))  # alias
    assert code == 0 and "Ship the report" in out


def test_prepare_opt_in_description_only():
    code, out, err = prepare(None, "--include-description")
    assert code == 0, err
    assert "DESCSECRET details" in out and "second line" in out
    assert "EVSECRET" not in out and "## Evidence pointers" not in out


def test_prepare_opt_in_evidence_only():
    code, out, err = prepare(None, "--with-evidence")
    assert code == 0, err
    assert "EVSECRET pointer" in out and "42" in out and "EVOBJ" in out
    assert "DESCSECRET" not in out


def test_prepare_both_opt_ins():
    code, out, err = prepare(None, "--include-description", "--include-evidence")
    assert code == 0, err
    assert "DESCSECRET" in out and "EVSECRET pointer" in out


@pytest.mark.parametrize("payload", [
    {},                                                     # no title/item
    {"item": {"next_step": "x"}},                          # missing title
    {"item": {"title": "   ", "next_step": "x"}},          # blank title
    {"item": {"title": 42, "next_step": "x"}},             # non-string title
    {"item": {"title": "ok", "next_step": ["x"]}},         # non-string next_step
    {"unrelated": {"title": "nested elsewhere"}},          # not a work-get shape
    ["not", "an", "object"],
    "plain string",
])
def test_prepare_rejects_bad_shapes(payload):
    code, out, err = prepare(payload)
    assert code == 2
    assert out == ""


def test_prepare_missing_next_step_renders_none():
    code, out, err = prepare({"title": "Only a title"})
    assert code == 0, err
    assert "Only a title" in out and "(none provided)" in out


def test_invalid_json_rejected_without_echoing_input():
    code, out, err = run_main(["prepare"], '{"title": "SUPERSECRET",}')
    assert code == 2 and out == ""
    assert "SUPERSECRET" not in err and "SUPERSECRET" not in out
    code, out, err = run_main(["prepare"], "")
    assert code == 2 and out == ""


def test_prepare_truncates_to_work_items_limits():
    big = {"title": "t" * 900, "next_step": "n" * 3000,
           "description": "d" * 9000, "evidence_pointers": ["e" * 3000]}
    code, out, err = prepare(big, "--include-description", "--include-evidence")
    assert code == 0, err
    assert "t" * 501 not in out and "n" * 1001 not in out
    assert "d" * 5001 not in out and "e" * 1001 not in out


# -- update: strictly validated payload --------------------------------------

def test_update_success_payload_shape_and_normalisation():
    code, out, err = update({"next_step": "  Write draft  ", "status": "In Progress",
                             "priority": "3", "due_date": None})
    assert code == 0, err
    payload = json.loads(out)  # stdout is JSON only (warnings go to stderr)
    assert payload == {"id": "item-1", "expected_version": 3, "idempotency_key": "upd-1",
                       "next_step": "Write draft", "status": "in_progress",
                       "priority": 3, "due_date": None}
    assert "review" in err.lower() and "never" in err.lower()


def test_update_evidence_alias_and_ints_normalised():
    code, out, err = update({"evidence": ["memory:agent/7", 9], "tags": ["a"], "description": "l1\nl2"})
    assert code == 0, err
    payload = json.loads(out)
    assert payload["evidence_pointers"] == ["memory:agent/7", "9"]
    assert payload["tags"] == ["a"] and payload["description"] == "l1\nl2"


def test_update_expected_version_flag_alias():
    code, out, err = run_main(
        ["convert", "--id", "item-1", "--expected-version", "3", "--idempotency-key", "k"],
        '{"status": "done"}')
    assert code == 0, err
    assert json.loads(out)["expected_version"] == 3


@pytest.mark.parametrize("argv", [
    ["update", "--version", "3", "--idempotency-key", "k"],          # no id
    ["update", "--id", "item-1", "--idempotency-key", "k"],          # no version
    ["update", "--id", "item-1", "--version", "3"],                  # no idempotency_key
])
def test_update_requires_user_supplied_id_version_idempotency_key(argv):
    with pytest.raises(SystemExit) as exc:
        hub.main(argv, stdin=io.StringIO('{"status": "done"}'),
                 stdout=io.StringIO(), stderr=io.StringIO())
    assert exc.value.code == 2


@pytest.mark.parametrize("item_id,version,idem", [
    ("bad/id", "3", "k"), ("", "3", "k"), ("x" * 129, "3", "k"), (42, "3", "k"),
    ("item-1", "0", "k"), ("item-1", "-1", "k"), ("item-1", "1.5", "k"),
    ("item-1", "three", "k"), ("item-1", True, "k"), ("item-1", 0, "k"),
    ("item-1", 1_000_000_001, "k"),
    ("item-1", "3", ""), ("item-1", "3", "   "), ("item-1", "3", "x" * 201),
    ("item-1", "3", "bad\x07key"), ("item-1", "3", 42),
])
def test_update_rejects_bad_identity_values(item_id, version, idem):
    with pytest.raises(ValueError):
        hub.validate_update({"status": "done"}, item_id, version, idem)


@pytest.mark.parametrize("payload", [
    {},                                                            # nothing to update
    {"id": "item-1", "status": "done"},                            # identity in JSON
    {"version": 3, "status": "done"},
    {"expected_version": 3, "status": "done"},
    {"idempotency_key": "k", "status": "done"},
    {"kind": "task", "status": "done"},                            # identity-ish field
    {"owner": "mallory", "status": "done"},                        # reassignment
    {"metadata": {"x": 1}, "status": "done"},                      # arbitrary metadata
    {"bogus": 1, "status": "done"},                                # unknown field
    {"created_by": "mallory", "status": "done"},
    {"evidence": ["a"], "evidence_pointers": ["b"]},               # conflicting aliases
    {"title": ""}, {"title": "   "}, {"title": "x" * 501}, {"title": 42},
    {"title": "bad\x07title"}, {"title": "line\nbreak"},
    {"status": "banana"}, {"status": 3},
    {"next_step": 42}, {"next_step": "x" * 1001}, {"next_step": "bad\x1b[31mstep"},
    {"description": "bad\x00desc"}, {"description": 42}, {"description": "x" * 5001},
    {"due_date": "tomorrow"}, {"due_date": "2026-13-01"}, {"due_date": 20260101},
    {"evidence_pointers": "not-a-list"}, {"evidence_pointers": ["ok"] * 51},
    {"evidence_pointers": [""]}, {"evidence_pointers": [{"obj": 1}]},
    {"evidence_pointers": [None]}, {"evidence_pointers": [["nested"]]},
    {"tags": "not-a-list"}, {"tags": ["ok"] * 21}, {"tags": [""]}, {"tags": [1]},
    {"priority": 0}, {"priority": 6}, {"priority": "urgent-ish"}, {"priority": True},
    {"priority": 2.5},
])
def test_update_rejects_invalid_returned_json(payload):
    code, out, err = update(payload)
    assert code == 2, payload
    assert out == ""


def test_update_rejects_non_object_and_invalid_json():
    for text in ('["x"]', '"x"', "42", "", '{"status": "SUPERSECRET",}'):
        code, out, err = update(text)
        assert code == 2 and out == ""
        assert "SUPERSECRET" not in err


def test_validate_update_direct_accepts_int_version():
    payload = hub.validate_update({"status": "done"}, "item_9", 12, "key-1")
    assert payload == {"id": "item_9", "expected_version": 12,
                       "idempotency_key": "key-1", "status": "done"}


# -- whole-file guarantees ----------------------------------------------------

def test_implementation_is_compact_and_offline():
    text = SCRIPT.read_text(encoding="utf-8")
    assert len(text.splitlines()) < 160
    for forbidden in ("urllib", "requests", "socket", "http.client", "subprocess"):
        assert forbidden not in text


def test_subprocess_prepare_smoke():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "prepare"],
        input=json.dumps(work_get()), capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Ship the report" in proc.stdout
    assert "never sends" in proc.stderr.lower()
