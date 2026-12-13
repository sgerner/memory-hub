#!/usr/bin/env python3
"""Header-only backfill CLI for legacy email threading metadata.

Dry-run by default; pass --apply to write metadata-only updates to the
backend. Only IMAP headers are fetched (never bodies/attachments), and
every update is guarded by strict account/folder/UIDVALIDITY/UID/
Message-ID identity checks. See ingest_emails.backfill_thread_headers.
"""
import sys

from ingest_emails import run_backfill_cli

if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--backfill-thread-headers" not in argv and "--backfill" not in argv:
        argv = ["--backfill-thread-headers", *argv]
    raise SystemExit(run_backfill_cli(argv))
