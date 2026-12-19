"""WBS-14C same-name project identity separation across cards, table, preview, and copied entry."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.production_guards
def test_wbs14c_same_name_identity_display_and_copy(tmp_path: Path) -> None:
    import auto_pm

    profile = tmp_path / "profile"
    profile.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AUTO_PM_"))}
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
            str(tmp_path), str(Path(auto_pm.__file__).resolve().parents[1]),
        ],
        env=env, capture_output=True, encoding="utf-8", timeout=60,
    )
    assert child.returncode == 0, f"STDOUT:\n{child.stdout}\nSTDERR:\n{child.stderr}"


def _git(folder: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AUTO_PM_"))}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com",
    )
    subprocess.run(["git", "-C", str(folder), *args], check=True, env=env, capture_output=True)


def _exercise(base: Path) -> None:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import (
        QApplication,
        QComboBox,
        QDialog,
        QLabel,
        QListView,
        QPushButton,
    )

    from auto_pm.application.core.project_center import center_projects
    from auto_pm.infrastructure.personal_workspace import register_personal_workspace
    from auto_pm.ui.boss_qml_window import shutdown_cockpit
    from auto_pm.ui.personal_cockpit import PersonalCockpit
    from auto_pm.ui.project_browser import Listing, ProjectBrowser

    a = base / "zone-a" / "same-name"
    b = base / "zone-b" / "same-name"
    c = base / "zone-c" / "same-name"
    for folder, code in ((a, "SIM-101"), (b, "SIM-204"), (c, "")):
        folder.mkdir(parents=True)
        (folder / "README.md").write_text(f"# same-name ({code or 'unnumbered'})\n", encoding="utf-8")
        if code:
            (folder / ".copier-answers.yml").write_text(
                f"project_id: {code}\nproject_name: 同名工程\nstack: python\n", encoding="utf-8",
            )
        _git(folder, "init", "-q")
        _git(folder, "add", ".")
        _git(folder, "commit", "-q", "-m", f"init {code or 'unnumbered'}")

    slot_a = register_personal_workspace(a)
    slot_b = register_personal_workspace(b)
    slot_c = register_personal_workspace(c)
    pid_a = f"LOCAL-{slot_a.name[:16].upper()}"
    pid_b = f"LOCAL-{slot_b.name[:16].upper()}"
    pid_c = f"LOCAL-{slot_c.name[:16].upper()}"

    # Pure Listing separation check: business number and LOCAL registration ID stay separate, never fabricated
    listings = {row.project.folder: row for row in (Listing.read(p) for p in center_projects())}
    assert listings[a.resolve()].business_label == "SIM-101"
    assert listings[a.resolve()].registration_label == f"登记编号 {pid_a}"
    assert listings[b.resolve()].business_label == "SIM-204"
    assert listings[b.resolve()].registration_label == f"登记编号 {pid_b}"
    assert listings[c.resolve()].number == ""
    assert listings[c.resolve()].business_label == "无业务编号"
    assert listings[c.resolve()].registration_label == f"登记编号 {pid_c}"

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    session = PersonalCockpit(base / "unused-demo", lambda: None)
    session.open_folder(a, restore=True)
    failures: list[Exception] = []

    try:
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
                browser = dlg.findChild(ProjectBrowser)
                picker = dlg.findChild(QComboBox, "registeredProjects")
                view = dlg.findChild(QListView, "projectList")
                selected = dlg.findChild(QLabel, "selectedProject")
                current = dlg.findChild(QLabel, "currentProject")
                copy_btn = dlg.findChild(QPushButton, "copyCenterOnboard")
                table_btn = dlg.findChild(QPushButton, "projectTable")
                cards_btn = dlg.findChild(QPushButton, "projectCards")
                assert browser and picker and view and selected and current and copy_btn and table_btn and cards_btn

                # Verify table header explicitly labels business + registration ID column
                header_texts = [lbl.text() for lbl in browser.header.findChildren(QLabel)]
                assert "业务 / 登记号" in header_texts

                def pick(folder: Path) -> None:
                    idx = next(i for i in range(1, picker.count()) if picker.itemData(i).folder == folder.resolve())
                    view.setCurrentIndex(picker.model().index(idx, 0))
                    app.processEvents()

                # Switch between cards and table at default & narrow widths, verifying paint/sizeHint cleanly
                for size in ((1120, 690), (780, 620)):
                    dlg.resize(*size)
                    cards_btn.click()
                    app.processEvents()
                    dlg.grab()
                    table_btn.click()
                    app.processEvents()
                    dlg.grab()

                # Preview B (SIM-204): preview + copied entry point strictly to B, current stays A
                pick(b)
                assert "SIM-204" in selected.text() and pid_b in selected.text() and "zone-b/same-name" in selected.text()
                assert "SIM-101" in current.text() and pid_a in current.text()
                assert session.workspace == a.resolve()
                copy_btn.click()
                app.processEvents()
                clip_b = app.clipboard().text()
                assert pid_b in clip_b and "zone-b" in clip_b.lower()
                assert pid_a not in clip_b and "zone-a" not in clip_b.lower()

                # Preview C (unnumbered): no fabricated business number, copied entry points strictly to C
                pick(c)
                assert "无业务编号" in selected.text() and pid_c in selected.text() and "zone-c/same-name" in selected.text()
                assert "SIM-" not in selected.text()
                assert session.workspace == a.resolve()
                copy_btn.click()
                app.processEvents()
                clip_c = app.clipboard().text()
                assert pid_c in clip_c and "zone-c" in clip_c.lower()
                assert "SIM-" not in clip_c and pid_a not in clip_c and pid_b not in clip_c

                # Search by LOCAL registration ID isolates exact target among same-name entries
                browser.search.setText(pid_c)
                app.processEvents()
                assert browser.visible_count == 1
                visible_rows = [browser.rows[i - 1] for i in range(1, len(browser.rows) + 1) if not view.isRowHidden(i)]
                assert len(visible_rows) == 1 and visible_rows[0].project.project_id == pid_c

                dlg.reject()
            except Exception as error:
                failures.append(error)
                dlg.reject()

        QTimer.singleShot(35, drive)
        assert not session.choose_folder()
        if failures:
            raise failures[0]
        assert session.workspace == a.resolve()
    finally:
        if session.engine is not None and session.bridge is not None:
            shutdown_cockpit(session.engine, session.bridge)


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[2])
    _exercise(Path(sys.argv[1]))
