import pytest
import focus


def test_focus(tmp_path):
    path = tmp_path / "focus.sqlite"
    def call(action="context", **args):
        return focus.run(path, "a", action, args)
    hits = [{"summary":"penguin migration", "id":i} for i in range(6)]
    args = dict(query="penguin", results=hits, ms=15, session="s")
    first = call(**args)
    assert first["results"] == hits[:3]
    assert call(**args)["results"] == hits[3:]
    assert not call(**args)["results"]
    assert not call(**dict(args, query="unrelated", session="t"))["results"]
    assert not call(**dict(args, session="t", budget=2))["results"]
    with pytest.raises(ValueError):
        focus.run(path, "b", "rate", dict(id=first["id"], rating="missed"))
    call("rate", id=first["id"], rating="missed")
    assert len(call(**dict(args, session="t"))["results"]) == 6
    assert call("metrics")["p95_ms"] == 15
    call("preferences", depth=0)
    assert not call(**dict(args, session="u"))["results"]
    assert b"penguin" not in path.read_bytes()


def test_explicit_semantic_search_respects_preferences(tmp_path):
    path = tmp_path/"focus.sqlite"
    args = dict(query="automobile",semantic=True,results=[{"summary":"car"}],ms=1)
    assert focus.run(path,"me","context",args)["results"]
    focus.run(path,"me","preferences",dict(depth=0))
    assert not focus.run(path,"me","context",args)["results"]
