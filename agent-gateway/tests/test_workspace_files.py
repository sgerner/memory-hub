import hashlib
import os
import sys
import threading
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


def test_list_single_pass_and_warm_cache_reads(root, monkeypatch):
    for index in range(50):
        create(root, f"file_{index:02d}.txt", f"payload-{index}")

    if hasattr(workspace_files, "_UTF8_CACHE_LOCK"):
        with workspace_files._UTF8_CACHE_LOCK:
            workspace_files._UTF8_VALIDATION_CACHE.clear()

    read_calls = 0
    decode_calls = 0
    validate_calls = 0
    orig_read = workspace_files._read_existing
    orig_decode = workspace_files._decode
    orig_validate = workspace_files._validate_existing_utf8

    def counting_read(root_fd, name):
        nonlocal read_calls
        read_calls += 1
        return orig_read(root_fd, name)

    def counting_decode(data):
        nonlocal decode_calls
        decode_calls += 1
        return orig_decode(data)

    def counting_validate(root_fd, name):
        nonlocal validate_calls
        validate_calls += 1
        return orig_validate(root_fd, name)

    monkeypatch.setattr(workspace_files, "_read_existing", counting_read)
    monkeypatch.setattr(workspace_files, "_decode", counting_decode)
    monkeypatch.setattr(
        workspace_files, "_validate_existing_utf8", counting_validate
    )

    cold = run(str(root), "list", {"offset": 0, "limit": 10})
    assert cold["total"] == 50
    assert len(cold["files"]) == 10
    assert cold["next_offset"] == 10
    assert [f["name"] for f in cold["files"]] == [f"file_{i:02d}.txt" for i in range(10)]
    assert read_calls == 10
    assert decode_calls == 10
    assert validate_calls == 40

    read_calls = 0
    decode_calls = 0
    validate_calls = 0
    warm = run(str(root), "list", {"offset": 0, "limit": 10})
    assert warm == cold
    assert read_calls == 0
    assert decode_calls == 0
    assert validate_calls == 0


def test_list_excludes_off_page_invalid_utf8_from_total(root):
    for index in range(15):
        create(root, f"file_{index:02d}.txt", f"ok-{index}")
    # Invalid UTF-8 before offset and after offset + limit
    (root / "file_00.txt").write_bytes(b"\xff\xfe bad-before")
    (root / "file_14.txt").write_bytes(b"\xff\xfe bad-after")

    page = run(str(root), "list", {"offset": 2, "limit": 5})
    assert page["total"] == 13
    assert [f["name"] for f in page["files"]] == [
        "file_03.txt",
        "file_04.txt",
        "file_05.txt",
        "file_06.txt",
        "file_07.txt",
    ]
    assert page["next_offset"] == 7

    # Warm call must return the exact same result and total
    warm = run(str(root), "list", {"offset": 2, "limit": 5})
    assert warm == page


def test_list_cache_invalidates_on_overwrite_and_replace(root):
    for index in range(12):
        create(root, f"file_{index:02d}.txt", f"v1-{index}")

    first = run(str(root), "list", {"offset": 0, "limit": 5})
    assert first["total"] == 12

    # Overwrite an off-page file with invalid UTF-8 bytes
    (root / "file_10.txt").write_bytes(b"\x80\x81 invalid")
    second = run(str(root), "list", {"offset": 0, "limit": 5})
    assert second["total"] == 11

    # Overwrite it back to valid UTF-8
    (root / "file_10.txt").write_text("valid again", encoding="utf-8")
    third = run(str(root), "list", {"offset": 0, "limit": 5})
    assert third["total"] == 12

    # Replace an on-page file via workspace_files.run and verify fresh sha256/size
    replace_res = run(
        str(root),
        "replace",
        {
            "name": "file_00.txt",
            "content": "updated-content",
            "expectedSha256": sha("v1-0"),
        },
    )
    assert replace_res["sha256"] == sha("updated-content")
    fourth = run(str(root), "list", {"offset": 0, "limit": 5})
    assert fourth["total"] == 12
    assert fourth["files"][0]["sha256"] == sha("updated-content")
    assert fourth["files"][0]["size"] == len("updated-content")


def test_list_rejects_symlinks_hardlinks_and_oversized_live_after_warm_cache(
    root, tmp_path
):
    for index in range(12):
        create(root, f"file_{index:02d}.txt", f"ok-{index}")

    # Warm the cache for all 12 files
    initial = run(str(root), "list", {"offset": 0, "limit": 5})
    assert initial["total"] == 12

    # 1. Replace an off-page cached file with a symlink
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (root / "file_09.txt").unlink()
    (root / "file_09.txt").symlink_to(outside)

    # 2. Add a hard link to an off-page cached file (st_nlink becomes 2)
    os.link(root / "file_10.txt", tmp_path / "extra_hardlink.txt")

    # 3. Grow an off-page cached file beyond MAX_FILE_BYTES
    (root / "file_11.txt").write_bytes(b"x" * (workspace_files.MAX_FILE_BYTES + 1))

    listed = run(str(root), "list", {"offset": 0, "limit": 5})
    assert listed["total"] == 9
    all_listed = run(str(root), "list", {"offset": 0, "limit": 20})
    listed_names = [f["name"] for f in all_listed["files"]]
    assert "file_09.txt" not in listed_names
    assert "file_10.txt" not in listed_names
    assert "file_11.txt" not in listed_names


def test_list_does_not_cache_transient_read_errors(root, monkeypatch):
    for index in range(12):
        create(root, f"file_{index:02d}.txt", f"ok-{index}")

    with workspace_files._UTF8_CACHE_LOCK:
        workspace_files._UTF8_VALIDATION_CACHE.clear()

    orig_open = workspace_files.os.open
    failed_names: set[str] = set()

    def flaky_open(path, flags, *args, **kwargs):
        if (
            kwargs.get("dir_fd") is not None
            and path in {"file_02.txt", "file_10.txt"}
            and path not in failed_names
        ):
            failed_names.add(path)
            raise OSError("transient I/O error")
        return orig_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(workspace_files.os, "open", flaky_open)

    first = run(str(root), "list", {"offset": 0, "limit": 5})
    assert first["total"] == 10
    assert "file_02.txt" not in [f["name"] for f in first["files"]]

    second = run(str(root), "list", {"offset": 0, "limit": 5})
    assert second["total"] == 12
    assert "file_02.txt" in [f["name"] for f in second["files"]]


def test_utf8_validation_cache_lru_eviction(monkeypatch):
    monkeypatch.setattr(workspace_files, "_UTF8_CACHE_MAX_ENTRIES", 3)
    with workspace_files._UTF8_CACHE_LOCK:
        workspace_files._UTF8_VALIDATION_CACHE.clear()

    e1 = workspace_files._CacheEntry(valid=True, size=10, sha256=sha("entry-1"))
    e2 = workspace_files._CacheEntry(valid=True, size=20, sha256=sha("entry-2"))
    e3 = workspace_files._CacheEntry(valid=False)
    e4 = workspace_files._CacheEntry(valid=True, size=40, sha256=sha("entry-4"))

    workspace_files._cache_set(("k1",), e1)
    workspace_files._cache_set(("k2",), e2)
    workspace_files._cache_set(("k3",), e3)
    # Touch k1 so k2 becomes least recently used
    assert workspace_files._cache_get(("k1",)) == e1
    workspace_files._cache_set(("k4",), e4)

    assert workspace_files._cache_get(("k2",)) is None
    assert workspace_files._cache_get(("k1",)) == e1
    assert workspace_files._cache_get(("k3",)) == e3
    assert workspace_files._cache_get(("k4",)) == e4


def test_list_pagination_reuses_cached_digests_and_refreshes_on_modification(
    root, monkeypatch
):
    for index in range(25):
        create(root, f"file_{index:02d}.txt", f"body-{index}")

    with workspace_files._UTF8_CACHE_LOCK:
        workspace_files._UTF8_VALIDATION_CACHE.clear()

    read_calls = 0
    decode_calls = 0
    validate_calls = 0
    orig_read = workspace_files._read_existing
    orig_decode = workspace_files._decode
    orig_validate = workspace_files._validate_existing_utf8

    def counting_read(root_fd, name):
        nonlocal read_calls
        read_calls += 1
        return orig_read(root_fd, name)

    def counting_decode(data):
        nonlocal decode_calls
        decode_calls += 1
        return orig_decode(data)

    def counting_validate(root_fd, name):
        nonlocal validate_calls
        validate_calls += 1
        return orig_validate(root_fd, name)

    monkeypatch.setattr(workspace_files, "_read_existing", counting_read)
    monkeypatch.setattr(workspace_files, "_decode", counting_decode)
    monkeypatch.setattr(
        workspace_files, "_validate_existing_utf8", counting_validate
    )

    # First page warms the cache for all files in the directory:
    # 10 on-page entries via _read_existing/_decode, 15 off-page via streaming validator.
    page1 = run(str(root), "list", {"offset": 0, "limit": 10})
    assert page1["total"] == 25
    assert [f["name"] for f in page1["files"]] == [f"file_{i:02d}.txt" for i in range(10)]
    assert read_calls == 10
    assert decode_calls == 10
    assert validate_calls == 15

    # Paginating to the second page lazily hashes only the 10 on-page entries
    # whose off-page cache entries had sha256=None.
    read_calls = 0
    decode_calls = 0
    validate_calls = 0
    page2 = run(str(root), "list", {"offset": 10, "limit": 10})
    assert page2["total"] == 25
    assert page2["next_offset"] == 20
    assert [f["name"] for f in page2["files"]] == [
        f"file_{i:02d}.txt" for i in range(10, 20)
    ]
    assert [f["sha256"] for f in page2["files"]] == [
        sha(f"body-{i}") for i in range(10, 20)
    ]
    assert [f["size"] for f in page2["files"]] == [
        len(f"body-{i}") for i in range(10, 20)
    ]
    assert read_calls == 10
    assert decode_calls == 10
    assert validate_calls == 0

    # Re-fetching the second page hits the cache with zero reads/decodes.
    read_calls = 0
    decode_calls = 0
    validate_calls = 0
    page2_cached = run(str(root), "list", {"offset": 10, "limit": 10})
    assert page2_cached == page2
    assert read_calls == 0
    assert decode_calls == 0
    assert validate_calls == 0

    # Modifying an on-page file (via external overwrite) must refresh only that file.
    (root / "file_12.txt").write_text("modified-body-12-updated", encoding="utf-8")
    read_calls = 0
    decode_calls = 0
    validate_calls = 0
    page2_refreshed = run(str(root), "list", {"offset": 10, "limit": 10})
    assert read_calls == 1
    assert decode_calls == 1
    assert validate_calls == 0
    by_name = {entry["name"]: entry for entry in page2_refreshed["files"]}
    assert by_name["file_12.txt"]["sha256"] == sha("modified-body-12-updated")
    assert by_name["file_12.txt"]["size"] == len("modified-body-12-updated")
    assert by_name["file_12.txt"]["size_bytes"] == len("modified-body-12-updated")

    # Subsequent call on the refreshed second page hits cache again.
    read_calls = 0
    decode_calls = 0
    validate_calls = 0
    page2_warm = run(str(root), "list", {"offset": 10, "limit": 10})
    assert page2_warm == page2_refreshed
    assert read_calls == 0
    assert decode_calls == 0
    assert validate_calls == 0


def test_list_releases_lock_before_reading_files_allowing_concurrent_create(
    root, monkeypatch
):
    for index in range(10):
        create(root, f"file_{index:02d}.txt", f"payload-{index}")

    with workspace_files._UTF8_CACHE_LOCK:
        workspace_files._UTF8_VALIDATION_CACHE.clear()

    entered_read = threading.Event()
    allow_read_finish = threading.Event()
    orig_read = workspace_files._read_existing

    def blocking_read(root_fd, name):
        if name == "file_00.txt":
            entered_read.set()
            assert allow_read_finish.wait(timeout=5.0)
        return orig_read(root_fd, name)

    monkeypatch.setattr(workspace_files, "_read_existing", blocking_read)
    # Shorten lock timeout so holding LOCK_SH across reads fails quickly.
    monkeypatch.setattr(workspace_files, "_LOCK_TIMEOUT_SECONDS", 0.5)

    list_result: dict = {}
    list_error: list[BaseException] = []

    def run_list():
        try:
            list_result["value"] = run(str(root), "list", {"offset": 0, "limit": 5})
        except BaseException as exc:
            list_error.append(exc)

    worker = threading.Thread(target=run_list)
    worker.start()
    try:
        assert entered_read.wait(timeout=5.0)
        # If LOCK_SH were still held during _read_existing, this create
        # (which needs LOCK_EX) would block and fail with "workspace is busy".
        created = create(root, "concurrent_new.txt", "created-while-listing")
        assert created["success"] is True
        assert created["sha256"] == sha("created-while-listing")
    finally:
        allow_read_finish.set()
        worker.join(timeout=5.0)

    assert not list_error
    assert list_result["value"]["total"] == 10
    assert (root / "concurrent_new.txt").read_text(encoding="utf-8") == "created-while-listing"


def test_list_cold_computes_sha256_only_for_on_page_entries(root, monkeypatch):
    for index in range(50):
        create(root, f"file_{index:02d}.txt", f"content-{index}")

    with workspace_files._UTF8_CACHE_LOCK:
        workspace_files._UTF8_VALIDATION_CACHE.clear()

    sha_calls = 0
    orig_sha256 = workspace_files.hashlib.sha256

    def counting_sha256(*args, **kwargs):
        nonlocal sha_calls
        sha_calls += 1
        return orig_sha256(*args, **kwargs)

    monkeypatch.setattr(workspace_files.hashlib, "sha256", counting_sha256)

    page1 = run(str(root), "list", {"offset": 0, "limit": 10})
    assert page1["total"] == 50
    assert len(page1["files"]) == 10
    assert sha_calls <= 10

    # Verify off-page cached entries have sha256=None until requested on-page.
    off_page_info = os.stat(root / "file_25.txt", follow_symlinks=False)
    cached_off_page = workspace_files._cache_get(
        workspace_files._validation_cache_key(off_page_info)
    )
    assert cached_off_page is not None
    assert cached_off_page.valid is True
    assert cached_off_page.sha256 is None

    # Paginating to page 2 computes sha256 only for the 10 new on-page entries.
    sha_calls = 0
    page2 = run(str(root), "list", {"offset": 10, "limit": 10})
    assert sha_calls <= 10
    assert page2["total"] == 50
    assert [f["sha256"] for f in page2["files"]] == [
        orig_sha256(f"content-{i}".encode("utf-8")).hexdigest()
        for i in range(10, 20)
    ]


def test_list_off_page_streaming_validation_fails_fast(root, monkeypatch):
    create(root, "a_on_page.txt", "hello")
    # Multi-byte UTF-8 character ("é" = b"\xc3\xa9") split across 65536-byte chunk boundary.
    boundary_bytes = b"a" * 65535 + "é".encode("utf-8") + b"b" * 100
    (root / "b_boundary.txt").write_bytes(boundary_bytes)
    # Large off-page files with invalid UTF-8 / NUL at the beginning.
    (root / "c_bad_utf8.txt").write_bytes(b"\xff" + b"x" * (512 * 1024))
    (root / "d_nul_byte.txt").write_bytes(b"ok\x00" + b"x" * (512 * 1024))

    with workspace_files._UTF8_CACHE_LOCK:
        workspace_files._UTF8_VALIDATION_CACHE.clear()

    total_bytes_read = 0
    orig_os_read = workspace_files.os.read

    def counting_os_read(fd, n):
        nonlocal total_bytes_read
        chunk = orig_os_read(fd, n)
        total_bytes_read += len(chunk)
        return chunk

    monkeypatch.setattr(workspace_files.os, "read", counting_os_read)

    listed = run(str(root), "list", {"offset": 0, "limit": 1})
    assert listed["total"] == 2
    assert [f["name"] for f in listed["files"]] == ["a_on_page.txt"]
    # Reading all four files completely would exceed 1 MiB; streaming fail-fast
    # stops after the first 64 KiB chunk on each invalid 512 KiB file.
    assert total_bytes_read < 300 * 1024


def test_list_large_directory_above_cache_limit_does_not_thrash(root, monkeypatch):
    for index in range(50):
        create(root, f"file_{index:02d}.txt", f"data-{index}")

    monkeypatch.setattr(workspace_files, "_UTF8_CACHE_MAX_ENTRIES", 30)
    with workspace_files._UTF8_CACHE_LOCK:
        workspace_files._UTF8_VALIDATION_CACHE.clear()

    file_opens = 0
    orig_open = workspace_files.os.open

    def counting_open(path, flags, *args, **kwargs):
        nonlocal file_opens
        if kwargs.get("dir_fd") is not None:
            file_opens += 1
        return orig_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(workspace_files.os, "open", counting_open)

    first = run(str(root), "list", {"offset": 0, "limit": 20})
    assert first["total"] == 50
    assert len(first["files"]) == 20
    assert file_opens == 50

    # Second consecutive call must retain the first 30 cached entries rather than
    # thrashing and re-reading all 50 files.
    file_opens = 0
    second = run(str(root), "list", {"offset": 0, "limit": 20})
    assert second == first
    assert file_opens == 20


def test_write_actions_prepopulate_utf8_validation_cache(root, monkeypatch):
    with workspace_files._UTF8_CACHE_LOCK:
        workspace_files._UTF8_VALIDATION_CACHE.clear()

    c = create(root, "a_created.txt", "initial")
    r_init = create(root, "b_replaced.txt", "before")
    r = run(
        str(root),
        "replace",
        {
            "name": "b_replaced.txt",
            "content": "after-replace",
            "expectedSha256": r_init["sha256"],
        },
    )
    a_init = create(root, "c_appended.txt", "part1-")
    a = run(
        str(root),
        "append",
        {
            "name": "c_appended.txt",
            "content": "part2",
            "expectedSha256": a_init["sha256"],
        },
    )

    def fail_on_read(*_args, **_kwargs):
        raise AssertionError("expected cache hit without reading file")

    monkeypatch.setattr(workspace_files, "_read_existing", fail_on_read)
    monkeypatch.setattr(workspace_files, "_validate_existing_utf8", fail_on_read)

    listed = run(str(root), "list", {"offset": 0, "limit": 10})
    assert listed["total"] == 3
    by_name = {f["name"]: f for f in listed["files"]}
    assert by_name["a_created.txt"]["sha256"] == c["sha256"]
    assert by_name["a_created.txt"]["size"] == len("initial")
    assert by_name["b_replaced.txt"]["sha256"] == r["sha256"]
    assert by_name["b_replaced.txt"]["size"] == len("after-replace")
    assert by_name["c_appended.txt"]["sha256"] == a["sha256"]
    assert by_name["c_appended.txt"]["size"] == len("part1-part2")


def test_write_cache_skips_concurrent_same_size_replacement(root, monkeypatch):
    with workspace_files._UTF8_CACHE_LOCK:
        workspace_files._UTF8_VALIDATION_CACHE.clear()

    orig_fsync_root = workspace_files._fsync_root
    pending_replacement: dict[str, bytes] = {}

    def intercepting_fsync_root(root_fd):
        orig_fsync_root(root_fd)
        for target_name, replacement_bytes in list(pending_replacement.items()):
            pending_replacement.pop(target_name)
            tmp = root / f".external-{target_name}.tmp"
            tmp.write_bytes(replacement_bytes)
            os.replace(tmp, root / target_name)

    monkeypatch.setattr(workspace_files, "_fsync_root", intercepting_fsync_root)

    # 1. Concurrent same-size replacement with different valid UTF-8 after create.
    pending_replacement["a_same_size.txt"] = b"other-2"
    create(root, "a_same_size.txt", "hello-1")

    # 2. Concurrent same-size replacement with invalid UTF-8 after replace.
    init = create(root, "b_invalid_swap.txt", "before!")
    pending_replacement["b_invalid_swap.txt"] = b"\xff\xfe12345"
    run(
        str(root),
        "replace",
        {
            "name": "b_invalid_swap.txt",
            "content": "valid-2",
            "expectedSha256": init["sha256"],
        },
    )

    # 3. Concurrent same-size in-place modification of the same inode after append.
    init_append = create(root, "c_inplace.txt", "abc")

    def intercepting_inplace_fsync(root_fd):
        orig_fsync_root(root_fd)
        target = root / "c_inplace.txt"
        st = os.stat(target)
        with open(target, "r+b") as handle:
            handle.write(b"XYZ123")
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    monkeypatch.setattr(
        workspace_files, "_fsync_root", intercepting_inplace_fsync
    )
    run(
        str(root),
        "append",
        {
            "name": "c_inplace.txt",
            "content": "def",
            "expectedSha256": init_append["sha256"],
        },
    )

    listed = run(str(root), "list", {"offset": 0, "limit": 10})
    assert listed["total"] == 2
    by_name = {f["name"]: f for f in listed["files"]}
    assert set(by_name) == {"a_same_size.txt", "c_inplace.txt"}
    assert by_name["a_same_size.txt"]["sha256"] == sha("other-2")
    assert by_name["a_same_size.txt"]["size"] == len("other-2")
    assert by_name["c_inplace.txt"]["sha256"] == sha("XYZ123")
    assert by_name["c_inplace.txt"]["size"] == len("XYZ123")
