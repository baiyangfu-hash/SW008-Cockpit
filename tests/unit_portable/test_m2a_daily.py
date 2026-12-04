"""Drive the actual daily Qt intake against a disposable project, an installed CLI contract and test owner."""

import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path


def test_daily_window_proposes_confirms_and_prefills_same_item(tmp_path):
    import auto_pm

    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software")
    result = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(Path(__file__).resolve()),
         str(Path(auto_pm.__file__).resolve().parent.parent), str(tmp_path)],
        cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=75,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "M2a Qt intake verified" in result.stdout


def run_gui(base):
    from PySide6.QtCore import QPoint, Qt, QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtTest import QTest

    from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
    from auto_pm.application.core.daily_triage_service import DailyTriageService
    from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
    from auto_pm.application.core.personal_project import REGISTRY
    from auto_pm.application.core.workspace_context_service import WorkspaceContextService
    from auto_pm.infrastructure.continuity_store import ContinuityStore
    from auto_pm.infrastructure.personal_workspace import register_personal_workspace
    from auto_pm.ui import boss_qml_window

    for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        os.environ.pop(marker, None)
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        os.environ[key] = str(base / "personal")
    root = base / "two-project studio"
    pids = ["SW-2099-750", "SW-2099-751"]
    for pid in pids:
        project = root / pid
        project.mkdir(parents=True)
        (project / "notes.txt").write_text(pid, encoding="utf-8")
        (project / ".copier-answers.yml").write_text(json.dumps({
            "project_id": pid, "project_name": pid, "stack": "python", "business_line": "SW",
        }), encoding="utf-8")
    registry = root / REGISTRY
    registry.parent.mkdir()
    registry.write_text(json.dumps({"schema_version": "workspace-registry.v1", "projects": [
        {"project_id": p, "project_root": p, "development_root": p} for p in pids
    ]}), encoding="utf-8")
    specs = root / "00_Obsidian_Base全局规范文件仓库"
    specs.mkdir()
    (specs / "sample.md").write_text("# Synthetic project standard", encoding="utf-8")
    (specs / "spec_registry.json").write_text(json.dumps({"specs": {"TEST-001": {
        "domain": "python", "lifecycle": "stable", "version": "1.0.0",
        "canonical_path": specs.name + "/sample.md",
    }}}), encoding="utf-8")

    def git(*args):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        *args], check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    pin = secrets.token_urlsafe(32)
    ApprovalProofService(root).write_working_keys([make_key("Synthetic owner", pin, n=1024)])
    git("add", ".")
    git("commit", "-qm", "Synthetic daily intake")
    register_personal_workspace(root)
    assert set(WorkspaceContextService(str(root)).registered_project_ids()) == set(pids)
    app = QGuiApplication([])
    engine = QQmlApplicationEngine()
    bridge = boss_qml_window.build_cockpit_bridge(str(root))
    engine.rootContext().setContextProperty("pmCockpitBridge", bridge)
    qml = Path(boss_qml_window.__file__).parent / "qml" / "boss_main.qml"
    engine.load(QUrl.fromLocalFile(str(qml)))
    window, = engine.rootObjects()
    bridge.open_studio_window()

    def find(name):
        def visit(item):
            if item.objectName() == name and item.isVisible() and item.width() > 0:
                return item
            for child in item.childItems():
                found = visit(child)
                if found is not None:
                    return found
            return None
        return visit(window.contentItem())

    def wait(probe):
        end = time.monotonic() + 8
        while time.monotonic() < end:
            value = probe()
            if value:
                return value
            QTest.qWait(25)
            time.sleep(0.01)
        receipt = find("dailyReceipt")
        raise AssertionError((probe, receipt and receipt.property("text"), window.property("actionAlert")))

    def click(name):
        # The Repeater can materialise a new control a frame before its containing
        # layouts and the modal overlay finish changing geometry.
        QTest.qWait(125)
        control = wait(lambda: c if (c := find(name)) and c.isEnabled() else None)
        point = control.mapToScene(control.boundingRect().center())
        if point.y() > window.height() - 12 or point.y() < 60:
            ancestor = control.parentItem()
            while ancestor and ancestor.metaObject().indexOfProperty("contentY") < 0:
                ancestor = ancestor.parentItem()
            if ancestor:
                ancestor.setProperty("contentY", max(0, ancestor.property("contentY") + point.y() - window.height()/2))
                QTest.qWait(40)
                point = control.mapToScene(control.boundingRect().center())
        assert 0 <= point.y() < window.height(), (name, point, window.height())
        QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(round(point.x()), round(point.y())))

    service = DailyTriageService(root)
    store = ContinuityStore(root)
    try:
        project = wait(lambda: f if (f := find("planningProject")) and f.property("count") == 2 else None)
        project.forceActiveFocus()
        QTest.keyClick(window, Qt.Key.Key_Down)
        QTest.keyClick(window, Qt.Key.Key_Return)
        pid = pids[1]
        wait(lambda: project.property("currentValue") == pid)
        original = "Improve the description of the synthetic sample."
        wait(lambda: find("planningObjective")).setProperty("text", original)
        wait(lambda: find("planningAcceptance")).setProperty("text", "The saved description is clear.")
        click("dailyOptions")
        wait(lambda: find("dailyFiles")).setProperty("text", "notes.txt")
        click("submitDailyNote")
        summary = wait(lambda: find("dailyItemSummary"))
        assert original in summary.property("text")
        proposed, = service.queue(pid)["items"]
        assert proposed["status"] == "PROPOSED"
        assert service.queue(pids[0])["items"] == []
        assert project.property("currentValue") == pid

        click("confirmDailyItem")
        field = wait(lambda: find("humanProofInput"))
        field.setProperty("text", "synthetic-wrong-proof")
        click("humanProofSubmit")
        wait(lambda: not find("humanProofInput"))
        assert service.queue(pid)["items"][0]["status"] == "PROPOSED"
        click("confirmDailyItem")
        field = wait(lambda: find("humanProofInput"))
        assert not field.property("text")
        field.setProperty("text", pin)
        assert field.property("displayText") != pin
        click("humanProofSubmit")
        click("copyDailyScope")
        scope = json.loads(app.clipboard().text())
        assert (scope["request_id"], scope["ticket_hash"], scope["original_words"]) == (
            proposed["request_id"], proposed["ticket_hash"], original,
        )
        assert scope["scope"] == scope["declared"] == [pid + "/notes.txt"]
        assert scope["acceptance_criteria"] == ["The saved description is clear."] and scope["missing"]
        assert scope["track"] in ("Quick", "Full") and scope["handoff"]["argv_prefix"]
        assert pin not in json.dumps(scope)
        assert service.queue(pid)["items"][0]["status"] == "CONFIRMED"
        click("editDailyScope")
        assert wait(lambda: find("dailyScopeCriteria")).property("text") == scope["acceptance_criteria"][0]
        assert find("dailyScopePaths").property("text") == pid + "/notes.txt"
        find("dailyScopeSafety").setProperty("currentIndex", 0)
        find("dailyScopeCheck0").setProperty("text", "python -V")
        find("dailyScopeRisks").setProperty("text", "A stale copy could show the old description.")
        find("dailyScopeRollback").setProperty("text", "Restore notes.txt from the saved revision.")
        find("dailyScopeNonGoals").setProperty("text", "Leave the neighbouring project unchanged.")
        click("submitDailyScope")
        wait(lambda: "已送审" in (find("dailyReceipt").property("text") if find("dailyReceipt") else ""))
        pending, = store.list_pending_planning_scope_cards(pid)
        assert pending.card.request_id == scope["request_id"]
        assert pending.card.scope_paths == (pid + "/notes.txt",)
        assert pending.card.execution_grant.plan_checklist.original_request == original
        assert service.queue(pid)["items"][0]["status"] == "PLANNED"
        assert store.list_missions(pid) == ()
    finally:
        window.close()
        assert boss_qml_window.shutdown_cockpit(engine, bridge)
    print("M2a Qt intake verified")


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    run_gui(Path(sys.argv[2]))
