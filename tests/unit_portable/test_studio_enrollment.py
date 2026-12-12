"""Recovery guidance using synthetic registry data, never interactive approval."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_m1_studio_cli import make_project

from auto_pm.application.core.approval_proof_service import (
    REGISTRY_RELATIVE_PATH,
    ApprovalProofService,
    ApproverKey,
    registry_text,
)
from auto_pm.application.core.studio_state_service import attach_window, pause_on_close, studio_mode
from auto_pm.infrastructure.personal_workspace import runtime_data_root
from auto_pm.infrastructure.studio_window import StudioWindowSession
from auto_pm.ui import studio_enrollment as guide

ONE = ApproverKey("Synthetic A", "ab" * 16, "cd" * 32, 1024, 8, 1, "")
TWO = ApproverKey("Synthetic B", "12" * 16, "34" * 32, 1024, 8, 1, "")


@pytest.fixture
def project(tmp_path, monkeypatch, request):
    home = tmp_path / "profile"
    home.mkdir()
    for key in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
    ):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    isolate_mounts(tmp_path, monkeypatch)
    if getattr(request, "param", "") == "unborn":
        from auto_pm.application.core.workspace_context_service import WorkspaceContextService
        from auto_pm.infrastructure.personal_workspace import register_personal_workspace

        root = tmp_path / "new studio"
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        register_personal_workspace(root)
        (pid,) = WorkspaceContextService(str(root)).registered_project_ids()
        return root, pid
    return make_project(tmp_path, "original & space")


def isolate_mounts(tmp_path, monkeypatch):
    # As in test_agent_onboard, exclude only empty sandbox guard mounts.
    guards = {
        p / ".git"
        for p in tmp_path.parents
        if (p / ".git").is_dir() and not any((p / ".git").iterdir())
    }
    if guards:
        exists = Path.exists

        def isolated(path, **kw):
            if path in guards:
                return False
            return exists(path, **kw)

        monkeypatch.setattr(Path, "exists", isolated)


def snapshot(folder):
    return {
        p.relative_to(folder): hashlib.sha256(p.read_bytes()).digest()
        for p in folder.rglob("*")
        if p.is_file()
    }


def fixture_head(root):
    git = [
        "git",
        "-C",
        str(root),
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
    ]
    subprocess.run([*git, "add", "--", REGISTRY_RELATIVE_PATH], check=True)
    subprocess.run([*git, "commit", "-qm", "Synthetic policy"], check=True)


def test_registry(project):
    root, _ = project
    service = ApprovalProofService(root)

    def check(kind, owner=None):
        before = snapshot(root)
        state = guide._registry(root)
        assert snapshot(root) == before
        assert state["kind"] == kind
        assert state["canEnroll"] == (kind == "first")
        assert state["ready"] == (kind in ("ready", "changed"))
        for key in (ONE, TWO):
            assert key.salt not in str(state) and key.verifier not in str(state)
        if owner:
            assert owner.approver in state["message"] and owner.key_id in state["message"]

    check("first")
    path = service.write_working_keys([ONE])
    check("pending", ONE)
    path.write_text("broken")
    check("damaged")
    path.write_text(json.dumps(dict(json.loads(registry_text([ONE])), studio_owner_key_id=None)))
    check("ambiguous")
    path.write_text(registry_text([ONE]))
    fixture_head(root)
    check("ready", ONE)
    service.write_working_keys([TWO])
    check("changed", ONE)
    service.write_working_keys([ONE, TWO])
    fixture_head(root)
    check("ambiguous")
    path.write_text(json.dumps(dict(json.loads(path.read_bytes()), studio_owner_key_id=TWO.key_id)))
    fixture_head(root)
    check("ready", TWO)
    path.write_text("broken")
    check("changed", TWO)
    fixture_head(root)
    check("damaged")
    path.unlink()
    fixture_head(root)
    check("blocked")


def test_args_and_agent(project, monkeypatch):
    root, _ = project
    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    before = snapshot(root.parent)
    assert guide.enrollment_argv(root, "  A & B  ")[-9:] == [
        "--workspace",
        str(root),
        "--control-root",
        str(root),
        "pm",
        "approver-pin",
        "init",
        "--approver",
        "A & B",
    ]
    for name in ("", "--force", "a\nb"):
        with pytest.raises(ValueError):
            guide.enrollment_argv(root, name)
    with pytest.raises(RuntimeError, match="Agent"):
        guide.open_enrollment(root, "A")
    assert snapshot(root.parent) == before
    assert guide.enrollment_status(root.parent / "profile", "x")["kind"] == "folder"


def test_bundle_arguments(project, monkeypatch):
    from auto_pm.ui import agent_handoff

    root, _ = project
    bundle = root.parent / "example install"
    runtime = bundle / "runtime"
    runtime.mkdir(parents=True)
    (runtime / "python312._pth").touch()
    (bundle / "trial_cli.py").touch()
    monkeypatch.setattr(
        agent_handoff,
        "sys",
        SimpleNamespace(executable=str(runtime / "pythonw.exe"), platform="win32"),
    )
    assert guide.enrollment_argv(root, "A & B") == [
        str(runtime / "python.exe"),
        "-I",
        "-B",
        "-X",
        "utf8",
        str(bundle / "trial_cli.py"),
        "--workspace",
        str(root),
        "--control-root",
        str(root),
        "pm",
        "approver-pin",
        "init",
        "--approver",
        "A & B",
    ]


@pytest.mark.parametrize("project", ["normal", "unborn"], indirect=True)
def test_window(project):
    # Do not reuse a QCoreApplication left behind by headless bridge tests.
    root, pid = project
    script = """
import sys
from pathlib import Path
sys.path[:0] = sys.argv[1:3]
from test_studio_enrollment import isolate_mounts, exercise_window
from pytest import MonkeyPatch
root=Path(sys.argv[3])
with MonkeyPatch.context() as mp:
    isolate_mounts(root.parent, mp)
    exercise_window((root,sys.argv[4]),mp)
"""
    here = Path(__file__).resolve()
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            script,
            str(here.parent),
            str(here.parents[2]),
            str(root),
            pid,
        ],
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software"),
        check=True,
        timeout=60,
    )


def exercise_window(project, monkeypatch):
    from PySide6.QtCore import QObject
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from auto_pm.ui.boss_qml_window import shutdown_cockpit
    from auto_pm.ui.personal_cockpit import PersonalCockpit

    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    root, pid = project
    token = StudioWindowSession(runtime_data_root(root))
    attach_window(root, token.token)
    pause_on_close(root, token.token)
    token.close()
    app = QApplication.instance() or QApplication([])
    session = PersonalCockpit(root.parent / "unused", lambda: None)
    session.open_folder(root, restore=True)
    (window,) = session.engine.rootObjects()
    bridge = session.bridge

    def obj(name):
        item = window.findChild(QObject, name)
        assert item is not None, name
        return item

    def click(name):
        item = obj(name)
        assert item.property("visible") and item.property("enabled"), name
        item.clicked.emit()
        app.processEvents()

    try:
        for _ in range(150):
            QTest.qWait(30)
            if window.property("currentProjectId") == pid and not bridge.pending_tasks():
                break
        bridge.stopSnapshotRefresh()
        assert window.property("currentProjectId") == pid
        assert bridge.studioEnrollment("wrong")["kind"] == "blocked"
        assert bridge.studioEnrollment(pid)["kind"] == "first", bridge.studioEnrollment(pid)
        before = snapshot(root.parent)
        dialog = obj("studioEnrollmentDialog")
        proof = obj("humanProofDialog")
        click("studioModeButton")
        assert dialog.property("visible") and not proof.property("visible")
        obj("studioEnrollmentName").setProperty("text", "A")
        click("studioEnrollmentOpen")
        assert guide.MANUAL in dialog.property("notice")
        click("studioEnrollmentInstructions")
        assert dialog.property("instructions")
        click("studioEnrollmentRefresh")
        click("studioEnrollmentClose")
        assert not dialog.property("visible")
        assert snapshot(root.parent) == before
        click("studioModeButton")
        service = ApprovalProofService(root)
        path = service.write_working_keys([ONE])
        before = snapshot(root.parent)
        assert "待本人提交" in bridge.startStudioEnrollment(pid, "A")
        click("studioEnrollmentRefresh")
        assert not obj("studioEnrollmentOpen").property("visible")
        assert ONE.key_id in obj("studioEnrollmentState").property("text")
        assert obj("studioEnrollmentInstructions").property("visible")
        assert not obj("studioEnrollmentResume").property("visible")
        assert snapshot(root.parent) == before
        git = ["git", "-C", str(root)]
        stage = [*git, "add", "--", REGISTRY_RELATIVE_PATH]
        subprocess.run(stage, check=True)
        before = snapshot(root.parent)
        click("studioEnrollmentRefresh")
        assert "待本人提交" in obj("studioEnrollmentState").property("text")
        click("studioEnrollmentInstructions")
        assert dialog.property("instructions") and not proof.property("visible")
        assert snapshot(root.parent) == before
        service.write_working_keys([TWO])
        before = snapshot(root.parent)
        click("studioEnrollmentRefresh")
        message = obj("studioEnrollmentState").property("text")
        assert "暂存登记" in message and "待本人提交" not in message
        assert TWO.key_id not in message and TWO.verifier not in message
        for suffix in ("Open", "Instructions", "Resume"):
            assert not obj("studioEnrollment" + suffix).property("visible")
        assert snapshot(root.parent) == before
        service.write_working_keys([ONE])
        fixture_head(root)
        before = snapshot(root.parent)
        click("studioEnrollmentRefresh")
        assert not proof.property("visible")
        click("studioEnrollmentResume")
        assert proof.property("visible") and not dialog.property("visible")
        proof.reject()
        click("studioModeButton")
        assert proof.property("visible") and not dialog.property("visible")
        proof.reject()
        assert studio_mode(root) == "PAUSED" and path.exists()
        assert snapshot(root.parent) == before
        service.write_working_keys([TWO])
        subprocess.run(stage, check=True)
        service.write_working_keys([ONE])
        before = snapshot(root.parent)
        click("studioModeButton")
        assert proof.property("visible") and not dialog.property("visible")
        warning = obj("studioEnrollmentWarning")
        assert warning.property("visible")
        message = warning.property("text")
        assert "暂存登记" in message and ONE.key_id in message and TWO.key_id not in message
        assert ONE.verifier not in message and TWO.verifier not in message
        proof.reject()
        assert snapshot(root.parent) == before
    finally:
        window.close()
        shutdown_cockpit(session.engine, bridge)


def test_linked_and_repair(project, monkeypatch):
    root, pid = project
    linked = root.parent / "linked"
    subprocess.run(
        ["git", "-C", str(root), "worktree", "add", "--detach", "-q", str(linked), "HEAD"],
        check=True,
    )
    before = snapshot(root.parent)
    assert guide.enrollment_status(linked, pid)["kind"] == "blocked"
    monkeypatch.setattr(
        guide, "studio_operating_status", lambda _: dict(maintenance=True, next_action="维修复核")
    )
    assert guide.enrollment_status(root, pid)["kind"] == "repair"
    assert before == snapshot(root.parent)


def test_staged_only_and_enclosing(project):
    root, _ = project
    service = ApprovalProofService(root)
    path = service.write_working_keys([ONE])
    subprocess.run(["git", "-C", str(root), "add", "--", REGISTRY_RELATIVE_PATH], check=True)
    path.unlink()
    assert guide._registry(root)["kind"] == "blocked"
    path = service.write_working_keys([ONE])
    fixture_head(root)
    nested = root / "nested"
    subprocess.run(["git", "init", "-q", str(nested)], check=True)
    assert guide._registry(nested)["kind"] == "blocked"


@pytest.mark.parametrize("project", ["unborn"], indirect=True)
def test_broken_reference(project):
    root, _ = project
    service = ApprovalProofService(root)
    service.write_working_keys([ONE])
    ref = subprocess.check_output(
        ["git", "-C", str(root), "symbolic-ref", "HEAD"], text=True
    ).strip()
    (root / ".git" / ref).write_text("f" * 40 + "\n")
    before = snapshot(root.parent)
    result = guide._registry(root)
    assert not result["canEnroll"] and not result["ready"] and result["kind"] == "damaged"
    assert snapshot(root.parent) == before


def test_conflicted_index(project):
    root, _ = project
    git = ["git", "-C", str(root)]
    path = ApprovalProofService(root).write_working_keys([ONE])
    oid = subprocess.check_output([*git, "hash-object", "-w", str(path)], text=True).strip()
    subprocess.run(
        [*git, "update-index", "--index-info"],
        input="".join(f"100644 {oid} {stage}\t{REGISTRY_RELATIVE_PATH}\n" for stage in (2, 3)),
        text=True,
        check=True,
    )
    before = snapshot(root.parent)
    result = guide._registry(root)
    assert result["kind"] == "blocked" and "暂存登记" in result["message"]
    assert not result["canEnroll"] and not result["ready"]
    assert snapshot(root.parent) == before
