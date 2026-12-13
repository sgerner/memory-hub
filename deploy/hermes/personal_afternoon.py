import sys, pathlib, json

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from personal_watch import run

print(json.dumps(run("afternoon")))
