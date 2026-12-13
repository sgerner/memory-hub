import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from work_items import run  # noqa: E402


@pytest.fixture()
def db(tmp_path):
    return str(tmp_path / "work-items.db")


def create(db, actor="alice", **overrides):
    args = {
        "kind": "commitment",
        "title": "Ship the report",
        "description": "Quarterly report",
        "owner": "alice",
        "due_date": "2026-01-15",
        "next_step": "Draft outline",
        "evidence_pointers": ["memory:agent/42", "https://example.invalid/doc"],
    }
    args.update(overrides)
    return run(db, actor, "create", args)


def test_create_defaults_and_get_shared_workspace(db):
    created = create(db)
    item = created["item"]
    assert created["id"] == item["id"]
    assert item["kind"] == "commitment"
    assert item["type"] == "commitment"
    assert item["title"] == "Ship the report"
    assert item["status"] == "open"
    assert item["owner"] == "alice"
    assert item["due_date"] == "2026-01-15"
    assert item["due"] == "2026-01-15"
    assert item["next_step"] == "Draft outline"
    assert item["evidence_pointers"][0] == "memory:agent/42"
    assert item["evidence"] == item["evidence_pointers"]
    assert item["version"] == 1
    assert item["created_by"] == "alice"
    assert item["updated_by"] == "alice"
    assert item["created_at"] and item["updated_at"]

    # A different actor in the same trusted workspace can read it.
    fetched = run(db, "bob", "get", {"id": item["id"]})
    assert fetched["item"] == item
    assert fetched["id"] == item["id"]


def test_create_owner_defaults_to_actor_and_kind_aliases(db):
    # owner omitted means "use the actor" for create.
    result = run(db, "carol", "create", {
        "kind": "decisions", "title": "Use SQLite", "description": "Chosen",
    })
    assert result["item"]["kind"] == "decision"
    assert result["item"]["owner"] == "carol"
    assert result["item"]["description"] == "Chosen"
    assert result["item"]["evidence_pointers"] == []
    assert result["item"]["due_date"] is None


@pytest.mark.parametrize("kind,plural", [
    ("commitment", "commitments"),
    ("decision", "decisions"),
    ("handoff", "handoffs"),
    ("objective", "objectives"),
])
def test_all_kinds(db, kind, plural):
    singular = run(db, "a", "create", {"kind": kind, "title": kind})["item"]
    assert singular["kind"] == kind
    listed = run(db, "a", "list", {"kind": plural})
    assert [i["id"] for i in listed["items"]] == [singular["id"]]


def test_list_filters_pagination_and_total(db):
    a = create(db, title="Alpha", owner="alice")["item"]
    b = create(db, title="Beta", kind="objective", owner="bob", status="in_progress",
               next_step="Beta step")["item"]
    c = create(db, title="Gamma", kind="handoff", owner="alice", status="done")["item"]

    all_items = run(db, "x", "list", {})
    assert all_items["total"] == 3
    assert [i["id"] for i in all_items["items"]] == [a["id"], b["id"], c["id"]]
    assert all_items["work_items"] == all_items["items"]

    assert [i["id"] for i in run(db, "x", "list", {"owner": "alice"})["items"]] == [a["id"], c["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"status": "done"})["items"]] == [c["id"]]
    assert [i["id"] for i in run(db, "x", "list", {"search": "beta"})["items"]] == [b["id"]]

    page = run(db, "x", "list", {"limit": 2, "offset": 2})
    assert [i["id"] for i in page["items"]] == [c["id"]]
    assert page["total"] == 3 and page["has_more"] is False
    first = run(db, "x", "list", {"limit": 2})
    assert first["has_more"] is True


def test_list_overdue(db):
    create(db, title="Late", due_date="2000-01-01")
    create(db, title="Future", due_date="2999-01-01")
    create(db, title="Done late", due_date="2000-01-01", status="done")
    overdue = run(db, "x", "list", {"overdue": True})
    assert [i["title"] for i in overdue["items"]] == ["Late"]


def test_update_optimistic_concurrency_and_history(db):
    item = create(db)["item"]
    updated = run(db, "bob", "update", {
        "id": item["id"], "expected_version": 1,
        "status": "in_progress", "next_step": "Write draft",
    })
    assert updated["item"]["version"] == 2
    assert updated["item"]["status"] == "in_progress"
    assert updated["item"]["next_step"] == "Write draft"
    assert updated["item"]["updated_by"] == "bob"
    assert updated["item"]["created_by"] == "alice"

    with pytest.raises(ValueError, match="version conflict"):
        run(db, "bob", "update", {
            "id": item["id"], "expected_version": 1, "status": "done",
        })

    again = run(db, "alice", "update", {
        "id": item["id"], "expected_version": 2, "status": "done",
        "due_date": None, "evidence_pointers": ["memory:agent/99"],
    })["item"]
    assert again["version"] == 3
    assert again["due_date"] is None
    assert again["evidence_pointers"] == ["memory:agent/99"]

    history = run(db, "anyone", "history", {"id": item["id"]})
    assert history["id"] == item["id"]
    entries = history["history"]
    assert [e["version"] for e in entries] == [1, 2, 3]
    assert [e["actor"] for e in entries] == ["alice", "bob", "alice"]
    assert entries[0]["action"] == "create"
    assert entries[1]["status"] == "in_progress"
    assert "status" in entries[1]["changed_fields"]
    assert entries[2]["item"]["status"] == "done"
    assert entries[2]["snapshot"]["version"] == 3


def test_get_specific_version(db):
    item = create(db)["item"]
    run(db, "bob", "update", {"id": item["id"], "expected_version": 1, "title": "Renamed"})
    old = run(db, "x", "get", {"id": item["id"], "version": 1})
    assert old["item"]["title"] == "Ship the report"
    assert old["item"]["version"] == 1


def test_idempotent_create_replay(db):
    payload = {"kind": "objective", "title": "Grow", "idempotency_key": "req-1"}
    first = run(db, "alice", "create", payload)
    second = run(db, "alice", "create", dict(payload))
    assert second["item"] == first["item"]
    assert run(db, "alice", "list", {})["total"] == 1

    with pytest.raises(ValueError, match="idempotency"):
        run(db, "alice", "create", {**payload, "title": "Different"})


def test_idempotent_create_with_client_id(db):
    payload = {"id": "item-1", "kind": "decision", "title": "Decide", "owner": "alice"}
    first = run(db, "alice", "create", payload)
    assert first["item"]["id"] == "item-1"
    second = run(db, "bob", "create", dict(payload))
    assert second["item"]["id"] == "item-1"
    assert run(db, "alice", "list", {})["total"] == 1
    with pytest.raises(ValueError):
        run(db, "alice", "create", {**payload, "title": "Other"})


def test_idempotent_update_replay_does_not_bump_version(db):
    item = create(db)["item"]
    payload = {
        "id": item["id"], "expected_version": 1,
        "status": "blocked", "idempotency_key": "upd-1",
    }
    first = run(db, "alice", "update", payload)
    assert first["item"]["version"] == 2
    second = run(db, "alice", "update", dict(payload))
    assert second["item"] == first["item"]
    assert run(db, "alice", "history", {"id": item["id"]})["total"] == 2

    with pytest.raises(ValueError, match="idempotency"):
        run(db, "alice", "update", {**payload, "status": "done"})


def test_update_without_expected_version_is_unconditional(db):
    item = create(db)["item"]
    updated = run(db, "bob", "update", {"id": item["id"], "title": "New title"})
    assert updated["item"]["version"] == 2
    assert updated["item"]["title"] == "New title"


def test_evidence_and_alias_fields(db):
    result = run(db, "alice", "create", {
        "type": "handoff", "name": "Hand over keys",
        "assigned_to": "dave", "deadline": "2026-02-01T09:30:00Z",
        "next_action": "Pair review", "evidence": "memory:agent/7",
        "content": "Details here",
    })
    item = result["item"]
    assert item["kind"] == "handoff"
    assert item["title"] == "Hand over keys"
    assert item["owner"] == "dave"
    assert item["due_date"] == "2026-02-01T09:30:00Z"
    assert item["next_step"] == "Pair review"
    assert item["evidence_pointers"] == ["memory:agent/7"]
    assert item["description"] == "Details here"

    with_evidence_obj = run(db, "alice", "create", {
        "kind": "decision", "title": "Pick vendor",
        "evidence_pointers": [{"memory_id": "m-1", "category": "agent"}],
    })
    assert with_evidence_obj["item"]["evidence_pointers"] == [
        {"memory_id": "m-1", "category": "agent"}
    ]


def test_title_falls_back_to_description(db):
    result = run(db, "alice", "create", {
        "kind": "commitment", "description": "Only a description",
    })
    assert result["item"]["title"] == "Only a description"


def test_durability_across_calls(db):
    item = create(db)["item"]
    assert Path(db).exists()
    assert run(db, "z", "get", {"id": item["id"]})["item"]["id"] == item["id"]


@pytest.mark.parametrize("args", [
    {},
    {"kind": "commitment"},
    {"kind": "commitment", "title": ""},
    {"kind": "commitment", "title": "   "},
    {"kind": "nonsense", "title": "x"},
    {"kind": "commitment", "title": "x" * 501},
    {"kind": "commitment", "title": "x", "status": "banana"},
    {"kind": "commitment", "title": "x", "due_date": "2026-13-01"},
    {"kind": "commitment", "title": "x", "due_date": "tomorrow"},
    {"kind": "commitment", "title": "x", "owner": ""},
    {"kind": "commitment", "title": "x", "evidence_pointers": ["ok"] * 51},
    {"kind": "commitment", "title": "x", "evidence_pointers": [object()]},
    {"kind": "commitment", "title": "x", "bogus_field": 1},
    {"kind": "commitment", "title": "x", "created_by": "mallory"},
    {"kind": "commitment", "title": 42},
    {"kind": "commitment", "title": "x", "next_step": 42},
])
def test_create_validation(db, args):
    with pytest.raises(ValueError):
        run(db, "alice", "create", args)
    assert run(db, "alice", "list", {})["total"] == 0


@pytest.mark.parametrize("call", [
    lambda db: run(db, "alice", "get", {"id": "missing"}),
    lambda db: run(db, "alice", "get", {}),
    lambda db: run(db, "alice", "get", {"id": "bad/id"}),
    lambda db: run(db, "alice", "history", {"id": "missing"}),
    lambda db: run(db, "alice", "update", {"id": "missing", "title": "x"}),
    lambda db: run(db, "alice", "update", {"title": "x"}),
    lambda db: run(db, "alice", "bogus", {}),
    lambda db: run(db, "alice", "list", {"limit": 0}),
    lambda db: run(db, "alice", "list", {"limit": 101}),
    lambda db: run(db, "alice", "list", {"limit": "10"}),
    lambda db: run(db, "alice", "list", {"offset": -1}),
    lambda db: run(db, "alice", "list", {"bogus": 1}),
    lambda db: run(db, "", "list", {}),
    lambda db: run(db, "   ", "list", {}),
    lambda db: run(db, None, "list", {}),
    lambda db: run(db, "alice", "list", None),
    lambda db: run(db, "alice", "list", []),
    lambda db: run("", "alice", "list", {}),
    lambda db: run(123, "alice", "list", {}),
])
def test_client_errors_are_value_error(db, call):
    with pytest.raises(ValueError):
        call(db)


def test_update_validation(db):
    item = create(db)["item"]
    with pytest.raises(ValueError):
        run(db, "a", "update", {"id": item["id"], "expected_version": 1})
    with pytest.raises(ValueError):
        run(db, "a", "update", {"id": item["id"], "expected_version": 0, "title": "x"})
    with pytest.raises(ValueError):
        run(db, "a", "update", {"id": item["id"], "expected_version": "1", "title": "x"})
    with pytest.raises(ValueError):
        run(db, "a", "update", {"id": item["id"], "expected_version": 1, "owner": ""})
    with pytest.raises(ValueError):
        run(db, "a", "update", {"id": item["id"], "expected_version": 1, "version2": 2})
    # Failed updates must not bump the version.
    assert run(db, "a", "get", {"id": item["id"]})["item"]["version"] == 1


def test_agent_contract(db):
    from work_items import for_agent
    def call(action, **kwargs):
        return for_agent(db, "one", action, kwargs)
    args = dict(kind="decision", title="Private", evidence_pointers=["ref"])
    with pytest.raises(ValueError):
        call("create", **args)
    item = call("create", **args, idempotency_key="first")
    assert "item" not in item and "evidence" not in item
    assert call("create", **args, idempotency_key="first") == item
    assert "evidence_pointers" not in call("list")["items"][0]
    with pytest.raises(ValueError):
        call("update", id=item["id"], status="done", idempotency_key="second")
    call("update", id=item["id"], expected_version=1, status="done", idempotency_key="second")
    assert len(call("history", id=item["id"])["history"]) == 2


def test_brief(db):
    from work_items import for_agent
    create(db, title="done", status="done")
    create(db, title="blocked", status="blocked", due_date=None)
    create(db, title="overdue", due_date="2000-01-01")
    result = for_agent(db, "bob", "brief", {"limit":1})
    assert result["unresolved"] == 2
    assert [i["title"] for i in result["items"]] == ["overdue"]
    assert "description" not in result["items"][0]
    assert not for_agent(db, "bob", "brief", {"owner":"unknown"})["items"]
