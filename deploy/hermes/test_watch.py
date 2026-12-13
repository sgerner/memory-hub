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
