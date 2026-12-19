"""Read-only checks for a proposed reply. Never return other mailbox contents."""
import email
from email import policy
from email.message import EmailMessage
import re
from urllib.parse import quote

import ingest_emails as worker

INDIRECT = ("Cc", "Bcc", "Auto-Submitted", "Precedence", "List-Id", "List-Unsubscribe",
            "List-Post", "X-Auto-Response-Suppress", "X-Autoreply", "X-Autorespond",
            "Resent-From", "Resent-To", "Mail-Followup-To", "Mail-Reply-To", "Feedback-ID")
HEADERS = ("Message-ID", "Subject", "From", "Date", "References", "In-Reply-To",
           "To", "Reply-To", "Sender", *INDIRECT)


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
        entries = provider._folder_entries(client)
        try:
            source = provider._resolve_folder(entries, normalized["folder"])
            if source["name"].lower() != "inbox" and not worker.is_all_mail_folder(
                    source["flags_raw"], source["name"]):
                return {"blocked": "not_inbox"}
            _, original_flags = provider._verify_message(client, normalized, source["name"], readonly=True)
        except (IdentityMismatchError, MessageNotFoundError, FolderNotFoundError):
            return {"blocked": "identity"}

        if original_flags is None:
            return {"blocked": "partial"}
        criteria = ["OR", "HEADER", "In-Reply-To", token, "HEADER", "References", token]
        all_mail = source["name"].lower() != "inbox"
        gmail_thread = None
        if all_mail and client.has_capability("X-GM-EXT-1"):
            # Gmail may group messages even when a sibling reply doesn't cite
            # this specific Message-ID. Compare UIDs only within All Mail.
            canonical_uid = normalized["uid"]
            info = client.fetch([canonical_uid], ["X-GM-THRID"])[canonical_uid]
            gmail_thread = ["X-GM-THRID", int(info[b"X-GM-THRID"])]
            related = client.search(gmail_thread)
            if canonical_uid not in related:
                return {"blocked": "partial"}
            if max(related) > canonical_uid:
                return {"blocked": "superseded"}
        elif all_mail and client.search(criteria):
            return {"blocked": "superseded"}
        # Canonical All Mail and INBOX have different UIDs. Verify both by RFC ID.
        provider._select(client, "INBOX", readonly=True)
        matches = client.search(["HEADER", "Message-ID", token])
        if len(matches) != 1:
            return {"blocked": "not_inbox"}
        uid = matches[0]
        if source["name"].lower() == "inbox" and uid != normalized["uid"]:
            return {"blocked": "identity"}
        data = client.fetch([uid], ["RFC822.HEADER", "FLAGS", "INTERNALDATE"])[uid]
        msg = email.message_from_bytes(data[b"RFC822.HEADER"], policy=policy.default)
        flags = [f.decode() if isinstance(f, bytes) else f for f in data[b"FLAGS"]]
        try:
            own = [provider._account["user"], *aliases]
            result = inspect_headers(msg, identity, own, sorted(set(flags + original_flags)),
                                     str(data[b"INTERNALDATE"]))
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
            folders = [e["name"] for e in entries if flag in e["flags_norm"] or
                       e["name"].rsplit(e["delimiter"] or "/", 1)[-1].lower() in names
                       or e["name"] == configured]
            if not folders or len(folders) > 4 or (configured and configured not in folders):
                return {"blocked": "partial"}
            for folder in folders:
                provider._select(client, folder, readonly=True)
                hits = client.search(gmail_thread or criteria)
                if not hits:
                    continue
                if gmail_thread and setting == "sent_folder":
                    # Older sent messages can be normal conversation history.
                    if len(hits) > 30:
                        return {"blocked": "partial"}
                    sent = client.fetch(hits, ["INTERNALDATE"])
                    if all(sent[u][b"INTERNALDATE"] < data[b"INTERNALDATE"] for u in hits):
                        continue
                return {"blocked": reason}
        return result
