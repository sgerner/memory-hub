from pathlib import Path
import runpy
import shutil


def test_review_wakes_daily_only(tmp_path):
    root = tmp_path / "scripts"
    root.mkdir()
    (tmp_path/".watch-token").write_text("fake")
    src = Path(__file__).with_name("personal_watch.py")
    shutil.copyfile(src,root/src.name)
    run = runpy.run_path(str(root/src.name))["run"]
    def call(tool,action,**args):
        return {"mail":{"accounts":[]}, "radar":{"counts":{"review":1},
                "items":[{"title":"follow up","kind":"follow_up"}]},
                "work":{"unresolved":0},"operations":{"status":"ok"}}[tool]
    run.__globals__["call"] = call
    assert run("morning",dry=True)["wakeAgent"]
    assert not run("alert",dry=True)["wakeAgent"]
    assert run("morning")["wakeAgent"]
    assert not run("afternoon")["wakeAgent"]
    assert "follow up" not in (tmp_path / ".watch-reviews").read_text()


def test_alert_overflow_is_available_next_run(tmp_path):
    root = tmp_path / "scripts"
    root.mkdir()
    (tmp_path / ".watch-token").write_text("fake")
    src = Path(__file__).with_name("personal_watch.py")
    shutil.copyfile(src, root / src.name)
    run = runpy.run_path(str(root / src.name))["run"]
    run.__globals__["call"] = lambda *args: {"accounts": ["a", "b"]}
    run.__globals__["inbox"] = lambda account: [
        (f"{account}{i}", {"seen": False, "hours_old": i, "id": f"{account}{i}"})
        for i in range(15)
    ]
    first = run("alert")["untrusted_headers"]
    second = run("alert")["untrusted_headers"]
    assert len(first) == 24
    assert len(second) == 6
    assert len({row["id"] for row in first + second}) == 30
    assert not run("alert")["wakeAgent"]
