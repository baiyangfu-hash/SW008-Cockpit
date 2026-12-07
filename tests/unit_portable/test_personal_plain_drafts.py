"""A plain personal folder can keep a draft. It grants no execution authority."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.personal_workspace import register_personal_workspace


def test_unversioned_personal_folder_saves_only_a_private_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    for name in ("LOCALAPPDATA", "XDG_DATA_HOME", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "profile"))
    from PySide6.QtCore import QCoreApplication

    from auto_pm.ui.boss_qml_window import build_cockpit_bridge

    app = QCoreApplication.instance() or QCoreApplication([])
    root = tmp_path / "普通 工程"
    root.mkdir()
    (root / "drawing.txt").write_text("drawing", encoding="utf-8")
    entries = list(root.iterdir())
    state = register_personal_workspace(root)
    bridge = build_cockpit_bridge(str(root))
    project = bridge.loadSnapshot()["snapshot"]["projects"][0]["project_id"]
    result = bridge.createPlanningDraft(project, "private plain draft", "checked", "iteration")
    if any(os.path.lexists(parent / ".git") for parent in (root, *root.parents)):
        # The managed Linux runner mounts an empty .git above its temporary folders.
        assert not result["success"] and "Git" in result["message"], result
        assert not (state / ".auto-pm" / "continuity.db").exists()
        assert list(root.iterdir()) == entries
        assert bridge.shutdown()
        pytest.skip("This temporary folder has a Git ancestor; standalone folders are exercised on clean Windows.")
    assert result["success"], result
    bridge.open_studio_window()
    assert "Agent 领单" in bridge.studioInfo()["workspaceHint"]
    assert bridge.shutdown()
    assert app is not None
    assert root.is_dir() and list(root.iterdir()) == entries
    assert (state / ".auto-pm" / "continuity.db").is_file()

    store = ContinuityStore(root)
    saved = store.list_planning_drafts(project)
    assert len(saved) == 1
    draft = saved[0].draft
    assert draft.objective == "private plain draft" and draft.state.value == "PRE_AUTH"
    stage, = store.list_planning_workflow(project)
    assert stage.next_action == "LOCAL_DRAFT_ONLY" and not stage.command_help
    cli = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "auto_pm", "-w", str(root), "pm", "drafts", "--project-id", project],
        capture_output=True, encoding="utf-8", timeout=30,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert cli.returncode == 0, cli.stderr
    assert json.loads(cli.stdout)["drafts"][0]["draft"]["request_id"] == draft.request_id

    # Ordinary ledger writers and CHG allocation still use the original, governed Git root guard.
    with pytest.raises(ContinuityStoreError):
        store.initialize("2026-01-01T00:00:00Z", "test")
    with pytest.raises(ContinuityStoreError):
        store.reserve_planning_draft_change(draft.request_id, "CHG-SW-2026-001")
    assert not store.list_planning_drafts(project)[0].change_id
    assert list(root.iterdir()) == entries
