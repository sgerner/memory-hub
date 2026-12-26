"""Bounded context selection. Persist only hashes, counts and explicit ratings."""
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

_SCHEMA_SQL = """
  CREATE TABLE IF NOT EXISTS impressions(
    id TEXT PRIMARY KEY, actor TEXT, ts INTEGER, count INTEGER, bytes INTEGER,
    ms INTEGER, rating TEXT, query_hash TEXT);
  CREATE TABLE IF NOT EXISTS seen(
    actor TEXT, session TEXT, item TEXT, ts INTEGER, PRIMARY KEY(actor,session,item));
  CREATE TABLE IF NOT EXISTS limits(actor TEXT PRIMARY KEY, depth INTEGER, budget INTEGER);
  CREATE INDEX IF NOT EXISTS idx_seen_ts ON seen(ts);
  CREATE INDEX IF NOT EXISTS idx_impressions_ts
    ON impressions(ts, actor, count, bytes, rating);
  CREATE INDEX IF NOT EXISTS idx_impressions_actor_ts
    ON impressions(actor, ts, ms, count, bytes, rating);
  DROP INDEX IF EXISTS idx_impressions_actor_ms;
  CREATE INDEX IF NOT EXISTS idx_impressions_actor_query_rated
    ON impressions(actor, query_hash) WHERE rating IS NOT NULL;
"""

_INIT_LOCK = threading.Lock()
_INITIALIZED = set()
_PRUNE_LOCK = threading.Lock()
_PRUNE_STATE = {}
_PRUNE_EVERY_WRITES = 200
_PRUNE_EVERY_SECONDS = 300.0


_METRICS_DAYS = 90
_METRICS_WINDOW_SECONDS = _METRICS_DAYS * 86400
_RATINGS = ("helpful", "saved_repeat", "missed", "irrelevant", "stale")
_METRICS_SQL = """
    WITH totals AS MATERIALIZED (
        SELECT COUNT(*) AS calls,
               COUNT(*) FILTER (WHERE count = 0) AS abstained,
               COALESCE(SUM(bytes), 0) AS bytes,
               COUNT(*) FILTER (WHERE rating = 'helpful') AS helpful,
               COUNT(*) FILTER (WHERE rating = 'saved_repeat') AS saved_repeat,
               COUNT(*) FILTER (WHERE rating = 'missed') AS missed,
               COUNT(*) FILTER (WHERE rating = 'irrelevant') AS irrelevant,
               COUNT(*) FILTER (WHERE rating = 'stale') AS stale,
               COUNT(*) FILTER (WHERE rating IS NOT NULL AND rating != '') AS rated
        FROM impressions
        WHERE actor = ? AND ts >= ?
    )
    SELECT t.calls,
           t.abstained,
           t.bytes,
           t.helpful,
           t.saved_repeat,
           t.missed,
           t.irrelevant,
           t.stale,
           t.rated,
           CASE WHEN t.calls > 0 THEN (
               SELECT ms
               FROM impressions
               WHERE actor = ? AND ts >= ?
               ORDER BY ms DESC
               LIMIT 1 OFFSET (SELECT calls - 1 - (95 * calls - 1) / 100 FROM totals)
           ) END AS p95_ms
    FROM totals t
"""


def _empty_metrics():
    return {"calls": 0, "ratings": {}, "days": _METRICS_DAYS, "abstained": 0, "bytes": 0, "p95_ms": None}


def _file_key(path: Path):
    try:
        st = os.stat(path)
        return (os.path.realpath(path), st.st_dev, st.st_ino)
    except OSError:
        return None


def _should_prune(file_key, bucket):
    if file_key is None:
        return True
    now = time.monotonic()
    state_key = (file_key, bucket)
    with _PRUNE_LOCK:
        state = _PRUNE_STATE.get(state_key)
        if state is None:
            _PRUNE_STATE[state_key] = [0, now]
            return True
        writes = state[0] + 1
        if writes >= _PRUNE_EVERY_WRITES or (now - state[1]) >= _PRUNE_EVERY_SECONDS:
            state[0] = 0
            state[1] = now
            return True
        state[0] = writes
        return False


def _ensure_initialized(db, path: Path):
    key = _file_key(path)
    if key is not None:
        with _INIT_LOCK:
            if key in _INITIALIZED:
                return
    with _INIT_LOCK:
        key = _file_key(path)
        if key is not None and key in _INITIALIZED:
            return
        try:
            db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(_SCHEMA_SQL)
        key = _file_key(path)
        if key is not None:
            _INITIALIZED.add(key)


def _connect_readonly(path: Path):
    uri = "file:" + quote(str(path.resolve()), safe="/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=15)


def _metrics(path: Path, actor):
    if not path.is_file():
        return _empty_metrics()
    cutoff = int(time.time()) - _METRICS_WINDOW_SECONDS
    with closing(_connect_readonly(path)) as db:
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='impressions'"
        ).fetchone() is not None
        if not has_table:
            return _empty_metrics()
        row = db.execute(_METRICS_SQL, (actor, cutoff, actor, cutoff)).fetchone()
        calls, abstained, total_bytes, *rating_counts, rated, p95_ms = row
        ratings = {
            name: count
            for name, count in zip(_RATINGS, rating_counts)
            if count
        }
        if rated > sum(rating_counts):
            for rating, count in db.execute(
                """SELECT rating, COUNT(*)
                   FROM impressions
                   WHERE actor = ? AND ts >= ?
                     AND rating IS NOT NULL AND rating != ''
                     AND rating NOT IN ('helpful', 'saved_repeat', 'missed', 'irrelevant', 'stale')
                   GROUP BY rating""",
                (actor, cutoff),
            ):
                if rating:
                    ratings[rating] = count
    return {
        "calls": calls,
        "ratings": ratings,
        "days": _METRICS_DAYS,
        "abstained": abstained,
        "bytes": total_bytes,
        "p95_ms": p95_ms,
    }


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


_STOPWORDS = frozenset(
    "the and for are from that what where when how who this with was can you please".split()
)

_SHORT_STOPWORDS = frozenset(
    "a an am as at be by do he i if in is it me my of on or so to up us we".split()
)


def words(text):
    return set(re.findall(r"\w{3,}", text.casefold())) - _STOPWORDS


def short_tokens(text):
    return (
        set(re.findall(r"[^\W_]+(?:/[^\W_]+)*[+#]*", text.casefold()))
        - _STOPWORDS
        - _SHORT_STOPWORDS
    )


def _stem_variants(token):
    if len(token) < 5 or not (token.isascii() and token.isalpha()):
        return set()
    stems = set()

    def add(candidate):
        if len(candidate) >= 4 and candidate not in _STOPWORDS:
            stems.add(candidate)

    if token.endswith("ications"):
        add(token[:-8] + "y")
    elif token.endswith("ication"):
        add(token[:-7] + "y")

    if token.endswith("ations"):
        base = token[:-6]
        add(base)
        add(base + "e")
    elif token.endswith("ation"):
        base = token[:-5]
        add(base)
        add(base + "e")

    if token.endswith("ions"):
        base = token[:-4]
        add(base)
        add(base + "e")
    elif token.endswith("ion"):
        base = token[:-3]
        add(base)
        add(base + "e")

    if token.endswith("ments"):
        add(token[:-5])
    elif token.endswith("ment"):
        add(token[:-4])

    if token.endswith("ies"):
        add(token[:-3] + "y")
    elif token.endswith("ied"):
        add(token[:-3] + "y")
    elif token.endswith("ing"):
        base = token[:-3]
        add(base)
        if len(base) >= 5 and base[-1] == base[-2] and base[-1] not in "aeiou":
            add(base[:-1])
        else:
            add(base + "e")
    elif token.endswith("ed"):
        base = token[:-2]
        add(base)
        if len(base) >= 5 and base[-1] == base[-2] and base[-1] not in "aeiou":
            add(base[:-1])
        else:
            add(base + "e")
    elif token.endswith(("shes", "ches", "xes", "zes", "sses")):
        add(token[:-2])
    elif token.endswith("s") and not token.endswith(("ss", "us", "is")):
        add(token[:-1])
    elif token.endswith("ily"):
        add(token[:-3] + "y")
    elif token.endswith("ly"):
        add(token[:-2])

    return stems


def _expand_tokens(tokens):
    expanded = set()
    for token in tokens:
        expanded.add(token)
        if "/" in token:
            for segment in token.split("/"):
                if len(segment) >= 2 and segment not in _STOPWORDS and segment not in _SHORT_STOPWORDS:
                    expanded.add(segment)
                    expanded.update(_stem_variants(segment))
        else:
            expanded.update(_stem_variants(token))
    return expanded


def _lexical_tokens(text):
    return _expand_tokens(short_tokens(text))


def _names_provenance(query, provenance):
    """True when the query holds every word of a file, repo, sender or author name.

    Kind, source, status and link segments, directories, and single words of a
    name ("py", "com", "docs") are too common to open the gate.
    """
    if not isinstance(provenance, str):
        return False
    for segment in provenance.split(" · "):
        label, _, value = segment.partition(": ")
        if label == "repo":
            repo, _, path = value.partition(":")
            short_name = short_tokens(repo.rsplit("/", 1)[-1])
            names = [short_tokens(repo), short_tokens(path.rsplit("/", 1)[-1])]
            if len(short_name) > 1:
                names.append(short_name)
        elif label == "file":
            names = [short_tokens(value.rsplit("/", 1)[-1])]
        elif label == "from":
            names = [short_tokens(part) for part in re.split("[<>]", value)]
        elif label == "by":
            # One-word authors are agent names such as "claude".
            author = short_tokens(value)
            names = [author] if len(author) > 1 else []
        else:
            continue
        if any(name and name <= query for name in names):
            return True
    return False


def _query_plan(raw_query):
    normalized = " ".join(raw_query.casefold().split())
    tokens = short_tokens(raw_query)
    if tokens:
        primary = words(raw_query)
        if primary == tokens:
            key = fingerprint(sorted(primary))
        else:
            key = fingerprint({"v": "short", "tokens": sorted(tokens)})
        return _expand_tokens(tokens), _lexical_tokens, key, False
    return set(), _lexical_tokens, fingerprint({"v": "raw", "query": normalized}), not normalized


def _without_explanation(hit):
    if isinstance(hit, dict) and isinstance(hit.get("explanation"), dict):
        return {k: v for k, v in hit.items() if k != "explanation"}
    return hit


def run(path, actor, action, args):
    db_path = Path(path)
    if action == "metrics":
        return _metrics(db_path, actor)
    if action not in ("preferences", "rate", "context"):
        raise ValueError
    with closing(sqlite3.connect(db_path, timeout=15)) as db:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=NORMAL")
        _ensure_initialized(db, db_path)
        file_key = _file_key(db_path)
        with db:
            db.execute("BEGIN IMMEDIATE")
            if action == "preferences":
                depth, budget = db.execute(
                    "SELECT depth,budget FROM limits WHERE actor=?", (actor,)
                ).fetchone() or (2, 1200)
                depth, budget = int(args.get("depth", depth)), int(args.get("budget", budget))
                if not 0 <= depth <= 4 or not 0 <= budget <= 8000:
                    raise ValueError
                db.execute("INSERT OR REPLACE INTO limits VALUES(?,?,?)", (actor, depth, budget))
                return {"depth": depth, "budget": budget}
            if action == "rate":
                if args["rating"] not in _RATINGS:
                    raise ValueError
                if _should_prune(file_key, "impressions"):
                    db.execute("DELETE FROM impressions WHERE ts < unixepoch()-7776000")
                if not db.execute(
                    "UPDATE impressions SET rating=? WHERE id=? AND actor=? AND ts >= unixepoch()-7776000",
                    (args["rating"], args["id"], actor),
                ).rowcount:
                    raise ValueError
                return {"recorded": True}
            if not isinstance(args["query"], str):
                raise ValueError
            raw_explain = args.get("explain", False)
            if raw_explain is None:
                explain = False
            elif isinstance(raw_explain, bool):
                explain = raw_explain
            else:
                raise ValueError
            if _should_prune(file_key, "seen"):
                db.execute("DELETE FROM seen WHERE ts < unixepoch()-86400")
            if _should_prune(file_key, "impressions"):
                db.execute("DELETE FROM impressions WHERE ts < unixepoch()-7776000")
            depth, budget = db.execute(
                "SELECT depth,budget FROM limits WHERE actor=?", (actor,)
            ).fetchone() or (2, 1200)
            base_depth = depth
            query, tokenizer, key, is_blank = _query_plan(args["query"])
            previous = None
            if not is_blank:
                previous = db.execute("""SELECT rating FROM impressions WHERE actor=? AND query_hash=?
                    AND rating IS NOT NULL ORDER BY rowid DESC LIMIT 1""", (actor, key)).fetchone()
            if depth and previous:
                depth = max(1, min(4, depth + {"missed": 1, "irrelevant": -1, "stale": -1}.get(previous[0], 0)))
            rating_adjusted = ("depth" not in args) and (depth != base_depth)
            depth = max(0, min(4, int(args.get("depth", depth))))
            budget = min(budget, int(args.get("budget", budget)))
            session = fingerprint(args.get("session")) if args.get("session") else None
            depth_cap = (0, 1, 3, 6, 10)[depth]
            semantic = args.get("semantic") is True
            results = list(args["results"])
            dropped = {
                "depth_cap": 0,
                "lexical_mismatch": 0,
                "byte_budget": 0,
                "session_dedup": 0,
            } if explain else None
            picks, size = [], 0
            for idx, hit in enumerate(results):
                if len(picks) >= depth_cap:
                    if dropped is not None:
                        dropped["depth_cap"] += len(results) - idx
                    break
                if (not semantic and query and not query.intersection(tokenizer(hit["summary"]))
                        and not _names_provenance(query, hit.get("provenance"))):
                    if dropped is not None:
                        dropped["lexical_mismatch"] += 1
                    continue
                normalized = _without_explanation(hit)
                item = fingerprint(normalized)
                cost = len(json.dumps(normalized, ensure_ascii=False).encode()) + 2
                if size + cost > budget:
                    if dropped is not None:
                        dropped["byte_budget"] += 1
                    continue
                if session and not db.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?,unixepoch())",
                                              (actor, session, item)).rowcount:
                    if dropped is not None:
                        dropped["session_dedup"] += 1
                    continue
                picks.append(hit)
                size += cost
            ref = secrets.token_hex(12)
            db.execute("INSERT INTO impressions VALUES(?,?,unixepoch(),?,?,?,NULL,?)",
                       (ref, actor, len(picks), size, args["ms"], key))
            out = {"id": ref, "results": picks, "bytes": size, "depth": depth}
            if explain:
                out["explanation"] = {
                    "focus": {
                        "candidates": len(results),
                        "selected": len(picks),
                        "depth": depth,
                        "depth_cap": depth_cap,
                        "budget_bytes": budget,
                        "used_bytes": size,
                        "semantic": semantic,
                        "rating_adjusted": rating_adjusted,
                        "dropped": dropped,
                    }
                }
            return out
