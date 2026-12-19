import runpy
import sqlite3
from email.utils import formatdate
from pathlib import Path
from unittest.mock import Mock


def test_draft_only_once_and_recheck():
    run = runpy.run_path(str(Path(__file__).with_name("personal_replies.py")))["run"]
    message = dict(sender="Sam <sam@example.org>", flags=[], date=formatdate(),
                   subject="Meeting", memory_id="42")
    writes = []
    def call(tool, action, **args):
        if action == "accounts":
            return {"accounts": ["me@example.com"]}
        if action == "list":
            return {"messages": [message]}
        if action == "thread":
            return {"messages": [{"id":42, "metadata":{"sender":message["sender"]}}], "total":1}
        if action == "read":
            return {"text":"Which room should I book?"}
        writes.append((tool, action, args))
        raise TimeoutError
    run.__globals__.update(call=call, compose=Mock(return_value="How many seats do we need?"))
    db = sqlite3.connect(":memory:")
    assert run(db, 0, True) == (1, 1, 0)
    assert not writes
    try:
        run(db, 0)
    except SystemExit:
        pass
    run(db, 0)
    assert len(writes) == 1
    tool, action, args = writes[0]
    assert (tool, action) == ("mail", "draft")
    assert args["to"] == "sam@example.org" and args["reply_to_id"] == "42"
    assert args["body"] == "How many seats do we need?"
    assert "draft_id" not in args
    message["memory_id"] = "43"
    assert not run.__globals__["prepare"]("me@example.com", ("42",args["to"],"Meeting"))
    db.close()


def test_skip_seen_self_and_bulk():
    candidate = runpy.run_path(str(Path(__file__).with_name("personal_replies.py")))["candidate"]
    msg = dict(sender="sam@example.org", subject="Hello", memory_id="10", date=formatdate(), flags=[])
    assert candidate(msg, set(), 0)
    assert not candidate(msg, {msg["sender"]}, 0)
    for changes in ({"sender":"no-reply@example.org"},{"flags":[r"\Answered"]},{"flags":[r"\Seen"]},{"subject":"Hello\nBcc: x"}):
        assert not candidate({**msg, **changes}, set(), 0)
