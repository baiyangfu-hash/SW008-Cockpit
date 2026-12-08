"""Prepare or observe the release's synthetic parked order; publish IDs only."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from windows_cross_version import instrument

phase, interpreter, scratch = sys.argv[1:]
root = Path(scratch)
root.mkdir(exist_ok=True)
state_file = root / "readback-input.json"
os.environ.update(QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software",
                  GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
if phase == "online":
    assert not state_file.exists()
    profile = root / "profile"
    profile.mkdir()
    payload = {"base": str(root), "profile": str(profile), "old_version": "1.3.4"}
    seeded = instrument(interpreter, "seed", payload)
    # Keep only readback arguments. Neither the synthetic PIN nor the ledger is an artifact.
    payload.update(seeded["ids"], root=seeded["root"], other=seeded["other"])
    state_file.write_text(json.dumps(payload), encoding="utf-8")
else:
    payload = json.loads(state_file.read_text(encoding="utf-8"))
state = instrument(interpreter, "read", payload)
assert state["mission_state"] == "PARKED" and state["latest_checkpoint"] == payload["park_checkpoint"]
print(json.dumps({key: payload[key] for key in ("project", "request", "mission", "work", "run", "park_checkpoint")}))
