"""Regression tests for the professional editor using disposable synthetic CSVs."""

import csv
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import auto_pm
from auto_pm.ui.qml.bridges.delivery_bridge import DeliveryBridge
from auto_pm.ui.qml.models.var_table_model import VarTableModel

HEADER = '"code",station,signal_type,address,tag,signal_name,device,comment\r\n'
ROW = '"001",SIM,DI,I0.0,First,第一项,Dev,"多行\n注释"\r\n'
OTHER = '"002",SIM,DO,Q0.1,Second,第二项,Dev,"保留引用"'


def make_project(root, pid, content):
    project = root / f"{pid}_Audit"
    file = project / "02_PLC程序" / "工程资产" / "io_points.csv"
    file.parent.mkdir(parents=True)
    (project / ".copier-answers.yml").write_text(
        json.dumps(
            {"project_id": pid, "project_name": "Audit", "stack": "plc", "business_line": "DJ"}
        ),
        encoding="utf-8",
    )
    file.write_bytes(content)
    return project, file


def test_write_requires_successful_read_and_same_source_version(tmp_path):
    first, a = make_project(tmp_path, "A", (HEADER + ROW + OTHER).encode("utf-8-sig"))
    second, b = make_project(tmp_path, "B", (HEADER + OTHER).encode("gbk"))
    projects = {k: SimpleNamespace(path=p) for k, p in [("A", first), ("B", second)]}
    facade = SimpleNamespace(
        has_project_service=True, _project_service=SimpleNamespace(get_project=projects.get)
    )
    bridge = DeliveryBridge(facade)
    model = VarTableModel()
    original_a, original_b = a.read_bytes(), b.read_bytes()
    assert not bridge.saveVarTable("A", model)
    assert a.read_bytes() == original_a
    assert bridge.loadVarTable("A", model)
    assert model.rowCountQml() == 2
    assert bridge.saveVarTable("A", model)
    assert a.read_bytes() == original_a
    assert model.setCell(0, 4, "Updated")
    assert not bridge.saveVarTable("B", model)
    assert b.read_bytes() == original_b
    assert bridge.saveVarTable("A", model)
    result = a.read_bytes().decode("utf-8-sig")
    assert result.startswith(HEADER) and result.endswith(OTHER)
    rows = list(csv.DictReader(io.StringIO(result, newline="")))
    assert rows[0]["tag"] == "Updated" and rows[0]["code"] == "001"
    assert rows[0]["comment"] == "多行\n注释"
    assert rows[1]["tag"] == "Second"
    assert bridge.loadVarTable("B", model)
    assert model.setCell(0, 4, "updated-B")
    assert bridge.saveVarTable("B", model)
    assert "第二项" in b.read_bytes().decode("gbk")
    changed_by_peer = (HEADER + ROW + OTHER).encode("gbk")
    b.write_bytes(changed_by_peer)
    assert model.setCell(0, 4, "Stale")
    assert not bridge.saveVarTable("B", model)
    assert b.read_bytes() == changed_by_peer
    model.setEntries([{"tag": "demo"}])
    assert not bridge.saveVarTable("B", model)
    assert b.read_bytes() == changed_by_peer
    bad = (HEADER + ROW + "3,,DO,Q0.3,,Broken,device,note\r\n").encode("utf-8-sig")
    a.write_bytes(bad)
    assert not bridge.loadVarTable("A", model)
    assert model.rowCountQml() == 0
    assert not bridge.saveVarTable("A", model)
    assert a.read_bytes() == bad
    a.unlink()
    assert not bridge.loadVarTable("A", model)
    assert not bridge.saveVarTable("A", model)
    assert not a.exists()


def test_competing_editor_and_write_failure_leave_original(tmp_path, monkeypatch):
    from PySide6.QtCore import QLockFile, QSaveFile

    from auto_pm.ui.qml.bridges import delivery_bridge

    content = (HEADER + ROW).encode("utf-16")
    project, path = make_project(tmp_path, "A", content)
    service = SimpleNamespace(get_project=lambda pid: SimpleNamespace(path=project))
    bridge = DeliveryBridge(SimpleNamespace(_project_service=service))
    first, second = VarTableModel(), VarTableModel()
    assert bridge.loadVarTable("A", first) and bridge.loadVarTable("A", second)
    assert first.setCell(0, 4, "Alpha") and second.setCell(0, 4, "Beta")
    lock = QLockFile(str(path) + ".lock")
    assert lock.tryLock(0)
    try:
        assert not bridge.saveVarTable("A", first)
        assert path.read_bytes() == content
    finally:
        lock.unlock()

    class InterruptedSave(QSaveFile):
        def commit(self):
            self.cancelWriting()
            return False

    with monkeypatch.context() as patched:
        patched.setattr(delivery_bridge, "QSaveFile", InterruptedSave)
        assert not bridge.saveVarTable("A", first)
        assert path.read_bytes() == content
        assert first.dirty
    assert bridge.saveVarTable("A", first)
    written = path.read_bytes()
    assert list(csv.DictReader(io.StringIO(written.decode("utf-16"))))[0]["tag"] == "Alpha"
    assert not bridge.saveVarTable("A", second)
    assert second.dirty and path.read_bytes() == written
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_window_save_preserves_project_and_demo_is_isolated(tmp_path):
    import subprocess
    import sys

    # Keep the Qt event loop, settings and application teardown isolated from other tests.
    profile = tmp_path / "profile"
    profile.mkdir()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(auto_pm.__file__).resolve().parent.parent)
    env.update(
        {
            key: str(profile)
            for key in (
                "HOME",
                "USERPROFILE",
                "XDG_CONFIG_HOME",
                "XDG_DATA_HOME",
                "XDG_STATE_HOME",
                "LOCALAPPDATA",
                "APPDATA",
            )
        }
    )
    env.update(QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software", QML_DISABLE_DISK_CACHE="1")
    workspace = tmp_path / "workspace"
    _, a = make_project(workspace, "DJ-2099-821", (HEADER + ROW + OTHER).encode("utf-8-sig"))
    _, b = make_project(workspace, "DJ-2099-822", (HEADER + OTHER).encode("utf-8"))
    for mode in ("edit", "reopen"):
        subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), str(workspace), str(a), str(b), mode],
            check=True,
            env=env,
            timeout=90,
        )


def exercise_window(workspace, a, b, mode):
    from PySide6.QtCore import QPoint, Qt, QTimer
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlEngine
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    from auto_pm.ui.qml_main_window import run_qml_gui

    pid_a, pid_b = "DJ-2099-821", "DJ-2099-822"
    original = (HEADER + ROW + OTHER).encode("utf-8-sig")
    new_comment = '复核, "合格"'
    app = QGuiApplication([])
    errors = []

    def interact():
        try:
            (window,) = [w for w in app.topLevelWindows() if w.isVisible()]
            context = QQmlEngine.contextForObject(window)
            project_ids = [
                p["project_id"] for p in context.contextProperty("workbenchBridge").listProjects()
            ]
            assert pid_a in project_ids and pid_b in project_ids
            model = context.contextProperty("varTableModel")

            def button(text):
                return next(
                    w
                    for w in window.findChildren(QQuickItem)
                    if w.isVisible()
                    and w.property("text") == text
                    and w.metaObject().indexOfSignal("clicked()") >= 0
                )

            def click(text):
                w = button(text)
                assert w.isEnabled()
                pos = w.mapToScene(w.boundingRect().center())
                assert 0 < pos.x() < window.width() and 0 < pos.y() < window.height()
                QTest.mouseClick(
                    window, Qt.LeftButton, Qt.NoModifier, QPoint(round(pos.x()), round(pos.y()))
                )
                QTest.qWait(40)

            window.switchToProjectTab(pid_a, "Audit", 4)
            QTest.qWait(100)
            assert model.rowCountQml() == 2
            if mode == "reopen":
                assert model.getCell(0, 7) == new_comment
                window.switchToProjectTab(pid_b, "Audit", 4)
                QTest.qWait(80)
                assert model.rowCountQml() == 1 and model.getCell(0, 4) == "OnlyB"
                return
            click("保存")
            assert a.read_bytes() == original
            table = window.findChild(QQuickItem, "projectVariableTable")
            table.setProperty("contentX", max(0.0, table.property("contentWidth") - table.width()))
            QTest.qWait(80)
            def edit_cell(old, new):
                label = next(
                    cell
                    for delegate in table.property("contentItem").childItems()
                    for cell in delegate.childItems()
                    if cell.property("text") == old
                )
                point = label.mapToScene(label.boundingRect().center())
                assert 0 < point.x() < window.width() and 0 < point.y() < window.height()
                position = QPoint(round(point.x()), round(point.y()))
                QTest.mouseDClick(window, Qt.LeftButton, Qt.NoModifier, position)
                QTest.qWait(50)
                editor = window.activeFocusItem()
                assert editor.property("text") == old
                editor.setProperty("text", new)

            edit_cell("多行\n注释", new_comment)
            assert not button("加载示例").isEnabled()
            click("保存")
            saved = a.read_bytes()
            assert model.getCell(0, 7) == new_comment
            assert saved == original.replace('"多行\n注释"'.encode(), '"复核, ""合格"""'.encode())
            click("重新载入工程表")
            assert model.getCell(0, 7) == new_comment
            click("加载示例")
            assert model.rowCountQml() == 100 and not button("保存").isEnabled()
            window.switchToProjectTab(pid_b, "Audit", 4)
            QTest.qWait(80)
            assert model.rowCountQml() == 1 and model.getCell(0, 4) == "Second"
            table.setProperty("contentX", 0.0)
            QTest.qWait(50)
            edit_cell("Second", "invalid tag")
            click("保存")
            assert model.getCell(0, 4) == "Second"
            assert not model.dirty and b.read_bytes() == (HEADER + OTHER).encode()
            QTest.keyClick(window, Qt.Key_Escape)
            edit_cell("Second", "OnlyB")
            QTest.keyClick(window, Qt.Key_Return)
            assert model.getCell(0, 4) == "OnlyB"
            click("保存")
            assert b"OnlyB" in b.read_bytes() and a.read_bytes() == saved
            edit_cell("OnlyB", "UnsavedB")
            assert not button("加载示例").isEnabled()
            window.switchToProjectTab(pid_a, "Audit", 4)
            QTest.qWait(60)
            assert model.getCell(0, 7) == new_comment
            window.switchToProjectTab(pid_b, "Audit", 4)
            QTest.qWait(60)
            assert model.getCell(0, 4) == "UnsavedB"
            assert b"UnsavedB" not in b.read_bytes()
        except BaseException as e:
            errors.append(e)
        finally:
            app.quit()

    QTimer.singleShot(400, interact)
    assert run_qml_gui(str(workspace)) == 0
    if errors:
        raise errors[0]


if __name__ == "__main__":
    import sys

    assert Path(auto_pm.__file__).resolve().parent.parent == Path(os.environ["PYTHONPATH"])
    exercise_window(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
