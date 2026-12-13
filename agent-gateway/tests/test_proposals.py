import pytest
from proposals import run


def test_immutable_review(tmp_path):
    def call(action, **args):
        return run(tmp_path / "queue", "owner", action, args, {"obsidian": tmp_path})

    args = dict(
        root="obsidian",
        operation="create",
        name="Note.md",
        content="One",
        request_id="a",
    )
    ref = call("propose", **args)["id"]
    assert ref == call("pending")["items"][0]["id"]
    assert not (tmp_path / "Note.md").exists()
    with pytest.raises(ValueError):
        call("propose", **dict(args, content="Two"))
    digest = call("review", id=ref, decision="approve")["sha256"]
    assert digest
    with pytest.raises(ValueError):
        call("review", id=ref, decision="approve")
    change = dict(args, operation="append", expectedSha256=digest, request_id="b")
    second = call("propose", **change)
    (tmp_path / "Note.md").write_text("Three")
    assert call("review", id=second["id"], decision="approve")["status"] == "conflict"
    assert (tmp_path / "Note.md").read_text() == "Three"
    with pytest.raises(ValueError):
        call("propose", **dict(args, name="../a.md"))
