"""Local registration is explicit, verifiable and separate from approval authority."""
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath

import pytest

import auto_pm
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.local_project_registration import (
    local_registration_available,
    register_local_folder,
)
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    _transient_drive_spelling,
    require_control_root,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.personal_workspace import (
    PersonalWorkspaceError,
    enclosing_personal_workspace,
    personal_state_root,
    register_personal_workspace,
)


@pytest.fixture
def studio(tmp_path, monkeypatch):
    profile, root = tmp_path / "account", tmp_path / "studio"
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(marker, raising=False)
    root.mkdir()
    return root


def project(folder, project_id):
    folder.mkdir(parents=True)
    (folder / ".copier-answers.yml").write_text(json.dumps({
        "project_id": project_id, "project_name": folder.name, "stack": "python", "business_line": "SW",
    }), encoding="utf-8")
    return folder


def test_membership_is_verified_and_never_shared_or_an_execution_authority(studio, monkeypatch):
    first = project(studio / "TeamA" / "Engineering", "SW-2099-901")
    second = studio / "TeamB" / "Engineering"
    second.mkdir(parents=True)
    (second / "drawing.txt").write_text("synthetic", encoding="utf-8")
    before = set(studio.rglob("*"))
    ctx = WorkspaceContextService(str(studio))
    assert not PmCockpitService(str(studio)).snapshot().projects
    assert personal_state_root(studio) is None

    a = register_local_folder(studio, first)
    b = register_local_folder(studio, second)
    original = register_local_folder(studio, studio)
    assert a.project_id == "SW-2099-901" and b.project_id.startswith("LOCAL-")
    assert len({original.project_id, a.project_id, b.project_id}) == 3
    assert set(ctx.registered_project_ids()) == {a.project_id, b.project_id, original.project_id}
    assert ctx.resolve(start_path=second / "drawing.txt").subject_project_id == b.project_id
    assert ctx.resolve(a.project_id, start_path=studio).subject.path == a.project_root
    assert ctx.registered_project_path(b.project_id) == second
    assert enclosing_personal_workspace(first) == studio
    with pytest.raises(PersonalWorkspaceError, match="原工作空间"):
        register_personal_workspace(first)
    assert personal_state_root(first) is None
    cards = PmCockpitService(str(studio)).snapshot().projects
    assert {c.project_id for c in cards} == {p.project_id for p in ProjectService(str(studio)).list_projects()}
    assert set(studio.rglob("*")) == before and not (studio / REGISTRY).exists()
    with pytest.raises(ControlRootGuardError):
        require_control_root(studio)

    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, str(studio.parent / "second account"))
    assert personal_state_root(studio) is None
    assert not PmCockpitService(str(studio)).snapshot().projects


def test_replay_and_refuse_reused_number_or_replaced_directory(studio):
    a = project(studio / "a", "SW-2099-901")
    b = project(studio / "b", "SW-2099-902")
    with ThreadPoolExecutor(4) as workers:
        registrations = list(workers.map(lambda _: register_local_folder(studio, a), range(4)))
    assert all(result == registrations[0] for result in registrations)
    b_id = register_local_folder(studio, b).project_id
    duplicate = project(studio / "other", "SW-2099-901")
    with pytest.raises(PersonalWorkspaceError, match="同号"):
        register_local_folder(studio, duplicate)
    a.rename(studio / "original kept")
    project(a, "SW-2099-901")
    context = WorkspaceContextService(str(studio))
    with pytest.raises(WorkspaceContextError, match="替换"):
        context.resolve("SW-2099-901", start_path=a)
    snapshot = PmCockpitService(str(studio)).snapshot()
    assert b_id in [p.project_id for p in snapshot.projects]
    assert "SW-2099-901" not in [p.project_id for p in snapshot.projects]
    assert any("替换" in notice for notice in snapshot.notices)
    assert context.resolve(b_id, start_path=b).subject_project_id == b_id
    assert context.resolve(start_path=b).subject_project_id == b_id


def test_only_the_exact_local_drive_spelling_is_eligible_for_a_second_check():
    original = PureWindowsPath("C:/studio/ledger.sqlite")
    assert _transient_drive_spelling(original, PureWindowsPath("//?/C:/studio/ledger.sqlite"))
    for alternate in (
        "//?/D:/studio/ledger.sqlite", "//?/C:/other/ledger.sqlite", "//?/UNC/server/share/ledger.sqlite",
        "//server/share/ledger.sqlite", "//./C:/studio/ledger.sqlite", "D:/studio/ledger.sqlite",
    ):
        assert not _transient_drive_spelling(original, PureWindowsPath(alternate))


@pytest.mark.parametrize("install_junction", (False, True), ids=("file-moved", "replaced-with-junction"))
def test_studio_guard_handles_a_move_between_native_path_checks(tmp_path, monkeypatch, install_junction):
    root = tmp_path.resolve(strict=True) / "workspace"
    root.mkdir()
    container = root / "original"
    container.mkdir()
    file = container / "studio-state.sqlite"
    file.write_bytes(b"synthetic")
    saved = root.parent / "saved"
    moved = False

    def checked_lookup(path):
        nonlocal moved
        result = original_lookup(path)
        if not moved and Path(path) == file:
            moved = True
            container.rename(saved)
            if install_junction:
                if os.name == "nt":
                    import _winapi

                    _winapi.CreateJunction(str(saved), str(container))
                else:
                    container.symlink_to(saved, target_is_directory=True)
        return result

    if os.name == "nt":
        # CPython repeats the OS lookup before removing the extended drive prefix.
        import ntpath

        original_lookup = ntpath._getfinalpathname
        monkeypatch.setattr(ntpath, "_getfinalpathname", checked_lookup)
    else:
        # Move immediately after the last component check, before resolving the complete path.
        original_lookup = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", checked_lookup)
    if install_junction:
        with pytest.raises(ControlRootGuardError, match="symlink/junction|解析后位于 workspace 外"):
            require_safe_workspace_path(root, file, label="工作室状态")
    else:
        assert require_safe_workspace_path(root, file, label="工作室状态") == file
        assert not file.exists()
    assert moved and (saved / file.name).read_bytes() == b"synthetic"


def test_nested_git_or_team_registry_never_converts_into_a_plain_registration(studio):
    team = studio / "shared"
    team.mkdir()
    target = project(team / "fixture", "SW-2099-903")
    (team / REGISTRY).parent.mkdir()
    (team / REGISTRY).write_text("invalid team registry", encoding="utf-8")
    assert not local_registration_available(target)
    with pytest.raises(PersonalWorkspaceError, match="原治理"):
        register_local_folder(studio, target)
    assert personal_state_root(studio) is None
    (team / REGISTRY).unlink()
    (team / ".git").mkdir()
    with pytest.raises(PersonalWorkspaceError, match="原治理"):
        register_local_folder(studio, target)
    assert personal_state_root(studio) is None


def test_existing_independent_ledger_and_overlapping_paths_are_protected(studio):
    child = studio / "engineering"
    child.mkdir()
    protected = child / ".auto-pm" / "continuity.db"
    protected.parent.mkdir()
    protected.write_bytes(b"existing synthetic ledger")
    with pytest.raises(PersonalWorkspaceError, match="旧账本"):
        register_local_folder(studio, child)
    assert protected.read_bytes() == b"existing synthetic ledger"
    ordinary = studio / "other"
    nested = ordinary / "nested"
    nested.mkdir(parents=True)
    register_local_folder(studio, ordinary)
    with pytest.raises(PersonalWorkspaceError, match="重叠"):
        register_local_folder(studio, nested)


def test_default_daily_gui_registers_without_writing_on_open_and_rebuilds_the_store(studio):
    # Drive the standard entry point over its first explicit registration. The same process must
    # discard its old read-only bridge, rebuild with the private store and open a studio session.
    (studio / "Engineering").mkdir()
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from auto_pm.infrastructure.personal_workspace import personal_state_root
from auto_pm.ui.boss_qml_window import run_boss_cockpit
app = QGuiApplication([])
studio = Path(sys.argv[1])
opened = []
deadline = QTimer()
deadline.setSingleShot(True)
deadline.timeout.connect(lambda: app.exit(7))
deadline.start(18000)
watch = QTimer()
errors = []
def inspect_window():
    try:
        window = next((w for w in app.topLevelWindows() if w.title() == "我的驾驶舱" and w.isVisible()), None)
        if window is None:
            return
        ctx = QQmlApplicationEngine.contextForObject(window)
        reg = ctx.contextProperty("localWorkspaceRegistration")
        bridge = ctx.contextProperty("pmCockpitBridge")
        slot = personal_state_root(studio)
        if not opened:
            assert slot is None and not bridge.loadSnapshot()["snapshot"]["projects"]
            assert window.property("canRegisterLocal")
            opened.append("readonly")
            result = reg.registerFolder(QUrl.fromLocalFile(str(studio / "Engineering")))
            assert result["success"], result
        elif bridge.studioInfo()["mode"] == "ACTIVE":
            assert slot is not None
            assert len(bridge.loadSnapshot()["snapshot"]["projects"]) == 2
            assert not (studio / ".auto-pm").exists()
            opened.append("private")
            watch.stop()
            window.close()
    except BaseException as err:
        errors.append(repr(err))
        watch.stop()
        app.exit(8)
watch.timeout.connect(inspect_window)
watch.start(60)
result = run_boss_cockpit(str(studio))
assert not errors and result == 0 and opened == ["readonly", "private"], (errors, result, opened)
print("rebound private studio", flush=True)
"""
    run = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", script, str(studio),
         str(Path(auto_pm.__file__).resolve().parent.parent)],
        cwd=studio, text=True, encoding="utf-8", capture_output=True, timeout=40,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"},
    )
    assert run.returncode == 0 and "rebound private studio" in run.stdout, (run.stdout, run.stderr)
