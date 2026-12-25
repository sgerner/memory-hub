from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "agent-gateway")]

import hub_handoffs as h
import hub_farin as f
import outcomes

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
ACCOUNT = "box@example.test"
DEST = "shop-accounting@farin.app"


def row(mid, status="classified", company="store", dest=DEST):
    return dict(
        created_at=NOW.isoformat(),
        company_id=company,
        status=status,
        source_ref=dict(
            file="sensitive file",
            ingest=dict(
                to_address=dest,
                subject="private",
                external_event_id=f"<{mid}>",
                from_address=ACCOUNT,
            ),
        ),
    )


def headers():
    for i in range(1, 5):
        when = NOW - timedelta(days=12 - 2 * i)
        original = dict(
            id=i,
            folder="INBOX",
            account=ACCOUNT,
            sender="shop@example.test",
            receiver=ACCOUNT,
            subject=f"Invoice number {i}",
            message_id=f"orig{i}@example.test",
            date=when.isoformat(),
            created_at=str(when.timestamp()),
        )
        yield json.dumps(original)
        if i != 3:
            sent = when + timedelta(hours=1)
            yield json.dumps(
                dict(
                    original,
                    id=10 + i,
                    folder="[Gmail]/All Mail",
                    sender=ACCOUNT,
                    receiver=DEST,
                    subject=f"Fwd: Invoice number {i}",
                    message_id=f"sent{i}@example.test",
                    date=sent.isoformat(),
                    created_at=str(sent.timestamp()),
                )
            )


def test_project_omits_private_fields_and_excludes_ambiguous_destinations():
    rows = [
        row("sent1@example.test"),
        row("sent1@example.test", "posted"),
        row("sent2@example.test", dest="not@example.test"),
    ]
    data = f.project(rows, NOW)
    assert all(
        secret not in json.dumps(data)
        for secret in ("@", "sensitive", "private", "store", "sent1")
    )
    assert len(data["entries"]) == 1
    index = f.Intake(data, [ACCOUNT], NOW)
    match = index[ACCOUNT, DEST]
    assert index.lookup(match, ["sent1@example.test", "missing"]) == {
        "sent1@example.test": "posted",
        "missing": "unknown",
    }
    assert not index.get(("x", DEST))
    assert not index.get((ACCOUNT, "another-accounting@farin.app"))
    ambiguous = f.project(rows + [row("another", company="other")], NOW)
    assert ambiguous["ambiguous"] == 1 and not ambiguous["entries"]


def test_fetch_is_get_only_and_never_follows_redirect():
    calls = []

    class API:
        def __init__(self, host, timeout):
            assert host == "farin.app"

        def request(self, method, path, headers):
            calls.append((method, path))
            assert headers == {"Authorization": "Bearer token"}

        def getresponse(self):
            return self

        status = 302

        def read(self, size):
            return json.dumps([row("x")]).encode()

        def close(self):
            pass

    config = {"host": "https://farin.app", "apiKey": "token"}
    with pytest.raises(ValueError):
        f.fetch({"host": "https://somewhere.test", "apiKey": "token"}, NOW, API)
    with pytest.raises(ValueError):
        f.fetch(config, NOW, API)
    assert len(calls) == 1 and calls[0][0] == "GET"
    assert calls[0][1].startswith("/api/v1/accounting/expense-documents?")
    API.status = 200
    assert f.fetch(config, NOW, API) == [row("x")]


def test_receive_rejects_future_tampering_and_older_snapshots(tmp_path):
    data = f.project([row("x")], NOW)
    dest = tmp_path / "farin-intake.json"

    def install(**updates):
        return f.receive(
            tmp_path, BytesIO(json.dumps({**data, **updates}).encode()), NOW
        )

    assert install() == 1
    assert dest.stat().st_mode & 0o777 == 0o600
    saved = dest.read_bytes()
    for fields in (
        dict(extra=1),
        dict(entries=[[ACCOUNT, "x", "posted"]]),
        dict(as_of=data["as_of"] - 1),
        dict(as_of=data["as_of"] + 301),
        dict(entries=data["entries"] * 2),
    ):
        with pytest.raises(ValueError):
            install(**fields)
    assert dest.read_bytes() == saved and len(list(tmp_path.iterdir())) == 1


def test_owner_consent_and_intake_expiry(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "mail").mkdir()
    policy = dict(
        accounts={ACCOUNT: {}},
        agents={"hermes-replies": dict(accounts={ACCOUNT: ["list", "draft"]})},
    )
    (tmp_path / "mail/policy.json").write_text(json.dumps(policy))
    path = tmp_path / "state/outcomes.sqlite"
    data = f.project(
        [row("sent1@example.test"), row("sent4@example.test", "failed")], NOW
    )
    f.receive(tmp_path, BytesIO(json.dumps(data).encode()), NOW)

    def call(action, **args):
        return outcomes.run(path, "operator", action, args, now=NOW.timestamp())

    def collect(now=NOW):
        snapshots = h.collect(tmp_path, now=now, sql=lambda sql: list(headers()))
        for snap in snapshots:
            call("publish", **snap)
        return snapshots

    routine, intake = collect()
    assert routine["metrics"]["patterns"] == 1
    assert routine["metrics"]["days2_hits"] == 1
    assert intake["metrics"]["linked"] == 3
    assert intake["metrics"]["confirmed"] == 1
    assert intake["metrics"]["observed"] == 1
    assert not call("brief")["items"]
    (watch,) = call("watches")["items"]
    assert watch["state"] == "proposed" and "@" not in json.dumps(watch)
    call("decide", id=watch["id"], version=1, state="active")
    routines, intake = collect()
    assert routines["items"][0]["evidence"] == ["emails:3"]
    assert intake["items"][0]["evidence"] == ["emails:4", "emails:14"]
    assert len(call("brief")["items"]) == 2
    routines, intake = collect(NOW + timedelta(hours=37))
    assert intake["state"] == "offline" and intake["metrics"]["confirmed"] == 0
    assert call("brief")["total"] == 1
    call("decide", id=watch["id"], version=2, state="dismissed")
    collect()
    assert not call("watches")["items"]
    assert not call("brief")["items"]


def test_indexed_lookup_equivalence_and_same_day_tie_breaking(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    (tmp_path / "mail").mkdir()
    account2 = "box2@example.test"
    policy = dict(
        accounts={ACCOUNT: {}, account2: {}},
        agents={"hermes-replies": dict(accounts={ACCOUNT: ["list"], account2: ["list"]})},
    )
    (tmp_path / "mail/policy.json").write_text(json.dumps(policy))
    path = tmp_path / "state/outcomes.sqlite"
    data = f.project([row("sent1@example.test")], NOW)
    f.receive(tmp_path, BytesIO(json.dumps(data).encode()), NOW)

    dest_shared = "dest-shared-hash"
    dest_other = "dest-other-hash"
    proposals = [
        dict(
            routine_id="r-box1-shared",
            template="farin_accounting",
            mailbox_id="mb-1",
            destination_id=dest_shared,
            sender_ids=["s-1"],
            days=3,
            originals=3,
            last_seen="2026-11-20",
            sample_source_id=101,
            last_forward_source_id=201,
        ),
        dict(
            routine_id="r-box2-shared",
            template="farin_accounting",
            mailbox_id="mb-2",
            destination_id=dest_shared,
            sender_ids=["s-2"],
            days=2,
            originals=2,
            last_seen="2026-11-20",
            sample_source_id=102,
            last_forward_source_id=202,
        ),
        dict(
            routine_id="r-box1-other",
            template="mail_handoff",
            mailbox_id="mb-1",
            destination_id=dest_other,
            sender_ids=["s-1"],
            days=2,
            originals=2,
            last_seen="2026-11-20",
            sample_source_id=103,
            last_forward_source_id=203,
        ),
    ]
    # Interleaved multi-mailbox reviews sharing the exact same date to verify Timsort tie-breaking.
    reviews = [
        dict(
            routine_id="r-box2-shared", template="farin_accounting", original_id="o-1",
            sender_id="s-2", source_id=301, forward_source_ids=[], forward_ids=[],
            date="2026-11-20", status="unforwarded", observed_forward=False,
            intake_status="unknown", prior_days=2,
        ),
        dict(
            routine_id="r-box1-shared", template="farin_accounting", original_id="o-2",
            sender_id="s-1", source_id=302, forward_source_ids=[], forward_ids=[],
            date="2026-11-20", status="unforwarded", observed_forward=False,
            intake_status="unknown", prior_days=3,
        ),
        dict(
            routine_id="r-box2-shared", template="farin_accounting", original_id="o-3",
            sender_id="s-2", source_id=303, forward_source_ids=[403], forward_ids=["f-3"],
            date="2026-11-20", status="failed", observed_forward=True,
            intake_status="failed", prior_days=2,
        ),
        dict(
            routine_id="r-box1-shared", template="farin_accounting", original_id="o-4",
            sender_id="s-1", source_id=304, forward_source_ids=[404], forward_ids=["f-4"],
            date="2026-11-20", status="failed", observed_forward=True,
            intake_status="failed", prior_days=4,
        ),
        dict(
            routine_id="r-box1-shared", template="farin_accounting", original_id="o-5",
            sender_id="s-1", source_id=305, forward_source_ids=[], forward_ids=[],
            date="2026-11-19", status="unforwarded", observed_forward=False,
            intake_status="unknown", prior_days=2,
        ),
        dict(
            routine_id="r-box1-other", template="mail_handoff", original_id="o-6",
            sender_id="s-1", source_id=306, forward_source_ids=[], forward_ids=[],
            date="2026-11-20", status="unforwarded", observed_forward=False,
            intake_status="unknown", prior_days=2,
        ),
        dict(
            routine_id="r-unmatched", template="mail_handoff", original_id="o-7",
            sender_id="s-9", source_id=307, forward_source_ids=[], forward_ids=[],
            date="2026-11-20", status="unforwarded", observed_forward=False,
            intake_status="unknown", prior_days=2,
        ),
    ]
    report = dict(
        proposals=proposals,
        reviews=reviews,
        replay={"2": dict(originals=7, forwarded=2, predicted=7, hits=2, misses=0, unknowns=0, unconfirmed=5, grace=0)},
        coverage=dict(rows=10, mailboxes=2, forwards=2, matched=2, ambiguous=0, skipped=0, truncated=False),
    )
    monkeypatch.setattr(h.hub_routines, "discover", lambda *a, **kw: report)

    # First collect proposes watches; activate them all.
    h.collect(tmp_path, now=NOW, sql=lambda _: [])
    stamp = int(NOW.timestamp())
    watches = outcomes.run(path, "operator", "watches", {}, now=stamp)["items"]
    for w in watches:
        outcomes.run(path, "operator", "decide", dict(id=w["id"], version=1, state="active"), now=stamp)
    watches = outcomes.run(path, "operator", "watches", {}, now=stamp)["items"]

    # Reference linear-scan computation matching the original O(G*W + G*R) algorithm.
    expected_ready, expected_accounting = [], []
    groups = {}
    for p in report["proposals"]:
        groups.setdefault(p["destination_id"], []).append(p)
    for dest, group in groups.items():
        proposal = h._proposal(group)
        watch_id = outcomes.fingerprint(["operator", proposal["request_id"]])
        active = next((w for w in watches if w["id"] == watch_id and w["state"] == "active"), None)
        if not active:
            continue
        keys = {v["routine_id"] for v in group}
        rows = [r for r in report["reviews"] if r["routine_id"] in keys]
        for item in h._exceptions(active, rows):
            if item["key"].endswith("-unforwarded"):
                expected_ready.append(item)
            else:
                expected_accounting.append(item)

    routines_feed, accounting_feed = h.collect(tmp_path, now=NOW, sql=lambda _: [])
    assert routines_feed["items"] == expected_ready
    assert accounting_feed["items"] == expected_accounting
    # Verify exact same-day tie-breaking order was preserved (301 before 302, 303 before 304).
    assert routines_feed["items"][0]["evidence"] == ["emails:301", "emails:302", "emails:305"]
    assert accounting_feed["items"][0]["evidence"] == ["emails:303", "emails:403", "emails:304", "emails:404"]


def test_review_scan_scales_linearly_at_high_watch_counts(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    (tmp_path / "mail").mkdir()
    policy = dict(
        accounts={ACCOUNT: {}},
        agents={"hermes-replies": dict(accounts={ACCOUNT: ["list"]})},
    )
    (tmp_path / "mail/policy.json").write_text(json.dumps(policy))
    path = tmp_path / "state/outcomes.sqlite"

    class CountingReviews(list):
        def __init__(self, items):
            super().__init__(items)
            self.iter_calls = 0
            self.items_read = 0

        def __iter__(self):
            self.iter_calls += 1
            for item in super().__iter__():
                self.items_read += 1
                yield item

    num_watches = 100
    reviews_per_watch = 20
    proposals = [
        dict(
            routine_id=f"r-{i}",
            template="mail_handoff",
            mailbox_id="mb-1",
            destination_id=f"dest-{i}",
            sender_ids=["s-1"],
            days=2,
            originals=2,
            last_seen="2026-11-20",
            sample_source_id=i + 1,
            last_forward_source_id=1000 + i + 1,
        )
        for i in range(num_watches)
    ]
    raw_reviews = [
        dict(
            routine_id=f"r-{i}",
            template="mail_handoff",
            original_id=f"o-{i}-{j}",
            sender_id="s-1",
            source_id=i * 100 + j + 1,
            forward_source_ids=[],
            forward_ids=[],
            date="2026-11-20",
            status="unforwarded",
            observed_forward=False,
            intake_status="unknown",
            prior_days=2,
        )
        for i in range(num_watches)
        for j in range(reviews_per_watch)
    ]
    counted_reviews = CountingReviews(raw_reviews)
    report = dict(
        proposals=proposals,
        reviews=counted_reviews,
        replay={"2": dict(originals=len(raw_reviews), forwarded=0, predicted=len(raw_reviews),
                          hits=0, misses=0, unknowns=0, unconfirmed=len(raw_reviews), grace=0)},
        coverage=dict(rows=len(raw_reviews), mailboxes=1, forwards=0, matched=0,
                      ambiguous=0, skipped=0, truncated=False),
    )
    monkeypatch.setattr(h.hub_routines, "discover", lambda *a, **kw: report)

    # Propose and activate all 100 watches.
    h.collect(tmp_path, now=NOW, sql=lambda _: [])
    stamp = int(NOW.timestamp())
    watches = outcomes.run(path, "operator", "watches", {}, now=stamp)["items"]
    assert len(watches) == num_watches
    for w in watches:
        outcomes.run(path, "operator", "decide", dict(id=w["id"], version=1, state="active"), now=stamp)

    # Reset counters and measure a single collect() pass with 100 active watches.
    counted_reviews.iter_calls = 0
    counted_reviews.items_read = 0
    routines_feed, _ = h.collect(tmp_path, now=NOW, sql=lambda _: [])
    assert len(routines_feed["items"]) == num_watches
    # 1 pass for pre-grouping + 1 pass for accounting metrics = 2*R reads (not (G+1)*R = 101*R).
    assert counted_reviews.iter_calls == 2
    assert counted_reviews.items_read == 2 * len(raw_reviews)

