"""Check standalone Mission admission and exact-ID reads in the installed synthetic journey."""

import json
import subprocess
from pathlib import Path

from auto_pm.ui.agent_handoff import installed_cli_argv


def invoke(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*installed_cli_argv(str(root), str(root)), *args], cwd=root, capture_output=True,
        text=True, encoding="utf-8", timeout=45,
    )


def read_json(root: Path, *args: str) -> dict:
    result = invoke(root, *args)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def check_unapproved(root: Path, project_id: str, request_id: str) -> list[dict]:
    query = ("pm", "orient", project_id, "--json")
    before = read_json(root, *query)
    pending, = before["planning_workflow"]
    assert pending["request_id"] == request_id and pending["next_action"] == "AWAIT_HUMAN_SCOPE_REVIEW"
    result = invoke(
        root, "continuity", "mission", "create", "--pid", project_id, "--mission-id", "MSN-STANDALONE-TEST",
        "--title", "Synthetic standalone draft", "--objective", "Inspect the synthetic sample",
        "--acceptance", "Sample is readable", "--authority-json", "{}", "--created-by", "synthetic-test",
        "--idempotency-key", "synthetic-standalone-no-authority",
    )
    assert result.returncode != 0
    assert "change_id" in result.stderr and "decision_id" in result.stderr, result.stderr
    after = read_json(root, *query)
    assert after["planning_workflow"] == before["planning_workflow"]
    assert not after["mission_candidates"] and not after["mission"] and not after["work"] and not after["run"]
    return [{"feature": "mission.direct-create-missing-authority", "result": "PASS",
             "evidence": "Cannot create a Mission from an empty authority envelope. The original scope remains pending.",
             "cli_paths": [["continuity", "mission", "create"]]}]


def check_existing(root: Path, project_id: str, mission_id: str, work_id: str, run_id: str) -> list[dict]:
    mission = read_json(root, "continuity", "mission", "show", "--mission-id", mission_id)
    assert (mission["mission_id"], mission["subject_project_id"], mission["root_work_id"], mission["state"]) == (
        mission_id, project_id, work_id, "CLOSED",
    )
    history = read_json(root, "pm", "orient", project_id, "--work-id", work_id, "--run-id", run_id, "--json")
    assert history["work"]["work_id"] == work_id and history["work"]["subject_project_id"] == project_id
    assert (history["run"]["run_id"], history["run"]["work_id"], history["run"]["state"]) == (run_id, work_id, "SUCCEEDED")
    assert history["checkpoint"]["run_id"] == run_id and history["lease"] is None
    return [
        {"feature": "mission.show-closed", "result": "PASS", "evidence": mission_id,
         "cli_paths": [["continuity", "mission", "show"]]},
        {"feature": "mission.read-historical-work-run", "result": "PASS", "evidence": f"{work_id} / {run_id}",
         "cli_paths": [["pm", "orient"]]},
    ]
