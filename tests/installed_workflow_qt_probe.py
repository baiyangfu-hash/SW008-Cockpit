"""Drive the installed QML PIN control; all inputs are disposable synthetic values."""
from __future__ import annotations

import importlib.metadata as md
import sys
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest

from auto_pm.infrastructure.continuity_store import ContinuityStore


def exercise(
    root: Path, pin: str, pid: str, action: str, mission_id: str = "", *, objective: str = "", acceptance: str = "",
) -> None:
    app = QGuiApplication(["synthetic installed Qt"])
    entry = next(e for e in md.distribution("auto-pm").entry_points if e.name == "auto-pm")
    store = ContinuityStore(root)
    errors: list[BaseException] = []

    def start() -> None:
        try:
            window, = [r for r in app.topLevelWindows() if r.isVisible()]

            def find(name):
                def walk(item):
                    if item.objectName() == name and item.isVisible() and item.width() > 0:
                        return item
                    for c in item.childItems():
                        if (value := walk(c)) is not None:
                            return value
                    return None
                return walk(window.contentItem())

            def until(predicate):
                for _ in range(225):
                    value = predicate()
                    if value:
                        return value
                    QTest.qWait(40)
                raise AssertionError("Timed out while waiting for the GUI proof action")

            def click(item):
                assert item.isEnabled()
                pos = item.mapToScene(item.boundingRect().center())
                if not 0 < pos.y() < window.height():
                    flick = item.parentItem()
                    while flick and flick.metaObject().indexOfProperty("contentY") < 0:
                        flick = flick.parentItem()
                    assert flick is not None
                    flick.setProperty("contentY", max(0, flick.property("contentY") + pos.y() - window.height()/2))
                    QTest.qWait(120)
                    pos = item.mapToScene(item.boundingRect().center())
                assert 0 < pos.y() < window.height()
                QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                                 QPoint(round(pos.x()), round(pos.y())))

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
                assert "已保存" in window.property("statusMessage")
                assert window.close()
                return

            name = "approveScopeButton" if action == "scope" else "acceptMissionButton"
            click(until(lambda: find(name)))
            field = until(lambda: find("humanProofInput"))
            assert field.property("displayText") == ""
            assert not until(lambda: find("humanProofSubmit")).isEnabled()
            field.setProperty("text", pin)
            assert field.property("displayText") != pin
            QTest.keyClick(window, Qt.Key.Key_Escape)
            until(lambda: not find("humanProofInput"))
            if action == "scope":
                assert store.list_pending_planning_scope_cards(pid)
            else:
                assert store.get_mission(mission_id).state.value == "ACCEPTANCE_PENDING"
            click(until(lambda: find(name)))
            field = until(lambda: find("humanProofInput"))
            assert field.property("text") == ""
            field.setProperty("text", pin)
            click(until(lambda: find("humanProofSubmit")))
            until(lambda: not find("humanProofInput"))
            assert field.property("text") == ""
            if action == "scope":
                until(lambda: not store.list_pending_planning_scope_cards(pid))
            else:
                until(lambda: store.get_mission(mission_id).state.value in {"ACCEPTED","CLOSED"})
                until(lambda: store.get_mission(mission_id).state.value == "CLOSED")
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
    root_arg, pid_arg, objective_arg, acceptance_arg = sys.argv[1:]
    exercise(Path(root_arg), "", pid_arg, "draft", objective=objective_arg, acceptance=acceptance_arg)
    print("GUI_DRAFT_SAVED")
