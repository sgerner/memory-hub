"""Bounded context selection. Persist only hashes, counts and explicit ratings."""
import hashlib
import json
import re
import secrets
import sqlite3
from contextlib import closing


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def words(text):
    return set(re.findall(r"\w{3,}", text.casefold())) - set(
        "the and for are from that what where when how who this with was can you please".split())


def run(path, actor, action, args):
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.executescript("""
          CREATE TABLE IF NOT EXISTS impressions(
            id TEXT PRIMARY KEY, actor TEXT, ts INTEGER, count INTEGER, bytes INTEGER,
            ms INTEGER, rating TEXT, query_hash TEXT);
          CREATE TABLE IF NOT EXISTS seen(
            actor TEXT, session TEXT, item TEXT, ts INTEGER, PRIMARY KEY(actor,session,item));
          CREATE TABLE IF NOT EXISTS limits(actor TEXT PRIMARY KEY, depth INTEGER, budget INTEGER);
        """)
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM seen WHERE ts < unixepoch()-86400")
        db.execute("DELETE FROM impressions WHERE ts < unixepoch()-7776000")
        depth, budget = db.execute("SELECT depth,budget FROM limits WHERE actor=?", (actor,)).fetchone() or (2, 1200)
        if action == "preferences":
            depth, budget = int(args.get("depth", depth)), int(args.get("budget", budget))
            if not 0 <= depth <= 4 or not 0 <= budget <= 8000:
                raise ValueError
            db.execute("INSERT OR REPLACE INTO limits VALUES(?,?,?)", (actor, depth, budget))
            return {"depth": depth, "budget": budget}
        if action == "rate":
            if args["rating"] not in ("helpful", "missed", "irrelevant", "stale"):
                raise ValueError
            if not db.execute("UPDATE impressions SET rating=? WHERE id=? AND actor=?",
                              (args["rating"], args["id"], actor)).rowcount:
                raise ValueError
            return {"recorded": True}
        if action == "metrics":
            rows = db.execute("SELECT rating,count,bytes,ms FROM impressions WHERE actor=? ORDER BY ms",
                              (actor,)).fetchall()
            ratings = {}
            for rating, *_ in rows:
                if rating:
                    ratings[rating] = ratings.get(rating, 0) + 1
            return {"calls": len(rows), "ratings": ratings, "days": 90,
                    "abstained": sum(r[1] == 0 for r in rows),
                    "bytes": sum(r[2] for r in rows),
                    "p95_ms": rows[(95*len(rows)-1)//100][3] if rows else None}
        if action != "context" or not isinstance(args["query"], str):
            raise ValueError
        query = words(args["query"])
        key = fingerprint(sorted(query))
        previous = db.execute("""SELECT rating FROM impressions WHERE actor=? AND query_hash=?
            AND rating IS NOT NULL ORDER BY rowid DESC LIMIT 1""", (actor, key)).fetchone()
        if depth and previous:
            depth = max(1, min(4, depth + {"missed": 1, "irrelevant": -1, "stale": -1}.get(previous[0], 0)))
        depth = max(0, min(4, int(args.get("depth", depth))))
        budget = min(budget, int(args.get("budget", budget)))
        session = fingerprint(args.get("session")) if args.get("session") else None
        picks, size = [], 0
        for hit in args["results"]:
            if len(picks) >= (0, 1, 3, 6, 10)[depth]:
                break
            if args.get("semantic") is not True and not query.intersection(words(hit["summary"])):
                continue
            item = fingerprint(hit)
            cost = len(json.dumps(hit, ensure_ascii=False).encode()) + 2
            if size + cost > budget:
                continue
            if session and not db.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?,unixepoch())",
                                          (actor, session, item)).rowcount:
                continue
            picks.append(hit)
            size += cost
        ref = secrets.token_hex(12)
        db.execute("INSERT INTO impressions VALUES(?,?,unixepoch(),?,?,?,NULL,?)",
                   (ref, actor, len(picks), size, args["ms"], key))
        return {"id": ref, "results": picks, "bytes": size, "depth": depth}
