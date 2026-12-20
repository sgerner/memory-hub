"""Private, content-free usage summaries for the shared pilot."""

import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

WINDOW_SECONDS = 30 * 24 * 60 * 60
RATINGS = ("helpful", "missed", "irrelevant", "stale")


def _connect_readonly(path):
    uri = "file:" + quote(str(path.resolve()), safe="/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=5)


def _has_table(db, name):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _empty(name):
    return {
        "name": name,
        "calls": 0,
        "p95_ms": None,
        "bytes": 0,
        "errors": 0,
        "ratings": {rating: 0 for rating in RATINGS},
        "helpful": 0,
        "abstained": 0,
        "context_calls": 0,
        "context_results": 0,
        "context_bytes": 0,
        "actions": [],
    }


def summary(state: Path):
    """Aggregate the last 30 days of activity and focus outcomes by actor.

    Only actor labels, tool/action names, counters, feedback categories and
    latency summaries are returned. Query hashes and content are never read
    into the response.
    """
    state = Path(state)
    cutoff = int(time.time()) - WINDOW_SECONDS
    outcomes = {}
    actors = {}

    activity_path = state / "activity.sqlite"
    if activity_path.is_file():
        with closing(_connect_readonly(activity_path)) as db:
            if _has_table(db, "activity"):
                rows = db.execute(
                    """WITH recent AS MATERIALIZED (
                           SELECT actor,
                                  CASE WHEN typeof(tool) = 'text' AND typeof(action) = 'text' THEN tool ELSE NULL END AS tool,
                                  CASE WHEN typeof(tool) = 'text' AND typeof(action) = 'text' THEN action ELSE NULL END AS action,
                                  CASE WHEN status IS NULL OR CAST(status AS INTEGER) >= 400 THEN 1 ELSE 0 END AS is_err,
                                  CASE WHEN ms IS NULL THEN NULL WHEN CAST(ms AS INTEGER) > 0 THEN CAST(ms AS INTEGER) ELSE 0 END AS ms_clamped,
                                  CASE WHEN CAST(bytes AS INTEGER) > 0 THEN CAST(bytes AS INTEGER) ELSE 0 END AS bytes_clamped,
                                  feedback
                           FROM activity
                           WHERE ts >= ? AND typeof(actor) = 'text' AND actor != ''
                       ),
                       by_action AS MATERIALIZED (
                           SELECT actor,
                                  tool,
                                  action,
                                  COUNT(*) AS calls,
                                  SUM(bytes_clamped) AS bytes,
                                  SUM(is_err) AS errors,
                                  SUM(CASE WHEN ms_clamped IS NOT NULL THEN 1 ELSE 0 END) AS ms_cnt,
                                  SUM(CASE WHEN typeof(feedback) = 'text' AND feedback = 'helpful' THEN 1 ELSE 0 END) AS helpful,
                                  SUM(CASE WHEN typeof(feedback) = 'text' AND feedback = 'missed' THEN 1 ELSE 0 END) AS missed,
                                  SUM(CASE WHEN typeof(feedback) = 'text' AND feedback = 'irrelevant' THEN 1 ELSE 0 END) AS irrelevant,
                                  SUM(CASE WHEN typeof(feedback) = 'text' AND feedback = 'stale' THEN 1 ELSE 0 END) AS stale
                           FROM recent
                           GROUP BY actor, tool, action
                       ),
                       actor_totals AS (
                           SELECT actor,
                                  SUM(calls) AS calls,
                                  SUM(bytes) AS bytes,
                                  SUM(errors) AS errors,
                                  SUM(ms_cnt) AS ms_cnt,
                                  SUM(helpful) AS helpful,
                                  SUM(missed) AS missed,
                                  SUM(irrelevant) AS irrelevant,
                                  SUM(stale) AS stale
                           FROM by_action
                           GROUP BY actor
                       ),
                       ms_hist AS (
                           SELECT actor, ms_clamped, COUNT(*) AS freq
                           FROM recent
                           WHERE ms_clamped IS NOT NULL
                           GROUP BY actor, ms_clamped
                       ),
                       actor_p95 AS (
                           SELECT actor, MIN(ms_clamped) AS p95_ms
                           FROM (
                               SELECT h.actor,
                                      h.ms_clamped,
                                      SUM(h.freq) OVER (PARTITION BY h.actor ORDER BY h.ms_clamped) AS cum,
                                      t.ms_cnt
                               FROM ms_hist h
                               JOIN actor_totals t ON t.actor = h.actor
                           )
                           WHERE cum >= (95 * ms_cnt + 99) / 100
                           GROUP BY actor
                       )
                       SELECT 'actor' AS kind,
                              t.actor,
                              NULL AS tool,
                              NULL AS action,
                              t.calls,
                              t.bytes,
                              t.errors,
                              p.p95_ms,
                              t.helpful,
                              t.missed,
                              t.irrelevant,
                              t.stale
                       FROM actor_totals t
                       LEFT JOIN actor_p95 p ON p.actor = t.actor
                       UNION ALL
                       SELECT 'action' AS kind,
                              actor,
                              tool,
                              action,
                              calls,
                              NULL AS bytes,
                              errors,
                              NULL AS p95_ms,
                              NULL AS helpful,
                              NULL AS missed,
                              NULL AS irrelevant,
                              NULL AS stale
                       FROM by_action
                       WHERE tool IS NOT NULL AND action IS NOT NULL""",
                    (cutoff,),
                )
                for (
                    kind,
                    actor,
                    tool,
                    action,
                    calls,
                    byte_count,
                    errors,
                    p95_ms,
                    helpful,
                    missed,
                    irrelevant,
                    stale,
                ) in rows:
                    item = actors.setdefault(actor, _empty(actor))
                    if kind == "actor":
                        item["calls"] += int(calls)
                        item["bytes"] += int(byte_count)
                        item["errors"] += int(errors)
                        item["p95_ms"] = None if p95_ms is None else int(p95_ms)
                        item["ratings"]["helpful"] += int(helpful)
                        item["ratings"]["missed"] += int(missed)
                        item["ratings"]["irrelevant"] += int(irrelevant)
                        item["ratings"]["stale"] += int(stale)
                    else:
                        item["actions"].append(
                            {
                                "tool": tool,
                                "action": action,
                                "calls": int(calls),
                                "errors": int(errors),
                            }
                        )

    focus_path = state / "focus.sqlite"
    if focus_path.is_file():
        with closing(_connect_readonly(focus_path)) as db:
            if _has_table(db, "impressions"):
                outcomes["saved_repeat"] = db.execute(
                    "SELECT count(*) FROM impressions WHERE ts>=? AND rating='saved_repeat'", (cutoff,)
                ).fetchone()[0]
                rows = db.execute(
                    """SELECT actor,
                              COUNT(*),
                              COALESCE(SUM(CASE WHEN CAST(count AS INTEGER) > 0 THEN CAST(count AS INTEGER) ELSE 0 END), 0),
                              COALESCE(SUM(CASE WHEN CAST(bytes AS INTEGER) > 0 THEN CAST(bytes AS INTEGER) ELSE 0 END), 0),
                              COALESCE(SUM(CASE WHEN count = 0 THEN 1 ELSE 0 END), 0),
                              COALESCE(SUM(CASE WHEN rating IN ('helpful','saved_repeat') THEN 1 ELSE 0 END), 0),
                              COALESCE(SUM(CASE WHEN rating = 'missed' THEN 1 ELSE 0 END), 0),
                              COALESCE(SUM(CASE WHEN rating = 'irrelevant' THEN 1 ELSE 0 END), 0),
                              COALESCE(SUM(CASE WHEN rating = 'stale' THEN 1 ELSE 0 END), 0)
                       FROM impressions
                       WHERE ts >= ? AND typeof(actor) = 'text' AND actor != ''
                       GROUP BY actor""",
                    (cutoff,),
                )
                for (
                    actor,
                    context_calls,
                    context_results,
                    context_bytes,
                    abstained,
                    helpful,
                    missed,
                    irrelevant,
                    stale,
                ) in rows:
                    item = actors.setdefault(actor, _empty(actor))
                    item["context_calls"] += int(context_calls)
                    item["context_results"] += int(context_results)
                    item["context_bytes"] += int(context_bytes)
                    item["abstained"] += int(abstained)
                    item["ratings"]["helpful"] += int(helpful)
                    item["ratings"]["missed"] += int(missed)
                    item["ratings"]["irrelevant"] += int(irrelevant)
                    item["ratings"]["stale"] += int(stale)

    items = []
    for actor in sorted(actors):
        item = actors[actor]
        item["helpful"] = item["ratings"]["helpful"]
        item["actions"].sort(
            key=lambda row: (-row["calls"], row["tool"], row["action"])
        )
        items.append(item)
    radar = state / "radar.sqlite"
    if radar.is_file():
        with closing(_connect_readonly(radar)) as db:
            if _has_table(db, "radar_items"):
                outcomes["accepted"] = 0
                outcomes["dismissed"] = 0
                for decision, count in db.execute(
                    """SELECT status, COUNT(*)
                       FROM radar_items
                       WHERE status IN ('accepted', 'dismissed') AND reviewed_at >= ?
                       GROUP BY status""",
                    (cutoff,),
                ):
                    outcomes[decision] = int(count)
    work = state / "work.sqlite"
    if work.is_file():
        with closing(_connect_readonly(work)) as db:
            if _has_table(db, "work_item_history"):
                cutoff_lower = datetime.fromtimestamp(
                    cutoff - 86400, timezone.utc
                ).strftime("%Y-%m-%d %H:%M:%S")
                # Count distinct obligations crossing into completion, excluding
                # later edits to an already completed record. Materialize the
                # time-bounded candidate set first so SQLite uses the created_at
                # range index rather than scanning the primary key for DISTINCT.
                outcomes["completed"] = db.execute("""
                    WITH recent AS MATERIALIZED (
                        SELECT item_id, version
                        FROM work_item_history
                        WHERE created_at >= ?
                          AND unixepoch(created_at) >= ?
                          AND json_extract(snapshot_json,'$.status') IN ('done','completed','complete','closed')
                    )
                    SELECT count(DISTINCT h.item_id)
                    FROM recent h LEFT JOIN work_item_history prev
                      ON prev.item_id=h.item_id AND prev.version=h.version-1
                    WHERE coalesce(json_extract(prev.snapshot_json,'$.status'),'')
                          NOT IN ('done','completed','complete','closed')
                """, (cutoff_lower, cutoff)).fetchone()[0]
    return {"items": items, **({"outcomes": outcomes} if outcomes else {})}
