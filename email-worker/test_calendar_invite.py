from email.message import EmailMessage
import json
from unittest.mock import Mock

import pytest

import ingest_emails as worker


def parse(fields, method="REQUEST", subtype="calendar"):
    msg = EmailMessage()
    msg["From"] = "organizer@example.org"
    msg["To"] = "recipient@example.org"
    msg["Subject"] = "Invitation"
    msg.set_content("Please review the invitation.")
    msg.add_alternative(f"""BEGIN:VCALENDAR
VERSION:2.0
METHOD:{method}
BEGIN:VEVENT
UID:private-key@example.org
DESCRIPTION:private notes
ATTENDEE:mailto:private@example.org
LOCATION:private address
{fields}
END:VEVENT
END:VCALENDAR""", subtype=subtype)
    return worker._parse_rfc822_email({b"RFC822": msg.as_bytes(), b"INTERNALDATE": "2026-11-01"}, 100)


def test_calendar_metadata_is_minimal_and_indexed(monkeypatch):
    data = parse("""DTSTART;TZID=America/New_York:20261102T120000
DTEND;TZID=America/New_York:20261102T130000
SUMMARY:Check
 in
SEQUENCE:2""")
    encoded = data["calendar_invite"]
    info = json.loads(encoded)
    assert "private" not in encoded and "@" not in encoded and len(info.pop("uid")) == 64
    assert info == dict(dtstart="20261102T120000", dtend="20261102T130000",
                        summary="Checkin", tzid="America/New_York", sequence="2")
    post = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(worker.session, "post", post)
    worker.push_to_memory(dict(data, uid=1, uidvalidity=2, account_name="personal"))
    assert post.call_args.kwargs["json"]["metadata"]["calendar_invite"] == encoded
    cancelled = json.loads(parse("SEQUENCE:3", "CANCEL")["calendar_invite"])
    assert cancelled["status"] == "CANCELLED" and cancelled["uid"] == json.loads(encoded)["uid"]


@pytest.mark.parametrize("fields,method,subtype", [
    ("DTSTART:20261102T120000Z", "REPLY", "calendar"),
    ("DTSTART:20261102T120000Z", "REQUEST", "plain"),
    ("DTSTART:20261102T120000Z\nDTSTART:20261102T130000Z", "REQUEST", "calendar"),
    ("DTSTART:yesterday", "REQUEST", "calendar"),
    ("DTSTART:20261102T120000Z\nEXDATE:20261103T120000Z", "REQUEST", "calendar"),
    ("DTSTART:20261102T120000Z\nDESCRIPTION:" + "x" * 66000, "REQUEST", "calendar"),
])
def test_skip_unstructured_or_unsupported_mail(fields, method, subtype):
    data = parse(fields, method, subtype)
    assert "calendar_invite" not in data
    assert "Please review" in data["body"]


def test_automated_reply_preflight_excludes_calendar(monkeypatch):
    import mail_actions
    meta = dict(account="one", folder="INBOX", uid=1, uidvalidity=2, message_id="msg@example.org",
                body_truncated="False", calendar_invite="{}")
    monkeypatch.setattr(worker, "fetch_backend_memory", lambda mid: dict(id=mid, metadata=meta))
    assert mail_actions.identity("one", "42")["account"] == "one"
    with pytest.raises(mail_actions.Error) as error:
        mail_actions.identity("one", "42", complete=True)
    assert error.value.status == 409
