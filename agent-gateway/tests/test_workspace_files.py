import hashlib
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import workspace_files
from workspace_files import run


def sha(text):
    if isinstance(text, str):
        text = text.encode("utf-8")
    return hashlib.sha256(text).hexdigest()


@pytest.fixture
def root(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


def create(root, name="note.txt", content="hello"):
    return run(str(root), "create", {"name": name, "content": content})


def read_all(root, name="note.txt"):
    return run(str(root), "read", {"name": name})


def test_create_read_and_list_roundtrip(root):
    created = create(root, "note.txt", "hello world")
    assert created["name"] == "note.txt"
    assert created["size"] == 5 + 6
    assert created["sha256"] == sha("hello world")
    assert (root / "note.txt").read_text(encoding="utf-8") == "hello world"

    create(root, "data.json", '{"a": 1}')
    create(root, "md.md", "# Title\n")

    listed = run(str(root), "list", {})
    assert listed["total"] == 3
    assert [f["name"] for f in listed["files"]] == ["data.json", "md.md", "note.txt"]
    by_name = {f["name"]: f for f in listed["files"]}
    assert by_name["note.txt"]["sha256"] == sha("hello world")
    assert by_name["note.txt"]["size"] == 11
    assert listed["next_offset"] is None

    result = read_all(root)
    assert result["content"] == "hello world"
    assert result["sha256"] == sha("hello world")
    assert result["total"] == 11
    assert result["next_offset"] is None


def test_list_empty_workspace(root):
    result = run(str(root), "list", {})
    assert result["files"] == []
    assert result["total"] == 0
    assert result["next_offset"] is None


def test_list_pagination_is_bounded_and_deterministic(root):
    for index in range(5):
        create(root, f"f{index}.txt", f"content {index}")
    page1 = run(str(root), "list", {"offset": 0, "limit": 2})
    assert [f["name"] for f in page1["files"]] == ["f0.txt", "f1.txt"]
    assert page1["total"] == 5
    assert page1["next_offset"] == 2
    page2 = run(str(root), "list", {"offset": page1["next_offset"], "limit": 2})
    assert [f["name"] for f in page2["files"]] == ["f2.txt", "f3.txt"]
    page3 = run(str(root), "list", {"offset": 4, "limit": 2})
    assert [f["name"] for f in page3["files"]] == ["f4.txt"]
    assert page3["next_offset"] is None
    beyond = run(str(root), "list", {"offset": 99, "limit": 2})
    assert beyond["files"] == []
    assert beyond["next_offset"] is None


def test_read_pagination_and_next_offset(root):
    create(root, "note.txt", "abcdefghij")
    page1 = run(str(root), "read", {"name": "note.txt", "offset": 0, "limit": 4})
    assert page1["content"] == "abcd"
    assert page1["offset"] == 0
    assert page1["total"] == 10
    assert page1["next_offset"] == 4
    assert page1["truncated"] is True
    page2 = run(
        str(root), "read", {"name": "note.txt", "offset": page1["next_offset"], "limit": 4}
    )
    assert page2["content"] == "efgh"
    assert page2["next_offset"] == 8
    page3 = run(
        str(root), "read", {"name": "note.txt", "offset": page2["next_offset"], "limit": 4}
    )
    assert page3["content"] == "ij"
    assert page3["next_offset"] is None
    empty = run(str(root), "read", {"name": "note.txt", "offset": 10})
    assert empty["content"] == ""
    assert empty["next_offset"] is None


def test_read_pagination_counts_characters_not_bytes(root):
    create(root, "note.txt", "héllo wörld")
    page = run(str(root), "read", {"name": "note.txt", "offset": 1, "limit": 3})
    assert page["content"] == "éll"
    assert page["total"] == 11
    assert page["size"] == len("héllo wörld".encode("utf-8"))


def test_create_existing_raises_and_preserves_content(root):
    create(root, content="first")
    with pytest.raises(ValueError):
        create(root, content="second")
    assert (root / "note.txt").read_text(encoding="utf-8") == "first"


def test_replace_requires_matching_expected_sha256(root):
    create(root, content="old")
    with pytest.raises(ValueError):
        run(str(root), "replace", {"name": "note.txt", "content": "new"})
    with pytest.raises(ValueError):
        run(
            str(root),
            "replace",
            {"name": "note.txt", "content": "new", "expectedSha256": sha("other")},
        )
    assert (root / "note.txt").read_text(encoding="utf-8") == "old"

    result = run(
        str(root),
        "replace",
        {"name": "note.txt", "content": "new", "expectedSha256": sha("old").upper()},
    )
    assert result["sha256"] == sha("new")
    assert (root / "note.txt").read_text(encoding="utf-8") == "new"


def test_append_requires_matching_expected_sha256(root):
    create(root, content="abc")
    with pytest.raises(ValueError):
        run(str(root), "append", {"name": "note.txt", "content": "d"})
    with pytest.raises(ValueError):
        run(
            str(root),
            "append",
            {"name": "note.txt", "content": "d", "expectedSha256": sha("wrong")},
        )
    assert (root / "note.txt").read_text(encoding="utf-8") == "abc"

    result = run(
        str(root),
        "append",
        {"name": "note.txt", "content": "def", "expectedSha256": sha("abc")},
    )
    assert result["sha256"] == sha("abcdef")
    assert result["size"] == 6
    assert (root / "note.txt").read_text(encoding="utf-8") == "abcdef"


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        ".",
        "..",
        "../outside.txt",
        "sub/note.txt",
        "/absolute.txt",
        "..\\outside.txt",
        "sub\\note.txt",
        "note.txt\x00",
        ".hidden.txt",
        " note.txt",
        "note.txt ",
        "note",
        "note.exe",
        "note.txt.exe",
        "note.",
        "x" * 300 + ".txt",
    ],
)
def test_invalid_names_rejected(root, bad_name):
    with pytest.raises(ValueError):
        run(str(root), "create", {"name": bad_name, "content": "x"})
    assert list(root.iterdir()) == []
    with pytest.raises(ValueError):
        run(str(root), "read", {"name": bad_name})


def test_missing_name_content_and_sha_are_errors(root):
    create(root)
    with pytest.raises(ValueError):
        run(str(root), "read", {})
    with pytest.raises(ValueError):
        run(str(root), "read", {"name": "missing.txt"})
    with pytest.raises(ValueError):
        run(str(root), "create", {"name": "new.txt"})
    with pytest.raises(ValueError):
        run(str(root), "create", {"content": "x"})
    with pytest.raises(ValueError):
        run(str(root), "replace", {"name": "missing.txt", "content": "x", "expectedSha256": sha("")})
    with pytest.raises(ValueError):
        run(str(root), "append", {"name": "missing.txt", "content": "x", "expectedSha256": sha("")})


@pytest.mark.parametrize("bad_sha", ["", "abc", "g" * 64, "a" * 63, "a" * 65, 42, None])
def test_malformed_expected_sha256_rejected(root, bad_sha):
    create(root, content="abc")
    with pytest.raises(ValueError):
        run(
            str(root),
            "replace",
            {"name": "note.txt", "content": "x", "expectedSha256": bad_sha},
        )
    assert (root / "note.txt").read_text(encoding="utf-8") == "abc"


@pytest.mark.parametrize(
    "bad_args",
    [
        {"offset": -1},
        {"offset": 1.5},
        {"offset": "1"},
        {"offset": True},
        {"offset": None},
        {"limit": 0},
        {"limit": -1},
        {"limit": workspace_files.MAX_LIST_LIMIT + 1},
        {"limit": 100000},
        {"limit": 2.0},
        {"limit": "10"},
        {"limit": False},
    ],
)
def test_invalid_list_pagination_rejected(root, bad_args):
    with pytest.raises(ValueError):
        run(str(root), "list", bad_args)


@pytest.mark.parametrize(
    "bad_args",
    [
        {"offset": -1},
        {"offset": 0.5},
        {"limit": 0},
        {"limit": workspace_files.MAX_READ_LIMIT + 1},
    ],
)
def test_invalid_read_pagination_rejected(root, bad_args):
    create(root)
    with pytest.raises(ValueError):
        run(str(root), "read", {"name": "note.txt", **bad_args})


@pytest.mark.parametrize(
    "args,action",
    [
        ({"bogus": 1}, "list"),
        ({"name": "a.txt", "content": "x"}, "bogus"),
        ({"name": "a.txt", "content": "x", "expectedSha256": sha("")}, "create"),
        ({"name": "a.txt"}, "list"),
        (None, "list"),
        ([], "list"),
        ("x", "list"),
    ],
)
def test_unknown_action_and_arguments_rejected(root, args, action):
    with pytest.raises(ValueError):
        run(str(root), action, args)
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("bad_content", [b"bytes", 42, None, ["x"], {"x": 1}])
def test_non_string_content_rejected(root, bad_content):
    with pytest.raises(ValueError):
        run(str(root), "create", {"name": "a.txt", "content": bad_content})
    assert not (root / "a.txt").exists()


def test_symlink_inside_workspace_rejected_and_outside_untouched(root, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)

    for action, args in [
        ("read", {"name": "link.txt"}),
        ("create", {"name": "link.txt", "content": "hacked"}),
        (
            "replace",
            {"name": "link.txt", "content": "hacked", "expectedSha256": sha("secret")},
        ),
        (
            "append",
            {"name": "link.txt", "content": "hacked", "expectedSha256": sha("secret")},
        ),
    ]:
        with pytest.raises(ValueError):
            run(str(root), action, args)
    assert outside.read_text(encoding="utf-8") == "secret"

    listed = run(str(root), "list", {})
    assert listed["files"] == []
    assert listed["total"] == 0


def test_dangling_symlink_blocks_create(root, tmp_path):
    target = tmp_path / "does-not-exist.txt"
    (root / "link.txt").symlink_to(target)
    with pytest.raises(ValueError):
        run(str(root), "create", {"name": "link.txt", "content": "x"})
    assert not target.exists()


def test_hardlink_inside_workspace_rejected_and_outside_untouched(root, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    os.link(outside, root / "linked.txt")

    for action, args in [
        ("read", {"name": "linked.txt"}),
        (
            "replace",
            {
                "name": "linked.txt",
                "content": "hacked",
                "expectedSha256": sha("secret"),
            },
        ),
        (
            "append",
            {
                "name": "linked.txt",
                "content": "hacked",
                "expectedSha256": sha("secret"),
            },
        ),
    ]:
        with pytest.raises(ValueError):
            run(str(root), action, args)
    assert outside.read_text(encoding="utf-8") == "secret"

    listed = run(str(root), "list", {})
    assert listed["files"] == []


def test_directory_with_text_suffix_rejected(root):
    (root / "dir.txt").mkdir()
    with pytest.raises(ValueError):
        run(str(root), "read", {"name": "dir.txt"})
    with pytest.raises(ValueError):
        run(str(root), "create", {"name": "dir.txt", "content": "x"})
    assert run(str(root), "list", {})["files"] == []


def test_invalid_utf8_file_rejected_and_not_listed(root):
    (root / "bad.txt").write_bytes(b"\xff\xfe not utf8")
    create(root, "good.txt", "ok")
    with pytest.raises(ValueError):
        run(str(root), "read", {"name": "bad.txt"})
    listed = run(str(root), "list", {})
    assert [f["name"] for f in listed["files"]] == ["good.txt"]
    assert listed["total"] == 1


def test_oversized_content_rejected_without_touching_file(root):
    oversized = "x" * (workspace_files.MAX_FILE_BYTES + 1)
    with pytest.raises(ValueError):
        run(str(root), "create", {"name": "big.txt", "content": oversized})
    assert not (root / "big.txt").exists()

    create(root, content="abc")
    with pytest.raises(ValueError):
        run(
            str(root),
            "append",
            {"name": "note.txt", "content": oversized, "expectedSha256": sha("abc")},
        )
    assert (root / "note.txt").read_text(encoding="utf-8") == "abc"

    exactly = "y" * workspace_files.MAX_FILE_BYTES
    result = run(str(root), "create", {"name": "exact.txt", "content": exactly})
    assert result["size"] == workspace_files.MAX_FILE_BYTES


def test_existing_oversized_file_rejected(root):
    with open(root / "big.txt", "wb") as handle:
        handle.write(b"x" * (workspace_files.MAX_FILE_BYTES + 1))
    with pytest.raises(ValueError):
        run(str(root), "read", {"name": "big.txt"})
    assert run(str(root), "list", {})["files"] == []


def test_root_must_be_existing_directory(root, tmp_path):
    with pytest.raises(ValueError):
        run(str(tmp_path / "nope"), "list", {})
    a_file = tmp_path / "afile"
    a_file.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        run(str(a_file), "list", {})
    with pytest.raises(ValueError):
        run("", "list", {})
    with pytest.raises(ValueError):
        run(None, "list", {})


def test_root_symlink_rejected(root, tmp_path):
    link_root = tmp_path / "root-link"
    link_root.symlink_to(root, target_is_directory=True)
    for candidate in (str(link_root), str(link_root) + "/", str(link_root) + "/."):
        with pytest.raises(ValueError):
            run(candidate, "list", {})


def test_list_does_not_leak_file_descriptors(root):
    fd_dir = Path("/proc/self/fd")
    if not fd_dir.is_dir():
        pytest.skip("requires /proc")
    create(root)
    before = len(list(fd_dir.iterdir()))
    for _ in range(20):
        run(str(root), "list", {})
        run(str(root), "read", {"name": "note.txt"})
    assert len(list(fd_dir.iterdir())) <= before + 1


def test_failed_writes_leave_no_temp_files(root):
    create(root, content="original")
    with pytest.raises(ValueError):
        run(
            str(root),
            "replace",
            {"name": "note.txt", "content": "new", "expectedSha256": sha("nope")},
        )
    with pytest.raises(ValueError):
        run(str(root), "create", {"name": "note.txt", "content": "dup"})
    assert [p.name for p in root.iterdir()] == ["note.txt"]
    assert (root / "note.txt").read_text(encoding="utf-8") == "original"


def test_empty_file_create_read_replace_append(root):
    created = create(root, content="")
    assert created["size"] == 0
    assert created["sha256"] == sha("")
    assert read_all(root)["content"] == ""
    result = run(
        str(root),
        "append",
        {"name": "note.txt", "content": "x", "expectedSha256": sha("")},
    )
    assert result["sha256"] == sha("x")


def test_replace_preserves_file_mode(root):
    create(root, content="abc")
    os.chmod(root / "note.txt", 0o640)
    run(
        str(root),
        "replace",
        {"name": "note.txt", "content": "abcdef", "expectedSha256": sha("abc")},
    )
    assert os.stat(root / "note.txt").st_mode & 0o777 == 0o640


def test_concurrent_create_only_one_wins(root):
    def attempt(index):
        try:
            run(str(root), "create", {"name": "race.txt", "content": str(index)})
            return "ok"
        except ValueError:
            return "error"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(attempt, range(8)))
    assert outcomes.count("ok") == 1
    assert outcomes.count("error") == 7
    content = (root / "race.txt").read_text(encoding="utf-8")
    assert content in {str(i) for i in range(8)}


def test_concurrent_append_with_same_sha_only_one_wins(root):
    create(root, content="base")
    expected = sha("base")

    def attempt(index):
        try:
            run(
                str(root),
                "append",
                {
                    "name": "note.txt",
                    "content": f"-{index}",
                    "expectedSha256": expected,
                },
            )
            return "ok"
        except ValueError:
            return "error"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(attempt, range(8)))
    assert outcomes.count("ok") == 1
    final = (root / "note.txt").read_text(encoding="utf-8")
    assert final.startswith("base-")
    assert len(final) == len("base-0")


def test_concurrent_sequential_appends_with_fresh_sha(root):
    create(root, content="")

    def append_one(index):
        # Optimistic-concurrency pattern: re-read, then append against
        # the digest just observed.
        current = run(str(root), "read", {"name": "note.txt"})["sha256"]
        run(
            str(root),
            "append",
            {
                "name": "note.txt",
                "content": f"{index}\n",
                "expectedSha256": current,
            },
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(append_one, i) for i in range(4)]
        # Some may legitimately lose the optimistic race; the file must
        # still contain a clean prefix built only from whole appends.
        for future in futures:
            try:
                future.result()
            except ValueError:
                pass
    final = (root / "note.txt").read_text(encoding="utf-8")
    lines = [line for line in final.splitlines() if line]
    assert len(lines) == len(set(lines))
    assert all(line in {"0", "1", "2", "3"} for line in lines)
