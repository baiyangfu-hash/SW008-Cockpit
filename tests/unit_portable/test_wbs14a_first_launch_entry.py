"""WBS-14A first-launch entry guidance, narrow-window layout, and focus safety tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.production_guards
@pytest.mark.parametrize(
    "scenario",
    ["empty_default_and_narrow", "empty_return_key", "empty_space_key", "registered_and_zero_match", "open_project_cancel"],
)
def test_wbs14a_first_launch_entry(tmp_path: Path, scenario: str) -> None:
    import auto_pm

    profile = tmp_path / "profile"
    profile.mkdir()
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("GIT_", "AUTO_PM_"))
    }
    env.update(
        QT_QPA_PLATFORM="offscreen",
        QT_QUICK_BACKEND="software",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(profile)
    child = subprocess.run(
        [
            sys.executable, "-B", "-X", "utf8", __file__,
            str(tmp_path), str(Path(auto_pm.__file__).resolve().parents[1]), scenario,
        ],
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=45,
    )
    assert child.returncode == 0, f"STDOUT:\n{child.stdout}\nSTDERR:\n{child.stderr}"


def _no_corner_words(*texts: str) -> None:
    for text in texts:
        assert "右上角" not in text and "左下角" not in text, text


def _make_same_name_projects(base: Path) -> tuple[Path, Path]:
    from auto_pm.infrastructure.personal_workspace import register_personal_workspace

    left = base / "zone-a" / "same-name"
    right = base / "zone-b" / "same-name"
    for folder, code in ((left, "SIM-101"), (right, "SIM-204")):
        folder.mkdir(parents=True)
        (folder / "README.md").write_text(f"# 同名工程 ({code})\n", encoding="utf-8")
        (folder / ".copier-answers.yml").write_text(
            f"project_id: {code}\nproject_name: 同名工程\nstack: python\n",
            encoding="utf-8",
        )
        register_personal_workspace(folder)
    return left, right


def _exercise(base: Path, scenario: str) -> None:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import (
        QApplication,
        QComboBox,
        QDialog,
        QFileDialog,
        QLabel,
        QLineEdit,
        QListView,
        QPlainTextEdit,
        QPushButton,
    )

    from auto_pm.application.core.project_center import center_projects
    from auto_pm.ui.boss_qml_window import shutdown_cockpit
    from auto_pm.ui.personal_cockpit import PersonalCockpit

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    demo = base / "unused-demo"
    demo_calls: list[bool] = []
    session = PersonalCockpit(demo, lambda: demo_calls.append(True))
    failures: list[Exception] = []

    def run_center(callback) -> bool:
        def drive() -> None:
            dlg = next(
                (w for w in app.topLevelWidgets() if isinstance(w, QDialog) and w.objectName() == "projectCenter" and w.isVisible()),
                None,
            )
            if dlg is None:
                QTimer.singleShot(25, drive)
                return
            try:
                app.processEvents()
                callback(dlg)
            except Exception as error:
                failures.append(error)
                dlg.reject()

        QTimer.singleShot(40, drive)
        accepted = session.choose_folder()
        if failures:
            raise failures[0]
        return accepted

    if scenario == "empty_default_and_narrow":
        def check_empty(dlg: QDialog) -> None:
            current = dlg.findChild(QLabel, "currentProject")
            empty = dlg.findChild(QLabel, "emptyProjectList")
            detail = dlg.findChild(QLabel, "projectCenterDetail")
            demo_btn = dlg.findChild(QPushButton, "openDemoExample")
            create_btn = dlg.findChild(QPushButton, "createTypedProject")
            takeover_btn = dlg.findChild(QPushButton, "takeOverExistingProject")
            search = dlg.findChild(QLineEdit, "projectSearch")
            assert current and empty and detail and demo_btn and create_btn and takeover_btn and search

            for size in ((1120, 690), (780, 620)):
                dlg.resize(*size)
                app.processEvents()
                assert "未打开（尚无已登记工程）" in current.text()
                assert empty.isVisible()
                assert "尚无已登记" in empty.text()
                for token in ("「新建工程…」", "「接管本地目录…」", "「体验示例」"):
                    assert token in empty.text()
                    assert token in detail.text()
                assert "切换" not in detail.text()
                _no_corner_words(empty.text(), detail.text())
                assert demo_btn.isVisible() and demo_btn.isEnabled() and not demo_btn.autoDefault()
                assert create_btn.isVisible() and create_btn.isEnabled()
                assert takeover_btn.isVisible() and takeover_btn.isEnabled()

            assert app.focusWidget() is not search
            assert isinstance(app.focusWidget(), QPushButton) and app.focusWidget().text() == "取消"

            opened_new: list[str] = []

            def close_new() -> None:
                child = next(
                    (w for w in app.topLevelWidgets() if isinstance(w, QDialog) and w.windowTitle() == "新建工程" and w.isVisible()),
                    None,
                )
                if child is None:
                    QTimer.singleShot(25, close_new)
                    return
                opened_new.append(child.windowTitle())
                child.reject()

            QTimer.singleShot(40, close_new)
            create_btn.click()
            assert opened_new == ["新建工程"]

            orig_get_dir = QFileDialog.getExistingDirectory
            picked: list[str] = []
            QFileDialog.getExistingDirectory = staticmethod(lambda parent, caption, directory="": (picked.append(caption) or ""))
            try:
                takeover_btn.click()
            finally:
                QFileDialog.getExistingDirectory = orig_get_dir
            assert picked == ["选择工程目录"]
            assert center_projects() == ()
            dlg.reject()

        assert not run_center(check_empty)
        assert not demo_calls and not demo.exists() and session.workspace is None and center_projects() == ()
        return

    if scenario in ("empty_return_key", "empty_space_key"):
        key = Qt.Key.Key_Return if scenario == "empty_return_key" else Qt.Key.Key_Space

        def press_key(dlg: QDialog) -> None:
            focused = app.focusWidget()
            assert focused is not dlg.findChild(QLineEdit, "projectSearch")
            assert isinstance(focused, QPushButton) and focused.text() == "取消"
            QTest.keyClick(focused, key)
            app.processEvents()
            assert not dlg.isVisible()

        assert not run_center(press_key)
        assert not demo_calls and not demo.exists() and session.workspace is None and center_projects() == ()
        return

    if scenario == "registered_and_zero_match":
        left, right = _make_same_name_projects(base)

        def check_registered(dlg: QDialog) -> None:
            current = dlg.findChild(QLabel, "currentProject")
            selected = dlg.findChild(QLabel, "selectedProject")
            detail = dlg.findChild(QLabel, "projectCenterDetail")
            hint = dlg.findChild(QLabel, "selectionHint")
            empty = dlg.findChild(QLabel, "emptyProjectList")
            search = dlg.findChild(QLineEdit, "projectSearch")
            picker = dlg.findChild(QComboBox, "registeredProjects")
            view = dlg.findChild(QListView, "projectList")
            reset_btn = dlg.findChild(QPushButton, "resetProjectFilters")
            spec = dlg.findChild(QPlainTextEdit, "projectCenterSpecifications")
            handoff = dlg.findChild(QPlainTextEdit, "projectCenterHandoff")
            assert current and selected and detail and hint and empty and search and picker and view and reset_btn and spec and handoff

            assert app.focusWidget() is search
            assert picker.currentIndex() == 0
            assert "未打开（已有 2 个已登记工程）" in current.text()
            assert "本窗口尚未打开工程" in detail.text() and "「进入工程」" in detail.text() and "切换" not in detail.text()
            _no_corner_words(detail.text())

            # Zero-match transition directly from unselected state (picker_index == 0)
            search.setText("no-such-project-direct")
            app.processEvents()
            assert picker.currentIndex() == 0
            assert empty.isVisible() and "没有匹配的登记" in empty.text()
            for token in ("「清除筛选」", "「接管本地目录…」", "「新建工程…」"):
                assert token in empty.text()
                assert token in detail.text()
            _no_corner_words(empty.text(), detail.text())
            assert spec.toPlainText() == "选择工程后核验适用规范。"
            assert handoff.toPlainText() == "选择工程后读取原账本。"
            for btn_name in ("switchRegisteredProject", "copyCenterOnboard", "detachRegisteredProject", "archiveInactiveProject"):
                btn = dlg.findChild(QPushButton, btn_name)
                assert btn is not None and not btn.isEnabled()

            # Reset restores list with no auto-selection and restores registered-unopened detail
            reset_btn.click()
            app.processEvents()
            assert not empty.isVisible() and picker.currentIndex() == 0
            assert "本窗口尚未打开工程" in detail.text()

            # Same-name disambiguation & preview B without opening
            items = [picker.itemText(i) for i in range(1, picker.count())]
            assert any("SIM-101" in text and "zone-a/same-name" in text for text in items)
            assert any("SIM-204" in text and "zone-b/same-name" in text for text in items)
            idx_b = next(i for i in range(1, picker.count()) if picker.itemData(i).folder == right.resolve())
            view.setCurrentIndex(picker.model().index(idx_b, 0))
            app.processEvents()
            assert "SIM-204" in selected.text() and "zone-b/same-name" in selected.text()
            assert "未打开（已有 2 个已登记工程）" in current.text()
            assert "本窗口尚未打开工程" in hint.text() and "原工程" not in hint.text()
            assert session.workspace is None and session.engine is None
            report_btn = dlg.findChild(QPushButton, "viewOnboardReport")
            assert report_btn is not None and not report_btn.isEnabled()

            # Narrow layout keeps key actions visible while previewing
            dlg.resize(780, 620)
            app.processEvents()
            for btn_name in ("openDemoExample", "createTypedProject", "takeOverExistingProject", "switchRegisteredProject"):
                btn = dlg.findChild(QPushButton, btn_name)
                assert btn is not None and btn.isVisible() and btn.isEnabled()

            # Zero-match transition from selected B clears selection without auto-selecting A
            search.setText("no-such-project-from-b")
            app.processEvents()
            assert picker.currentIndex() == 0 and empty.isVisible()
            assert "当前筛选无匹配登记" in detail.text()
            assert left.resolve() != right.resolve()

            cancel_btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == "取消")
            cancel_btn.click()

        assert not run_center(check_registered)
        assert session.workspace is None and session.engine is None and not demo_calls and not demo.exists()
        return

    if scenario == "open_project_cancel":
        left, right = _make_same_name_projects(base)
        session.open_folder(left, restore=True)
        try:
            def check_open(dlg: QDialog) -> None:
                current = dlg.findChild(QLabel, "currentProject")
                hint = dlg.findChild(QLabel, "selectionHint")
                picker = dlg.findChild(QComboBox, "registeredProjects")
                view = dlg.findChild(QListView, "projectList")
                assert current and hint and picker and view
                assert "SIM-101" in current.text()
                idx_b = next(i for i in range(1, picker.count()) if picker.itemData(i).folder == right.resolve())
                view.setCurrentIndex(picker.model().index(idx_b, 0))
                app.processEvents()
                assert "原工程仍保留接管状态" in hint.text()
                cancel_btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == "取消")
                cancel_btn.click()

            assert not run_center(check_open)
            assert session.workspace == left.resolve()
        finally:
            if session.engine is not None and session.bridge is not None:
                shutdown_cockpit(session.engine, session.bridge)


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[2])
    _exercise(Path(sys.argv[1]), sys.argv[3])
