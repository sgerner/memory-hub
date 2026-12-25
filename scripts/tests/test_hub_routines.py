"""Offline replay with synthetic headers. No mail or connector credentials required."""

from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location("hub_routines", Path(__file__).parents[1] / "hub_routines.py")
hub = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hub)

NOW = datetime(2026, 5, 1, 12, tzinfo=timezone.utc)
KEY = b"synthetic test key"
BOXES = {"box-A": "a@example.test", "box-B": "b@example.test"}
SENDER = "billing@vendor.test"
DEST = "example-accounting@farin.app"
ROUTES = {("box-A", DEST): "company-A"}


def mail(i, days, account="box-A", **fields):
    when = NOW - timedelta(days=days)
    return dict(dict(
        id=i, account=account, folder="INBOX", sender=f"Company <{SENDER}>",
        receiver=BOXES[account], subject=f"Invoice number {i}", date=when.isoformat(),
        created_at=str(when.timestamp()), message_id=f"msg{i}@example.test",
    ), **fields)


def pair(i, days, account="box-A", dest=DEST, **fields):
    original = mail(i, days, account, **fields)
    forward = mail(i + 100, days - .01, account, folder="[Gmail]/Sent Mail",
                   sender=BOXES[account], receiver=f"Destination <{dest}>",
                   subject="Fwd:  " + original["subject"])
    return [original, forward]


def run(rows, **kwargs):
    options = dict(key=KEY, mailboxes=BOXES, routes=ROUTES, now=NOW)
    return hub.analyze(rows, **{**options, **kwargs})


def test_one_proposal_per_mailbox_and_destination_and_stable_private_ids():
    rows = [
        *pair(1, 15), *pair(2, 10), *pair(3, 8, sender="vendor@other.test"),
        *pair(4, 6, sender="vendor@other.test"), *pair(5, 4, "box-B"), *pair(6, 3, "box-B"),
        *pair(7, 2, sender="uncommon@other.test"),
    ]
    report = run(rows)
    assert run(reversed(rows)) == report
    a, b = report["proposals"]
    assert a["routine_id"] != b["routine_id"]
    assert a["destination_id"] == b["destination_id"] == hub.destination_id(KEY, DEST.upper())
    assert a["mailbox_id"] == hub.mailbox_id(KEY, "box-A") != b["mailbox_id"]
    assert a["template"] == b["template"] == "farin_accounting"
    assert a["days"] == a["originals"] == 4
    assert len(a["sender_ids"]) == 2
    assert (a["sample_source_id"], a["last_forward_source_id"]) == (4, 104)
    assert len(report["reviews"]) == 6
    assert {r["status"] for r in report["reviews"]} == {"observed"}
    assert {r["intake_status"] for r in report["reviews"]} == {"unknown"}
    for secret in (SENDER, DEST, *BOXES, *BOXES.values(), "Invoice", "company-A", "@", "synthetic"):
        assert secret not in json.dumps(report)
    assert run(rows, key=b"rotated")["proposals"][0]["routine_id"] != a["routine_id"]


@pytest.mark.parametrize("subject,template", [
    ("Invoice", "document_handoff"), ("Weekly summary", "mail_handoff"),
])
def test_generic_forward_cannot_trigger_lookup(subject, template):
    dest = "example-accounting@farin.app.example.test"
    report = run([*pair(1, 4, dest=dest, subject=subject + " one"),
                  *pair(2, 3, dest=dest, subject=subject + " two")],
                 routes={("box-A", dest): "company"}, lookup=lambda *_: pytest.fail("unexpected"))
    assert report["proposals"][0]["template"] == template


def test_sender_day_threshold_isolated_by_account_and_destination():
    rows = [
        *pair(1, 10), *pair(2, 10.1), *pair(3, 9, "box-B"),
        *pair(4, 8, sender="other@example.test"), *pair(5, 7, dest="other@example.test"),
    ]
    report = run(rows + rows)
    assert report["proposals"] == report["reviews"] == []
    assert report["coverage"]["matched"] == 5
    assert report["replay"]["2"]["predicted"] == 0


def test_replay_denominators_and_grace_use_all_originals_before_proposal_filter():
    rows = [*pair(1, 42), *pair(2, 16), *pair(3, 10), mail(4, 8),
            mail(5, 5, sender="other@example.test"), mail(6, .5), mail(7, 3)]
    rows.append(mail(8, 4, sender=BOXES["box-A"], folder="Sent", subject="Re: hello"))
    report = run(rows)
    one, two, three = report["replay"].values()
    assert one == dict(originals=6, forwarded=2, predicted=5, hits=2, misses=0,
                       unknowns=1, unconfirmed=1, grace=1)
    assert two == dict(one, predicted=4, hits=1, misses=1)
    assert three == dict(one, predicted=3, hits=0, misses=2)
    assert {r["source_id"]: r["status"] for r in report["reviews"]} == {
        2: "observed", 3: "observed", 4: "unforwarded", 6: "grace", 7: "unknown",
    }
    assert all(r["intake_status"] == "unknown" for r in report["reviews"])


def test_event_time_visibility_rolling_lookback_and_future_exclusion():
    rows = [
        *pair(1, 80), *pair(2, 40), *pair(3, 20), *pair(4, 10),
        *pair(5, -5), *pair(6, 91),
    ]
    # Old forward imported between events 3 and 4.
    rows[3]["created_at"] = (NOW - timedelta(days=15)).isoformat()
    rows.extend(pair(7, 4, created_at=(NOW + timedelta(hours=1)).isoformat()))
    report = run(rows)
    assert report["replay"]["1"]["originals"] == 2
    assert {r["source_id"]: r["prior_days"] for r in report["reviews"]} == {3: 1, 4: 2}
    assert report["replay"]["2"]["misses"] == 1
    assert report["replay"]["3"]["hits"] == 0


def test_late_original_and_late_duplicate_subject_cannot_change_earlier_predictions():
    rows = [*pair(1, 25), *pair(2, 15), *pair(3, 5)]
    extra = mail(9, 28, subject=rows[0]["subject"], created_at=NOW.isoformat())
    report = run([extra, *rows])
    assert report["replay"]["2"]["hits"] == 1
    assert report["coverage"]["matched"] == 3
    assert all(r["source_id"] != 9 for r in report["reviews"])


def test_ambiguous_and_multi_recipient_are_unknown_with_explicit_parent_precedence():
    rows = [*pair(1, 24), *pair(2, 19), *pair(3, 10, subject="Same"),
            *pair(4, 8, subject="Same"), *pair(5, 7)]
    rows[-1]["receiver"] = f"{DEST}, unrelated@example.test"
    report = run(rows)
    assert report["coverage"]["ambiguous"] == 2
    assert {r["status"] for r in report["reviews"] if r["source_id"] >= 4} == {"unknown"}
    rows[7]["references_ids"] = "<msg3@example.test> <msg4@example.test>"
    assert run(rows)["coverage"]["matched"] == 4
    rows[7]["in_reply_to"] = "nonexistent@example.test"
    assert run(rows)["coverage"]["matched"] == 3


def test_only_active_sent_from_self_with_forward_prefix_and_approved_accounts():
    rows = [*pair(1, 10), *pair(2, 9), *pair(3, 8), *pair(4, 7), *pair(5, 6, "box-B"),
            *pair(6, 5), *pair(7, 4)]
    rows[1]["sender"] = "impostor@example.test"
    rows[3]["subject"] = "Re: Invoice number 2"
    rows[5]["folder"] = "Drafts"
    rows[7]["lifecycle_status"] = "archived"
    rows[10]["folder"] = "Junk"
    assert run(rows, mailboxes={"box-A": BOXES["box-A"]})["coverage"]["matched"] == 1


@pytest.mark.parametrize("state", ["posted", "pending", "intake", "failed", "missing", "unknown", "invalid"])
def test_company_lookup_uses_only_mapped_sent_message_ids(state):
    calls = []

    def lookup(company, ids):
        calls.append((company, ids))
        return {ids[0]: state}

    report = run([*pair(1, 10), *pair(2, 8), *pair(3, 6, "box-B"), *pair(4, 4, "box-B")], lookup=lookup)
    assert calls == [("company-A", ["msg101@example.test", "msg102@example.test"])]
    first, *rest = report["reviews"]
    assert first["status"] == ("observed" if state in ("unknown", "invalid") else state)
    assert all(r["intake_status"] == "unknown" for r in rest)


def test_repeated_forwards_do_not_multiply_originals_or_invent_missing():
    rows = [*pair(1, 10), *pair(2, 8)]
    rows.append(dict(rows[1], id=300, message_id="again@example.test"))
    report = run(rows, lookup=lambda *_: {"msg101@example.test": "missing"})
    first = report["reviews"][0]
    assert first["forward_source_ids"] == [101, 300]
    assert len(first["forward_ids"]) == 2
    assert first["intake_status"] == "unknown"
    assert report["replay"]["1"]["forwarded"] == 2

    def unavailable(*_):
        raise TimeoutError("private connector details")

    assert run(rows, lookup=unavailable) == run(rows)


def test_bounded_query_and_partial_coverage(monkeypatch):
    rows = [*pair(1, 10), *pair(2, 8), mail(3, 6), mail(4, 4, sender=BOXES["box-A"], folder="Sent")]
    assert run(rows)["reviews"][-1]["status"] == "unforwarded"
    assert run([*rows, mail(5, 3, created_at=None)])["reviews"][-1]["status"] == "unknown"
    monkeypatch.setattr(hub, "ROW_LIMIT", 6)
    calls = []

    def sql(statement):
        calls.append(statement)
        return map(json.dumps, [*rows, mail(5, 3)])

    report = hub.discover(sql, key=KEY, mailboxes={**BOXES, "';\\!unsafe": "c@example.test"},
                          routes=ROUTES, now=NOW)
    assert report["reviews"][-1]["status"] == "unknown"
    assert report["coverage"]["truncated"] is True
    assert len(calls) == 1
    assert "FROM memory_emails" in calls[0] and "LIMIT 7" in calls[0]
    for forbidden in ("document", "body", "unsafe", "select *", "box-A"):
        assert forbidden not in calls[0].lower()
    hub.discover(sql, key=KEY, mailboxes={}, routes={})
    assert len(calls) == 1


def test_validation():
    with pytest.raises(ValueError):
        run([], key=b"")
    with pytest.raises(ValueError):
        run([], grace_hours=-1)


def test_gmail_all_mail_includes_inbound_and_self_outgoing_without_counting_copies():
    rows = [*pair(1, 15), *pair(2, 12), *pair(3, 9)]
    for row in rows:
        row["folder"] = "[Gmail]/All Mail"
    rows.extend([dict(rows[1], folder="[Gmail]/Sent Mail", id=900),
                 dict(rows[2], folder="INBOX", id=901)])
    report = run(rows)
    assert report["proposals"][0]["template"] == "farin_accounting"
    assert report["coverage"]["matched"] == report["coverage"]["originals"] == 3
    assert report["replay"]["2"]["hits"] == 1


def test_no_company_lookup_for_a_one_off_sender_sharing_recurring_destination():
    calls = []
    run([*pair(1, 15), *pair(2, 12), *pair(3, 9, sender="other@example.test")],
        lookup=lambda company, ids: calls.append(ids))
    assert calls == [["msg101@example.test", "msg102@example.test"]]


def test_hmac_memoization_and_lazy_original_tokens(monkeypatch):
    from collections import Counter

    counts = Counter()
    orig_token = hub._token

    def counted_token(key, *parts):
        counts[parts[0]] += 1
        return orig_token(key, *parts)

    monkeypatch.setattr(hub, "_token", counted_token)

    dest2 = "second-accounting@farin.app"
    dest3 = "third@partner.test"
    sender2 = "finance@vendor.test"
    rows = [
        # (box-A, SENDER) -> 3 recurring destinations
        *pair(1, 25, dest=DEST), *pair(2, 22, dest=DEST),
        *pair(3, 24, dest=dest2), *pair(4, 21, dest=dest2),
        *pair(5, 23, dest=dest3), *pair(6, 20, dest=dest3),
        # (box-A, sender2) -> 2 recurring destinations
        *pair(7, 25, sender=sender2, dest=DEST), *pair(8, 22, sender=sender2, dest=DEST),
        *pair(9, 24, sender=sender2, dest=dest2), *pair(10, 21, sender=sender2, dest=dest2),
        # (box-B, SENDER) -> 2 recurring destinations
        *pair(11, 25, account="box-B", dest=DEST), *pair(12, 22, account="box-B", dest=DEST),
        *pair(13, 24, account="box-B", dest=dest2), *pair(14, 21, account="box-B", dest=dest2),
        # Unforwarded replay originals predicted for multiple destinations each
        mail(15, 10),
        mail(16, 8),
        mail(17, 7, sender=sender2),
        mail(18, 6, account="box-B"),
        # Recent sent mails so replay originals are unforwarded rather than unknown
        mail(90, 1, account="box-A", folder="Sent", sender=BOXES["box-A"], subject="Re: ok"),
        mail(91, 1, account="box-B", folder="Sent", sender=BOXES["box-B"], subject="Re: ok"),
    ]
    routes = {("box-A", DEST): "company-A", ("box-A", dest2): "company-A"}
    report = run(rows, routes=routes, lookup=lambda company, ids: {mid: "posted" for mid in ids})

    # Exactly 3 unique (account, sender) pairs: (box-A, SENDER), (box-A, sender2), (box-B, SENDER)
    assert counts["sender"] == 3
    # Multiple reviews share the same original_id across destinations, but _token("original", ...)
    # must be called at most once per reviewed original message.
    unique_reviewed_originals = {r["original_id"] for r in report["reviews"]}
    assert len(report["reviews"]) > len(unique_reviewed_originals)
    assert counts["original"] == len(unique_reviewed_originals)
    # Output contract: proposal sender_ids remain sorted lists.
    assert all(isinstance(p["sender_ids"], list) and p["sender_ids"] == sorted(p["sender_ids"])
               for p in report["proposals"])
    # Cache is scoped per analyze() call so key rotation produces distinct tokens.
    rotated = run(rows, key=b"rotated-key", routes=routes)
    assert rotated["proposals"][0]["sender_ids"] != report["proposals"][0]["sender_ids"]


def test_truncation_short_circuit_preserves_replay_denominators(monkeypatch):
    dest2 = "second@partner.test"
    rows = [
        *pair(1, 25, dest=DEST), *pair(2, 22, dest=DEST),
        *pair(3, 24, dest=dest2), *pair(4, 21, dest=dest2),
        mail(5, 15),
        mail(6, 12),
        mail(7, 9),
        mail(8, 6),
        mail(9, 1, folder="Sent", sender=BOXES["box-A"], subject="Re: ok"),
    ]
    full = run(rows)
    assert len(full["reviews"]) > 4

    # Limit reviews to 4 (still enough to read all 13 input rows without input truncation
    # by testing ROW_LIMIT only at review time, or testing with enough rows).
    # Here we test exact boundary when review count hits ROW_LIMIT.
    monkeypatch.setattr(hub, "ROW_LIMIT", 13)
    # 13 rows -> not input-truncated, all 8 replay originals processed.
    exact = run(rows)
    assert exact["coverage"]["truncated"] is False
    assert exact["replay"]["2"]["originals"] == full["replay"]["2"]["originals"]

    # Now add enough destinations/originals so reviews exceed ROW_LIMIT while input rows <= ROW_LIMIT.
    dest3 = "third@partner.test"
    more_rows = [
        *pair(1, 25, dest=DEST), *pair(2, 22, dest=DEST),
        *pair(3, 24, dest=dest2), *pair(4, 21, dest=dest2),
        *pair(5, 23, dest=dest3), *pair(6, 20, dest=dest3),
        mail(7, 15), mail(8, 12), mail(9, 9), mail(10, 6), mail(11, 3),
        mail(12, 1, folder="Sent", sender=BOXES["box-A"], subject="Re: ok"),
    ]
    # 18 input rows; with ROW_LIMIT=18 input is not truncated, but reviews would be > 18.
    monkeypatch.setattr(hub, "ROW_LIMIT", 18)
    truncated = run(more_rows)
    assert truncated["coverage"]["rows"] == 18
    assert truncated["coverage"]["truncated"] is True
    assert len(truncated["reviews"]) == 18
    # All 11 replay originals (ids 1..11) must still be counted in replay denominators.
    assert truncated["replay"]["2"]["originals"] == 11

