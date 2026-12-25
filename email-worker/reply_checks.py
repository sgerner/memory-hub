"""Read-only checks for a proposed reply. Never return other mailbox contents."""
from datetime import date, datetime, timedelta, timezone
import email
from email import policy
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
import re
from urllib.parse import quote

import ingest_emails as worker

INDIRECT = ("Cc", "Bcc", "Auto-Submitted", "Precedence", "List-Id", "List-Unsubscribe",
            "List-Post", "X-Auto-Response-Suppress", "X-Autoreply", "X-Autorespond",
            "Resent-From", "Resent-To", "Mail-Followup-To", "Mail-Reply-To", "Feedback-ID")
HEADERS = ("Message-ID", "Subject", "From", "Date", "References", "In-Reply-To",
           "To", "Reply-To", "Sender", *INDIRECT)
_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _fetch_field(data, key):
    bkey = key.encode("ascii")
    if bkey in data:
        return data[bkey]
    return data.get(key)


def _since_date(internaldate):
    """Return RFC 3501 DD-Mon-YYYY string for one day before internaldate, or None."""
    if internaldate is None:
        return None
    parsed_date = None
    if isinstance(internaldate, datetime):
        dt = internaldate.astimezone(timezone.utc) if internaldate.tzinfo else internaldate
        parsed_date = dt.date()
    elif isinstance(internaldate, date):
        parsed_date = internaldate
    elif isinstance(internaldate, (str, bytes)):
        text = internaldate.decode("utf-8", "ignore") if isinstance(internaldate, bytes) else internaldate
        text = text.strip()
        if text:
            try:
                dt = datetime.fromisoformat(text)
            except ValueError:
                try:
                    dt = parsedate_to_datetime(text)
                except (TypeError, ValueError):
                    dt = None
            if dt is not None:
                dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt
                parsed_date = dt.date()
    if parsed_date is None:
        return None
    target = parsed_date - timedelta(days=1)
    return f"{target.day:02d}-{_IMAP_MONTHS[target.month - 1]}-{target.year}"


def _matching_folders(entries, flag, names, configured):
    return [
        e["name"] for e in entries
        if flag in e["flags_norm"]
        or e["name"].rsplit(e["delimiter"] or "/", 1)[-1].lower() in names
        or e["name"] == configured
    ]


def mailbox(msg, field):
    headers = msg.get_all(field, [])
    if len(headers) != 1 or headers[0].defects or len(headers[0].addresses) != 1:
        return None
    address = headers[0].addresses[0].addr_spec.lower()
    if re.fullmatch(r"[a-z0-9._%+'-]+@[a-z0-9.-]+\.[a-z]{2,}", address):
        return address


def inspect_headers(msg, identity, aliases, flags, received):
    if any(field in msg for field in INDIRECT):
        return {"blocked": "indirect"}
    if msg.defects or any(len(msg.get_all(field, [])) != 1 or msg[field].defects
                          for field in ("Subject", "Date", "Message-ID")):
        return {"blocked": "headers"}
    sender = mailbox(msg, "From")
    recipient = mailbox(msg, "To")
    reply = mailbox(msg, "Reply-To") if "Reply-To" in msg else sender
    own = {a.lower() for a in aliases}
    if (not sender or sender in own or reply != sender or recipient not in own or
            ("Sender" in msg and mailbox(msg, "Sender") != sender)):
        return {"blocked": "recipient"}
    if str(msg["Message-ID"]).strip() != "<" + identity["message_id"] + ">":
        return {"blocked": "identity"}
    return dict(sender=sender, to=recipient, reply_to=reply, flags=flags,
                subject=str(msg["Subject"]), date=str(msg["Date"]), received=received,
                message_id=identity["message_id"], account=identity["account"])


def gmail_reply(provider, identity, aliases):
    from gmail_actions import GmailNotFoundError, GmailConflictError, GmailIdentityMismatchError
    try:
        located = provider._locate(provider._validate_identity(identity), reply_headers=HEADERS)
    except (GmailNotFoundError, GmailConflictError, GmailIdentityMismatchError):
        return {"blocked": "identity"}
    labels = set(located["label_ids"])
    if "INBOX" not in labels or labels & {"DRAFT", "SENT", "SPAM", "TRASH"}:
        return {"blocked": "not_inbox"}
    if labels & {"CATEGORY_PROMOTIONS", "CATEGORY_FORUMS", "CATEGORY_SOCIAL"}:
        return {"blocked": "indirect"}
    source = located["resource"]
    msg = EmailMessage(policy=policy.default)
    try:
        for header in source["payload"]["headers"]:
            msg[header["name"]] = header["value"]
        result = inspect_headers(msg, identity, [provider.user, *aliases],
                                 [] if "UNREAD" in labels else [r"\Seen"],
                                 provider._internal_date(source))
    except (ValueError, IndexError):
        return {"blocked": "headers"}
    thread_id = located["thread_id"]
    if "blocked" in result or not thread_id:
        return result if "blocked" in result else {"blocked": "partial"}
    thread = provider._api_request("GET", "/users/me/threads/" + quote(thread_id, safe=""),
                                   params={"format": "metadata", "metadataHeaders": ["Message-ID"]})
    rows = thread["messages"]
    if not any(m["id"] == located["gmail_id"] for m in rows):
        return {"blocked": "partial"}
    for row in rows:
        labels = set(row["labelIds"])
        if row["id"] == located["gmail_id"] and "INBOX" not in labels:
            return {"blocked": "not_inbox"}
        if "DRAFT" in labels:
            return {"blocked": "existing_draft"}
        if row["id"] != located["gmail_id"] and int(row["internalDate"]) >= int(source["internalDate"]):
            return {"blocked": "answered" if "SENT" in labels else "superseded"}
    return result


def imap_reply(provider, identity, aliases):
    from imap_actions import IdentityMismatchError, MessageNotFoundError, FolderNotFoundError
    normalized = provider._normalize_identity(identity)
    token = normalized["message_id"]
    with provider._connect() as client:
        client.normalise_times = False  # Retain the UTC offset on INTERNALDATE.
        entries, entries_from_cache = provider._folder_entries_with_source(client)
        try:
            try:
                source = provider._resolve_folder(entries, normalized["folder"])
            except FolderNotFoundError:
                if not entries_from_cache:
                    raise
                entries = provider._folder_entries(client, force_refresh=True)
                entries_from_cache = False
                source = provider._resolve_folder(entries, normalized["folder"])
            all_mail = source["name"].lower() != "inbox"
            if all_mail and not worker.is_all_mail_folder(
                    source["flags_raw"], source["name"]):
                return {"blocked": "not_inbox"}
            want_gmail_thrid = all_mail and client.has_capability("X-GM-EXT-1")
            extra_items = ["X-GM-THRID"] if want_gmail_thrid else None
            _, original_flags, source_data = provider._verify_message(
                client, normalized, source["name"], readonly=True,
                extra_items=extra_items, include_raw=True,
            )
        except (IdentityMismatchError, MessageNotFoundError, FolderNotFoundError):
            return {"blocked": "identity"}

        if original_flags is None:
            return {"blocked": "partial"}
        since = _since_date(_fetch_field(source_data, "INTERNALDATE"))
        criteria = ["OR", "HEADER", "In-Reply-To", token, "HEADER", "References", token]
        if since:
            criteria = ["SINCE", since, *criteria]
        gmail_thread = None
        if want_gmail_thrid:
            # Gmail may group messages even when a sibling reply doesn't cite
            # this specific Message-ID. Compare UIDs only within All Mail.
            canonical_uid = normalized["uid"]
            thrid_value = _fetch_field(source_data, "X-GM-THRID")
            if thrid_value is None:
                return {"blocked": "partial"}
            gmail_thread = ["X-GM-THRID", int(thrid_value)]
            related = client.search(gmail_thread)
            if canonical_uid not in related:
                return {"blocked": "partial"}
            if max(related) > canonical_uid:
                return {"blocked": "superseded"}
        elif all_mail and client.search(criteria):
            return {"blocked": "superseded"}

        if all_mail:
            # Canonical All Mail and INBOX have different UIDs. Verify both by RFC ID.
            provider._select(client, "INBOX", readonly=True)
            id_criteria = ["HEADER", "Message-ID", token]
            if since:
                id_criteria = ["SINCE", since, *id_criteria]
            matches = client.search(id_criteria)
            if len(matches) != 1:
                return {"blocked": "not_inbox"}
            uid = matches[0]
            data = client.fetch([uid], ["RFC822.HEADER", "FLAGS", "INTERNALDATE"])[uid]
        else:
            data = source_data

        raw_header = _fetch_field(data, "RFC822.HEADER")
        raw_flags = _fetch_field(data, "FLAGS")
        internaldate = _fetch_field(data, "INTERNALDATE")
        if raw_header is None or raw_flags is None or internaldate is None:
            return {"blocked": "partial"}
        msg = email.message_from_bytes(raw_header, policy=policy.default)
        flags = [f.decode() if isinstance(f, bytes) else f for f in raw_flags]
        try:
            own = [provider._account["user"], *aliases]
            result = inspect_headers(msg, identity, own, sorted(set(flags + original_flags)),
                                     str(internaldate))
        except (ValueError, IndexError):
            return {"blocked": "headers"}
        if "blocked" in result:
            return result

        if not gmail_thread and client.search(criteria):
            return {"blocked": "superseded"}
        for flag, names, setting, reason in (
            (r"\sent", {"sent", "sent mail", "sent items"}, "sent_folder", "answered"),
            (r"\drafts", {"draft", "drafts"}, "drafts_folder", "existing_draft"),
        ):
            configured = provider._account.get(setting)
            if setting == "drafts_folder" and not configured:
                configured = provider._account.get("draft_folder")
            folders = _matching_folders(entries, flag, names, configured)
            if (not folders or (configured and configured not in folders)) and entries_from_cache:
                entries = provider._folder_entries(client, force_refresh=True)
                entries_from_cache = False
                folders = _matching_folders(entries, flag, names, configured)
            if not folders or len(folders) > 4 or (configured and configured not in folders):
                return {"blocked": "partial"}
            for folder in folders:
                _validity, _uidnext, exists = provider._select_metadata(client, folder, readonly=True)
                if exists == 0:
                    continue
                hits = client.search(gmail_thread or criteria)
                if not hits:
                    continue
                if gmail_thread and setting == "sent_folder":
                    # Older sent messages can be normal conversation history.
                    if len(hits) > 30:
                        return {"blocked": "partial"}
                    sent = client.fetch(hits, ["INTERNALDATE"])
                    if all(_fetch_field(sent[u], "INTERNALDATE") < internaldate for u in hits):
                        continue
                return {"blocked": reason}
        return result
