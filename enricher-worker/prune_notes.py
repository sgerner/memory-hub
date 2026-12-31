"""Archive old automatic notes that only report what was done.

Agent hooks used to save almost every turn. Notes such as "merged the PR and
cleaned up the branch" crowd out useful ones. The reflection worker archives
the notes matched here once a day. It never deletes them, and notes that an agent
or person stored on purpose are left alone.
"""
import re

HOOK_SOURCES = ("codex-hook", "claude-hook", "antigravity-hook")
MIN_AGE_SECONDS = 7 * 86400
# Bump when changing LESSON, STATUS, or pruning eligibility rules to trigger a one-time full rescan.
RULE_VERSION = "1"

# Any of these words means the note may hold more than a status report.
LESSON = re.compile(
    r"\b(?:because|due to|root causes?|caus(?:e|es|ed|ing)|reason|problem|turns? out|which is why|otherwise|"
    r"must|never|always|requires?|cannot|can't|avoid|polic(?:y|ies)|convention|decided|decision|agreed|"
    r"recommend(?:s|ed|ation)?|workaround|gotcha|pitfall|limits?|limitation|mismatch|silently|"
    r"credentials?|environment variables?|cron|systemd|ssh|hosted|runs on|configured|stored|production|deployed|"
    r"found|audit(?:ed)?|findings?|evidence|historical|since|so that|instead of|rather than|prevents?|only|"
    r"unresolved|open|remaining|follow-?ups?|failed|blocked)\b",
    re.I,
)
STATUS = re.compile(
    r"\b(?:merged|squash-merged|committed|pushed|commit [0-9a-f`]{7,}|clean(?:ed)?[ -]?up|pruned|"
    r"deleted (?:local|remote|the)|working tree|worktrees?|branch(?:es)?|checks? passed|passing|all tests)\b",
    re.I,
)


def is_status_report_candidate(memory, now):
    meta = memory.get("metadata") or {}
    if meta.get("source") not in HOOK_SOURCES or (meta.get("lifecycle_status") or "active") != "active":
        return False
    if meta.get("retention") == "durable" or meta.get("memory_kind") in {"preference", "synthesis"}:
        return False
    # Someone brought this note back, so it stays.
    if meta.get("restored_at") or meta.get("restore_reason"):
        return False
    try:
        if float(meta["created_at"]) > now - MIN_AGE_SECONDS:
            return False
    except (KeyError, TypeError, ValueError):
        return False
    metadata_text = " ".join((str(meta.get("enrichment_title") or ""), str(meta.get("enrichment_summary") or "")))
    if LESSON.search(metadata_text):
        return False
    return True


def is_status_report(memory, now):
    if not is_status_report_candidate(memory, now):
        return False
    meta = memory.get("metadata") or {}
    # Hooks add the same closing line to every note.
    document = re.sub(r"Future agent value:.*", "", memory.get("document") or "", flags=re.S)
    text = " ".join((document, str(meta.get("enrichment_title") or ""), str(meta.get("enrichment_summary") or "")))
    return bool(STATUS.search(text)) and not LESSON.search(text)
