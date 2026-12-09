"""Reopening earlier portable examples must preserve their distinct ledgers."""

from __future__ import annotations

import json
import os
import runpy
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from auto_pm.contracts.pm_facade import PlanningDraft, PmIntent
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.ui.portable_examples import PROJECT, PROJECT_ID, previous_examples, validate_example


@pytest.fixture
def trials(tmp_path, monkeypatch):
    for key in ("LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(tmp_path / key))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    script = Path(__file__).resolve().parents[2] / "packaging/windows/trial_gui.py"
    launcher = runpy.run_path(str(script))
    examples = Path(launcher["DATA"]) / "examples"
    roots = []
    for char in ("a", "b"):
        root = examples / (char * 24) / "Demo Workspace"
        root.mkdir(parents=True)
        launcher["seed_project"](root)
        store = ContinuityStore(root)
        store.initialize(datetime.now(UTC).isoformat(), "1.3.3")
        draft = PlanningDraft.from_intent(PmIntent(
            request_id=f"REQ-DEMO-{char.upper()}", subject_project_id=PROJECT_ID,
            objective=f"demo {char}", acceptance_criteria=("shown on reopen",),
        ))
        store.create_planning_draft(draft)
        store.close_read_snapshot()
        roots.append(root)
    return examples, roots, launcher["DEMO"]


def _isolated_widgets(action, trials):
    examples, roots, fresh = trials
    subprocess.run([sys.executable, str(Path(__file__).resolve()), action, str(examples),
                    str(fresh), *(str(root) for root in roots)],
                   check=True, timeout=60, env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                                               "QT_QUICK_BACKEND": "software"})


def test_reopen_previous_trials_keeps_separate_drafts(trials):
    _isolated_widgets("reopen", trials)


def _reopen_widgets(trials):
    from PySide6.QtWidgets import QApplication

    from auto_pm.application.core.paths import read_workspace_preference
    from auto_pm.ui.boss_qml_window import shutdown_cockpit
    from auto_pm.ui.personal_cockpit import PersonalCockpit

    examples, roots, fresh = trials
    assert previous_examples(examples, fresh) == roots
    app = QApplication.instance() or QApplication([])
    cockpit = PersonalCockpit(fresh, lambda: pytest.fail("must not seed a previously opened example"), examples)
    try:
        for char, root in zip(("A", "B"), roots, strict=True):
            cockpit.open_folder(root, restore=True)
            assert cockpit.workspace == root
            assert read_workspace_preference() == root
            snapshot = cockpit.bridge.loadSnapshot()["snapshot"]
            assert [row["request_id"] for row in snapshot["planning_workflow"]] == [f"REQ-DEMO-{char}"]
        assert not fresh.exists()
    finally:
        if cockpit.engine is not None:
            assert shutdown_cockpit(cockpit.engine, cockpit.bridge)
        app.processEvents()


@pytest.mark.parametrize("version", ["continuity-store.v7", "future-demo-scheme"])
def test_incompatible_format_is_refused_without_writes(trials, version):
    examples, (root, _), fresh = trials
    db = root / ".auto-pm/continuity.db"
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE schema_meta SET schema_version = ?", (version,))
    connection.close()
    before = {p.name: p.read_bytes() for p in db.parent.glob(db.name + "*")}
    from auto_pm.ui.personal_cockpit import PersonalCockpit

    cockpit = PersonalCockpit(fresh, lambda: pytest.fail("no seeding"), examples)
    with pytest.raises(ContinuityStoreError, match="与此版本不匹配"):
        cockpit.open_folder(root, restore=True)
    assert cockpit.engine is None and not fresh.exists()
    assert before == {p.name: p.read_bytes() for p in db.parent.glob(db.name + "*")}


def test_ambiguous_demo_identity_and_external_binding_refused(trials):
    _, (root, _), _ = trials
    link = root / ".auto-pm/ledger-binding.json"
    link.write_text("{}", encoding="ascii")
    with pytest.raises(ValueError, match="外部账本绑定"):
        validate_example(root)
    assert link.read_bytes() == b"{}"
    link.unlink()
    metadata = root / PROJECT / ".copier-answers.yml"
    metadata.write_text(json.dumps({"project_id":"SW-2099-999"}), encoding="utf-8")
    with pytest.raises(ValueError, match="身份无法核实"):
        validate_example(root)


def test_existing_examples_picker_requires_an_explicit_choice(trials):
    _isolated_widgets("picker", trials)


def _choose_widgets(trials, monkeypatch):
    from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QLineEdit, QPushButton

    from auto_pm.ui import personal_cockpit

    examples, roots, fresh = trials
    app = QApplication.instance() or QApplication([])
    cockpit = personal_cockpit.PersonalCockpit(fresh, lambda: pytest.fail("no seeding"), examples)
    selected = []
    monkeypatch.setattr(cockpit, "open_folder", selected.append)

    def interact(dialog):
        chooser = next(
            combo for combo in dialog.findChildren(QComboBox) if combo.accessibleName() == "已有版本的示例"
        )
        entry = dialog.findChild(QLineEdit)
        assert entry.text() == ""
        assert [chooser.itemData(i) for i in range(1, chooser.count())] == [str(folder) for folder in roots]
        chooser.setCurrentIndex(2)
        chooser.activated.emit(2)
        assert selected == [] and entry.text() == str(roots[1])
        open_existing = dialog.findChild(QPushButton, "takeOverExistingProject")
        assert open_existing is not None
        open_existing.click()
        return dialog.result() == QDialog.DialogCode.Accepted

    monkeypatch.setattr(personal_cockpit, "_exec_picker", interact)
    assert cockpit.choose_folder()
    assert selected == [roots[1]]
    assert not fresh.exists()
    app.processEvents()

def test_stable_demo_ignores_earlier_bundle_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "account"))
    script = Path(__file__).resolve().parents[2] / "packaging/windows/trial_gui.py"
    bundled_scripts = []
    for name in ("installation A", "installation B"):
        install = tmp_path / name
        earlier = install / "TrialData/Demo Workspace"
        earlier.mkdir(parents=True)
        packaged = install / "trial_gui.py"
        packaged.write_bytes(script.read_bytes())
        bundled_scripts.append(packaged)
    expected = tmp_path / "account/auto-pm/launcher/examples/default/Demo Workspace"
    assert all(runpy.run_path(str(file))["DEMO"] == expected for file in bundled_scripts)
    # Start both packages simultaneously on a clean profile. Both must get one usable ledger.
    command = "import runpy, sys; runpy.run_path(sys.argv[1])['ensure_demo']()"
    processes = [subprocess.Popen([sys.executable, "-c", command, str(file)]) for file in bundled_scripts]
    assert [p.wait(timeout=60) for p in processes] == [0, 0]
    validate_example(expected)
    for file in bundled_scripts:
        assert list((file.parent / "TrialData/Demo Workspace").iterdir()) == []


def test_interrupted_first_creation_resumes_in_original_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "account"))
    script = Path(__file__).resolve().parents[2] / "packaging/windows/trial_gui.py"
    launch = runpy.run_path(str(script))
    example = launch["DEMO"]

    def interrupt(*_):
        raise OSError("simulated interruption")

    with monkeypatch.context() as point:
        point.setattr(ContinuityStore, "initialize", interrupt)
        with pytest.raises(OSError, match="simulated interruption"):
            launch["ensure_demo"]()
    initial_commit = (example / ".git/refs/heads/main").read_bytes()
    assert not (example / ".auto-pm/continuity.db").exists()
    launch["ensure_demo"]()
    validate_example(example)
    assert initial_commit == (example / ".git/refs/heads/main").read_bytes()


def test_existing_unrecognized_directory_is_never_initialized(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "account"))
    script = Path(__file__).resolve().parents[2] / "packaging/windows/trial_gui.py"
    launch = runpy.run_path(str(script))
    example = launch["DEMO"]
    example.mkdir(parents=True)
    existing = example / "untouched.txt"
    existing.write_bytes(b"existing data")
    with pytest.raises(ValueError, match="示例缺少原有文件"):
        launch["ensure_demo"]()
    assert list(example.iterdir()) == [existing] and existing.read_bytes() == b"existing data"


if __name__ == "__main__":
    action, examples, fresh, *roots = sys.argv[1:]
    inputs = Path(examples), [Path(root) for root in roots], Path(fresh)
    if action == "reopen":
        _reopen_widgets(inputs)
    elif action == "picker":
        with pytest.MonkeyPatch.context() as patch:
            _choose_widgets(inputs, patch)
    else:
        raise ValueError(action)
