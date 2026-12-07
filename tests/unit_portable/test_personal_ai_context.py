"""GUI and CLI operatives share only their selected checkout's runtime notes."""
import json
import os

import pytest

from auto_pm.application.core.ai_handoff_service import AiHandoffService
from auto_pm.application.core.dogfood_runner import DogfoodRunner
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli import write_ai_context


@pytest.mark.parametrize("personal", [True, False])
def test_context_feedback_requests_and_reports(tmp_path, monkeypatch, personal):
    from auto_pm.ui.qml.bridges.ai_context_bridge import AiContextBridge

    workspace = tmp_path / "synthetic-project"
    workspace.mkdir()
    profile = tmp_path / "profile"
    for key in ("LOCALAPPDATA", "XDG_DATA_HOME", "HOME"):
        monkeypatch.setenv(key, str(profile))
    state = register_personal_workspace(workspace) if personal else workspace
    runtime = state / ".auto-pm"
    assert write_ai_context(str(workspace), "SW-2099-001", "synthetic-cli")
    ctx = runtime / "ai_context.json"
    assert json.loads(ctx.read_text(encoding="utf-8"))["active_project"]["name"] == "synthetic-cli"
    bridge = AiContextBridge(str(workspace))
    assert bridge.clearAiContext()["success"]
    assert not ctx.exists()
    result = bridge.writeAiContext("SW-2099-001", "synthetic-gui", "python", "", "", "", "", "", "", "workspace")
    assert result["success"] and os.path.samefile(result["file"], ctx)
    (runtime / "ai_feedback.json").write_text('{"summary": "private-feedback"}', encoding="utf-8")
    assert bridge.readAiFeedback()["feedback"]["summary"] == "private-feedback"
    service = AiHandoffService(workspace)
    service.create_request("SW-2099-001", "fullstack-engineer", "private-handoff", request_id="AI-SAMPLE-CONTEXT")
    assert (runtime / "handoffs/AI-SAMPLE-CONTEXT.json").is_file()
    assert service.failure_dir == runtime / "reports/dogfood/handoff-saga"
    path = DogfoodRunner(workspace).write_report({"private": "private-report"})
    assert path.is_relative_to(runtime / "reports/dogfood")
    if personal:
        assert list(workspace.iterdir()) == []
