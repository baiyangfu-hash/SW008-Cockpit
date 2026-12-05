"""Drive the installed QML PIN control; all inputs are disposable synthetic values."""
from __future__ import annotations

import importlib.metadata as md
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest

from auto_pm.infrastructure.continuity_store import ContinuityStore


def _card_matches(item, mission: str) -> bool:
    if not mission:
        return True
    while item is not None:
        card = item.property("card")
        if hasattr(card, "toVariant"):
            card = card.toVariant()
        if isinstance(card, dict) and card.get("mission_id") == mission:
            return True
        item = item.parentItem()
    return False


def _click_visible(window, lookup, name: str) -> None:
    """Scroll within legal Flickable bounds, then click a freshly located on-screen control."""
    for _ in range(100):
        item = lookup()
        if item is not None and item.isVisible() and item.isEnabled():
            pos = item.mapToScene(item.boundingRect().center())
            visible = window.contentItem().boundingRect().contains(pos)
            parent = item.parentItem()
            while parent is not None:
                local = parent.mapFromScene(pos)
                if parent.clip() and not parent.boundingRect().contains(local):
                    visible = False
                if parent.metaObject().indexOfProperty("contentY") >= 0 and not 0 < local.y() < parent.height():
                    origin = float(parent.property("originY"))
                    end = origin + max(0, float(parent.property("contentHeight")) - parent.height())
                    offset = float(parent.property("contentY")) + local.y() - parent.height() / 2
                    parent.setProperty("contentY", max(origin, min(end, offset)))
                    break  # The layout and even the card delegate can change while scrolling.
                parent = parent.parentItem()
            else:
                if visible:
                    QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                                     QPoint(round(pos.x()), round(pos.y())))
                    return
        QTest.qWait(40)
    raise AssertionError(f"Could not bring enabled control {name!r} into the visible cockpit viewport")


def exercise(
    root: Path, pin: str, pid: str, action: str, mission_id: str = "", *, objective: str = "", acceptance: str = "",
    trace: Callable[[str], None] | None = None, studio_sync: Path | None = None,
) -> None:
    app = QGuiApplication(["synthetic installed Qt"])
    entry = next(e for e in md.distribution("auto-pm").entry_points if e.name == "auto-pm")
    store = ContinuityStore(root)
    errors: list[BaseException] = []

    def start() -> None:
        try:
            window, = [r for r in app.topLevelWindows() if r.isVisible()]

            def find(name, mission=""):
                def walk(item):
                    if item.objectName() == name and item.isVisible() and item.width() > 0 and _card_matches(item, mission):
                        return item
                    for c in item.childItems():
                        if (value := walk(c)) is not None:
                            return value
                    return None
                return walk(window.contentItem())

            def until(predicate, attempts=225):
                for _ in range(attempts):
                    if action == "scope-run-accept" and (alert := window.property("actionAlert")):
                        raise AssertionError(f"Installed cockpit refused the synthetic workflow: {alert}")
                    value = predicate()
                    if value:
                        return value
                    QTest.qWait(40)
                    # The Python callback owns the GUI thread here. Let the snapshot
                    # and execution workers acquire the GIL as in the normal event loop.
                    time.sleep(0.02)
                raise AssertionError(f"Timed out waiting for the GUI action: {window.property('statusMessage')}")

            def click(item, mission=""):
                name = item.objectName()
                _click_visible(window, lambda: find(name, mission), name)

            if action == "resume-studio":
                assert studio_sync is not None
                assert until(lambda: find("studioModeButton")).property("text") == "恢复营业"
                button = until(lambda: item if (item := find("studioModeButton")) and item.isEnabled() else None)
                click(button)
                field = until(lambda: find("humanProofInput"))
                field.setProperty("text", pin)
                assert field.property("displayText") != pin
                click(until(lambda: find("humanProofSubmit")))
                until(lambda: button.property("text") == "暂停营业")
                (studio_sync / "active").touch()

                def watch_stop():
                    if (studio_sync / "stop").exists():
                        window.close()
                    else:
                        QTimer.singleShot(250, watch_stop)

                QTimer.singleShot(250, watch_stop)
                return

            if action == "draft":
                # Fill the installed window, then use the same button that a user clicks.
                until(lambda: (project := find("planningProject")) and project.property("currentValue") == pid)
                kind = until(lambda: find("planningKind"))
                kind.setProperty("currentIndex", 0)
                assert kind.property("currentValue") == "iteration"
                until(lambda: find("planningObjective")).setProperty("text", objective)
                until(lambda: find("planningAcceptance")).setProperty("text", acceptance)
                click(until(lambda: find("savePlanningDraft")))
                receipt = window.property("planningDraft")
                if hasattr(receipt, "toVariant"):
                    receipt = receipt.toVariant()
                assert isinstance(receipt, dict), window.property("statusMessage")
                assert receipt["project_id"] == pid and receipt["objective"] == objective
                assert receipt["acceptance_criteria"] == [acceptance]
                request_id = receipt["request_id"]
                draft, = store.list_planning_drafts(pid)
                assert draft.draft.request_id == request_id

                def snapshot_has_saved_draft():
                    snapshot = window.property("snapshot")
                    if hasattr(snapshot, "toVariant"):
                        snapshot = snapshot.toVariant()
                    return any(row["request_id"] == request_id and row["project_id"] == pid
                               for row in snapshot.get("planning_workflow", []))

                # Observe the asynchronous read of this exact new row before checking the receipt.
                until(snapshot_has_saved_draft)
                assert "已保存" in window.property("statusMessage")
                assert "已保存" in until(lambda: find("cockpitStatusMessage")).property("text")
                assert request_id in until(lambda: find("planningDraftReceipt")).property("text")
                click(until(lambda: find("copyPlanningHandoff")))
                handoff = app.clipboard().text()
                assert request_id in handoff
                argv = json.loads(handoff.splitlines()[-1])
                assert argv[-4:] == ["pm", "orient", pid, "--json"]
                assert Path(argv[argv.index("--workspace") + 1]).resolve() == root.resolve()
                assert Path(argv[argv.index("--control-root") + 1]).resolve() == root.resolve()
                print("GUI_ORIENT_ARGV=" + json.dumps(argv, ensure_ascii=False), flush=True)
                assert window.close()
                return

            def submit_proof(step: str, mission: str) -> None:
                name = "approveScopeButton" if step == "scope" else "acceptMissionButton"
                click(until(lambda: button if (button := find(name, mission)) and button.isEnabled() else None), mission)
                field = until(lambda: find("humanProofInput"))
                assert field.property("displayText") == ""
                assert not until(lambda: find("humanProofSubmit")).isEnabled()
                field.setProperty("text", pin)
                assert field.property("displayText") != pin
                QTest.keyClick(window, Qt.Key.Key_Escape)
                until(lambda: not find("humanProofInput"))
                if step == "scope":
                    assert store.list_pending_planning_scope_cards(pid)
                else:
                    assert store.get_mission(mission).state.value == "ACCEPTANCE_PENDING"
                click(until(lambda: button if (button := find(name, mission)) and button.isEnabled() else None), mission)
                field = until(lambda: find("humanProofInput"))
                assert field.property("text") == ""
                field.setProperty("text", pin)
                click(until(lambda: find("humanProofSubmit")))
                until(lambda: not find("humanProofInput"))
                assert field.property("text") == ""
                if step == "scope":
                    until(lambda: not store.list_pending_planning_scope_cards(pid))
                else:
                    until(lambda: store.get_mission(mission).state.value == "CLOSED")

            if action == "scope-run-accept":
                assert trace is not None
                submit_proof("scope", "")
                mission, = store.list_missions(pid)
                assert not store.list_runs(mission.root_work_id, include_terminal=True)
                trace("GUI scope accepted; zero runs before the explicit start")
                start_button = until(lambda: button if (button := find("startMissionButton"))
                                     and button.isVisible() and button.isEnabled() else None)
                click(start_button)

                def ready_for_acceptance():
                    missions = store.list_missions(pid)
                    if len(missions) == 1 and missions[0].state.value == "ACCEPTANCE_PENDING":
                        return missions[0]
                    return None

                # The explicit start starts the isolated process and verifies it. Only
                # observe the ledger while waiting; the harness cannot advance the Mission.
                ready = until(ready_for_acceptance, attempts=9000)
                trace("native verification reached final review")
                submit_proof("accept", ready.mission_id)
                trace("GUI submitted final proof and observed the closed Mission")
            else:
                submit_proof(action, mission_id)
            assert pin not in str(window.property("snapshot"))
            assert window.close()
        except BaseException as exc:
            errors.append(exc)
            app.quit()

    QTimer.singleShot(1200, start)
    entry.load().main(args=["-w", str(root), "gui"], standalone_mode=False)
    if errors:
        raise errors[0]


if __name__ == "__main__":
    # A fresh process owns this first window; the final acceptance opens a new GUI.
    if sys.argv[1] == "--resume-studio":
        _, root_arg, pid_arg, sync_dir = sys.argv[1:]
        exercise(Path(root_arg), sys.stdin.readline().rstrip("\n"), pid_arg, "resume-studio",
                 studio_sync=Path(sync_dir))
    else:
        root_arg, pid_arg, objective_arg, acceptance_arg = sys.argv[1:]
        exercise(Path(root_arg), "", pid_arg, "draft", objective=objective_arg, acceptance=acceptance_arg)
        print("GUI_DRAFT_SAVED")
