"""WBS-12 regression tests: per-project change numbering, explicit hit, and ambiguity refusal."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from auto_pm.application.core.planning_change_service import planning_changes
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.domain.change.file_locator import AmbiguousChangeNumberError, ChangeFileLocator
from auto_pm.domain.change.parser import ChgParser
from auto_pm.domain.change.path_resolver import find_ledger_file
from auto_pm.infrastructure.db.connection import DatabaseManager
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.__main__ import cli

PID_A = "SW-2099-801"
PID_B = "SW-2099-802"
PID_C = "SW-2099-803"


def _make_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, Path]]:
    profile = tmp_path / "profile"
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))

    root = tmp_path / "workspace"
    projects: dict[str, Path] = {}
    registry_entries = []
    for pid, suffix in ((PID_A, "Alpha"), (PID_B, "Beta"), (PID_C, "Gamma")):
        folder = root / f"{pid}_{suffix}"
        folder.mkdir(parents=True)
        (folder / ".copier-answers.yml").write_text(
            json.dumps(
                {
                    "project_id": pid,
                    "project_name": suffix,
                    "business_line": "SW",
                    "stack": "python",
                }
            ),
            encoding="utf-8",
        )
        projects[pid] = folder
        registry_entries.append(
            {
                "project_id": pid,
                "project_root": folder.name,
                "development_root": folder.name,
            }
        )

    registry = root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps({"schema_version": "workspace-registry.v1", "projects": registry_entries}),
        encoding="utf-8",
    )
    return root, projects


def _create_change(service: ChangeService, pid: str, label: str):
    return service.create_change_request(
        pid,
        "SCPT",
        "DEF",
        ["MODULE"],
        "tester",
        f"{label} background",
        f"{label} necessity",
        files=(f"{pid.lower()}/target.py",),
    )


def _invoke(root: Path, *args: str, code: int = 0) -> str:
    result = CliRunner().invoke(cli, ["-w", str(root), "change", *args], catch_exceptions=False)
    assert result.exit_code == code, (result.output, result.exception)
    return result.output


def test_per_project_independent_numbering_and_ledger_anti_rollback(tmp_path, monkeypatch):
    root, projects = _make_workspace(tmp_path, monkeypatch)
    year = datetime.date.today().year
    svc = ChangeService(str(root))

    a1 = _create_change(svc, PID_A, "Alpha-1")
    a2 = _create_change(svc, PID_A, "Alpha-2")
    b1 = _create_change(svc, PID_B, "Beta-1")

    assert a1.change_number == f"CHG-SCPT-{year}-001"
    assert a2.change_number == f"CHG-SCPT-{year}-002"
    # Separate projects keep independent per-project sequence numbers (no global counter).
    assert b1.change_number == f"CHG-SCPT-{year}-001"

    # Deleting A-002 on disk must not roll back when A's ledger still holds it;
    # "缺失" rows and description references (e.g. 099) must be ignored.
    assert a2.file_path is not None
    Path(a2.file_path).unlink()
    ledger = Path(find_ledger_file(str(projects[PID_A])))
    content = ledger.read_text(encoding="utf-8")
    content += (
        f"| 98 | CHG-SCPT-{year}-095(缺失) | SCPT | ❌缺失 | — | 参考 |\n"
        f"| 99 | CHG-SCPT-{year}-001 | SCPT | 📝草稿 | tester | 原 CHG-SCPT-{year}-099 仅作背景说明 |\n"
    )
    ledger.write_text(content, encoding="utf-8")

    a3 = _create_change(svc, PID_A, "Alpha-3")
    assert a3.change_number == f"CHG-SCPT-{year}-003"


def test_explicit_project_hits_own_change_and_never_falls_back(tmp_path, monkeypatch):
    root, _ = _make_workspace(tmp_path, monkeypatch)
    svc = ChangeService(str(root))

    a1 = _create_change(svc, PID_A, "Alpha")
    b1 = _create_change(svc, PID_B, "Beta")
    same_number = a1.change_number
    assert b1.change_number == same_number
    assert a1.file_path and b1.file_path and a1.file_path != b1.file_path

    path_a = Path(a1.file_path)
    path_b = Path(b1.file_path)
    locator = ChangeFileLocator(str(root), ChgParser())
    assert Path(locator.find_change_file(same_number, project_id=PID_A)) == path_a
    assert Path(locator.find_change_file(same_number, project_id=PID_B)) == path_b
    # Explicit missing project returns None instead of falling back workspace-wide.
    assert locator.find_change_file(same_number, project_id=PID_C) is None
    assert svc.get_change_request(same_number, project_id=PID_C) is None
    assert svc.read_change_files(same_number, project_id=PID_C) is None

    assert svc.get_change_request(same_number, project_id=PID_A).background == "Alpha background"
    assert svc.get_change_request(same_number, project_id=PID_B).background == "Beta background"

    b_before = path_b.read_bytes()
    updated_a = svc.update_change_request(
        same_number, lookup_project_id=PID_A, background="Alpha edited"
    )
    assert updated_a is not None and updated_a.background == "Alpha edited"
    assert path_b.read_bytes() == b_before

    a_out = _invoke(root, "show", same_number, "--pid", PID_A)
    b_out = _invoke(root, "show", same_number, "--pid", PID_B)
    assert PID_A in a_out and "Alpha edited" in a_out
    assert PID_B in b_out and "Beta background" in b_out

    _invoke(root, "edit", same_number, "--pid", PID_B, "--background", "Beta via CLI")
    assert svc.get_change_request(same_number, project_id=PID_B).background == "Beta via CLI"
    assert svc.get_change_request(same_number, project_id=PID_A).background == "Alpha edited"

    _invoke(root, "transition", same_number, "--pid", PID_A, "--to", "submitted")
    assert svc.get_change_request(same_number, project_id=PID_A).status == "submitted"
    assert svc.get_change_request(same_number, project_id=PID_B).status == "draft"

    a_after_bytes = path_a.read_bytes()
    assert svc.delete_change_request(same_number, project_id=PID_B) is True
    assert not path_b.exists()
    assert path_a.read_bytes() == a_after_bytes


def test_omitted_project_ambiguity_refuses_service_and_cli_without_writes(tmp_path, monkeypatch):
    root, _ = _make_workspace(tmp_path, monkeypatch)
    svc = ChangeService(str(root))

    a1 = _create_change(svc, PID_A, "Alpha")
    b1 = _create_change(svc, PID_B, "Beta")
    same_number = a1.change_number
    assert b1.change_number == same_number

    path_a = Path(a1.file_path)
    path_b = Path(b1.file_path)
    snapshot_a = path_a.read_bytes()
    snapshot_b = path_b.read_bytes()

    locator = ChangeFileLocator(str(root), ChgParser())
    with pytest.raises(AmbiguousChangeNumberError, match="--pid"):
        locator.find_change_file(same_number, require_unique=True)
    with pytest.raises(AmbiguousChangeNumberError, match="--pid"):
        svc.get_change_request(same_number)
    with pytest.raises(AmbiguousChangeNumberError, match="--pid"):
        svc.read_change_files(same_number)
    with pytest.raises(AmbiguousChangeNumberError, match="--pid"):
        svc.update_change_request(same_number, background="Cross-project corruption")
    with pytest.raises(AmbiguousChangeNumberError, match="--pid"):
        svc.transition_status(same_number, "submitted")
    with pytest.raises(AmbiguousChangeNumberError, match="--pid"):
        svc.delete_change_request(same_number)

    show_err = _invoke(root, "show", same_number, code=1)
    edit_err = _invoke(root, "edit", same_number, "--background", "Blocked", code=1)
    edit_files_err = _invoke(root, "edit", same_number, "--file", "other.py", code=1)
    trans_err = _invoke(root, "transition", same_number, "--to", "submitted", code=1)
    for err in (show_err, edit_err, edit_files_err, trans_err):
        assert "--pid" in err

    assert path_a.read_bytes() == snapshot_a
    assert path_b.read_bytes() == snapshot_b


def test_intra_project_duplicate_layout_refuses_when_require_unique(tmp_path, monkeypatch):
    root, projects = _make_workspace(tmp_path, monkeypatch)
    svc = ChangeService(str(root))
    a1 = _create_change(svc, PID_A, "Alpha")
    assert a1.file_path is not None

    primary_file = Path(a1.file_path)
    legacy_copy = (
        projects[PID_A]
        / "11_监控"
        / "01_变更管理"
        / "01_变更单"
        / primary_file.parent.name
        / primary_file.name
    )
    legacy_copy.parent.mkdir(parents=True)
    legacy_copy.write_text(primary_file.read_text(encoding="utf-8"), encoding="utf-8")

    locator = ChangeFileLocator(str(root), ChgParser())
    with pytest.raises(AmbiguousChangeNumberError, match="重复"):
        locator.find_change_file(a1.change_number, project_id=PID_A, require_unique=True)
    with pytest.raises(AmbiguousChangeNumberError, match="重复"):
        svc.get_change_request(a1.change_number, project_id=PID_A)


def test_db_delete_stays_isolated_per_project_and_refuses_ambiguous_orphans(tmp_path, monkeypatch):
    root, _ = _make_workspace(tmp_path, monkeypatch)
    db = DatabaseManager(str(root))
    db.init_schema()
    try:
        svc = ChangeService(str(root), db=db)
        a1 = _create_change(svc, PID_A, "Alpha")
        b1 = _create_change(svc, PID_B, "Beta")
        same_number = a1.change_number
        assert b1.change_number == same_number
        assert svc._repo is not None

        # Only A has a file on disk, while B still has its DB row: deleting without --pid
        # resolves project_id from A's file and must NOT delete B's DB row.
        Path(b1.file_path).unlink()
        assert svc.delete_change_request(same_number) is True
        assert svc._repo.count_by_project(PID_A) == 0
        assert svc._repo.count_by_project(PID_B) == 1

        # Recreate A, then remove BOTH files on disk while both DB rows remain:
        # deleting without --pid must refuse with AmbiguousChangeNumberError and keep both rows.
        a_again = svc.create_change_request(
            PID_A, "SCPT", "DEF", ["MODULE"], "tester", "Alpha again", "Alpha need", change_number=same_number
        )
        Path(a_again.file_path).unlink()
        with pytest.raises(AmbiguousChangeNumberError, match="--pid"):
            svc.delete_change_request(same_number)
        assert svc._repo.count_by_project(PID_A) == 1
        assert svc._repo.count_by_project(PID_B) == 1
    finally:
        db.close()


def test_personal_change_cabinets_hit_explicit_pid_and_refuse_omitted_pid(tmp_path, monkeypatch):
    root, _ = _make_workspace(tmp_path, monkeypatch)
    register_personal_workspace(root)
    svc = planning_changes(root)

    a1 = _create_change(svc, PID_A, "Private-A")
    b1 = _create_change(svc, PID_B, "Private-B")
    same_number = a1.change_number
    assert b1.change_number == same_number

    assert svc.get_change_request(same_number, project_id=PID_A).background == "Private-A background"
    assert svc.get_change_request(same_number, project_id=PID_B).background == "Private-B background"

    b_bytes = Path(b1.file_path).read_bytes()
    with pytest.raises(AmbiguousChangeNumberError, match="--pid"):
        svc.get_change_request(same_number)
    with pytest.raises(AmbiguousChangeNumberError, match="--pid"):
        svc.update_change_request(same_number, background="Blocked private write")
    with pytest.raises(AmbiguousChangeNumberError, match="--pid"):
        svc.delete_change_request(same_number)
    assert Path(b1.file_path).read_bytes() == b_bytes

    # Personal cabinet explicit --pid delete hits only the target project.
    a_bytes = Path(a1.file_path).read_bytes()
    assert svc.delete_change_request(same_number, project_id=PID_B) is True
    assert not Path(b1.file_path).exists()
    assert Path(a1.file_path).read_bytes() == a_bytes


def test_omitted_pid_intra_project_duplicate_refused(tmp_path, monkeypatch):
    root, projects = _make_workspace(tmp_path, monkeypatch)
    svc = ChangeService(str(root))
    a1 = _create_change(svc, PID_A, "Alpha")
    primary_file = Path(a1.file_path)
    legacy_copy = (
        projects[PID_A]
        / "11_监控"
        / "01_变更管理"
        / "01_变更单"
        / primary_file.parent.name
        / primary_file.name
    )
    legacy_copy.parent.mkdir(parents=True)
    legacy_copy.write_text(primary_file.read_text(encoding="utf-8"), encoding="utf-8")

    with pytest.raises(AmbiguousChangeNumberError, match="重复"):
        svc.get_change_request(a1.change_number)
    with pytest.raises(AmbiguousChangeNumberError, match="重复"):
        svc.update_change_request(a1.change_number, background="Should fail")
    with pytest.raises(AmbiguousChangeNumberError, match="重复"):
        svc.delete_change_request(a1.change_number)
    assert primary_file.exists() and legacy_copy.exists()


def test_unverified_or_mismatched_project_ownership_refused(tmp_path, monkeypatch):
    root, _ = _make_workspace(tmp_path, monkeypatch)
    svc = ChangeService(str(root))
    a1 = _create_change(svc, PID_A, "Alpha")
    file_a = Path(a1.file_path)
    original = file_a.read_text(encoding="utf-8")

    # 1. File inside PID_A claims PID_B -> refused across read/edit/transition/delete.
    spoofed = original.replace(PID_A, PID_B)
    file_a.write_text(spoofed, encoding="utf-8")
    for fn in (
        lambda: svc.get_change_request(a1.change_number, project_id=PID_A),
        lambda: svc.read_change_files(a1.change_number, project_id=PID_A),
        lambda: svc.update_change_request(a1.change_number, lookup_project_id=PID_A, background="X"),
        lambda: svc.transition_status(a1.change_number, "submitted", project_id=PID_A),
        lambda: svc.delete_change_request(a1.change_number, project_id=PID_A),
    ):
        with pytest.raises(AmbiguousChangeNumberError, match="不一致"):
            fn()
    assert file_a.exists()

    # 2. Missing project_id inside file -> refused as unverified ownership.
    stripped = original.replace(f"| 项目编号 | {PID_A} |", "| 项目编号 | 待补充 |").replace(PID_A, "待补充")
    file_a.write_text(stripped, encoding="utf-8")
    with pytest.raises(AmbiguousChangeNumberError, match="未核实"):
        svc.get_change_request(a1.change_number, project_id=PID_A)
    with pytest.raises(AmbiguousChangeNumberError, match="未核实"):
        svc.delete_change_request(a1.change_number, project_id=PID_A)
    assert file_a.exists()


def test_personal_cabinet_duplicates_unregistered_dirs_and_mismatched_pid_refused(tmp_path, monkeypatch):
    root, _ = _make_workspace(tmp_path, monkeypatch)
    state = register_personal_workspace(root)
    svc = planning_changes(root)
    a1 = _create_change(svc, PID_A, "Private-A")
    file_a = Path(a1.file_path)

    # 1. Unregistered stray directory in personal planning cabinet must refuse omitted --pid.
    stray_copy = (
        state
        / "planning"
        / "SW-2099-999"
        / "04_监控"
        / "01_变更管理"
        / "01_变更单"
        / file_a.parent.name
        / file_a.name
    )
    stray_copy.parent.mkdir(parents=True)
    stray_copy.write_text(file_a.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(AmbiguousChangeNumberError, match="未核实"):
        svc.get_change_request(a1.change_number)
    with pytest.raises(AmbiguousChangeNumberError, match="未核实"):
        svc.delete_change_request(a1.change_number)
    # Explicit --pid still hits registered PID_A without touching stray_copy.
    assert svc.get_change_request(a1.change_number, project_id=PID_A) is not None
    stray_copy.unlink()

    # 2. Intra-cabinet duplicate layout refused both with and without --pid.
    cabinet_root = state / "planning" / PID_A
    dup_copy = (
        cabinet_root
        / "11_监控"
        / "01_变更管理"
        / "01_变更单"
        / file_a.parent.name
        / file_a.name
    )
    dup_copy.parent.mkdir(parents=True)
    dup_copy.write_text(file_a.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(AmbiguousChangeNumberError, match="重复"):
        svc.get_change_request(a1.change_number, project_id=PID_A)
    with pytest.raises(AmbiguousChangeNumberError, match="重复"):
        svc.get_change_request(a1.change_number)
    dup_copy.unlink()

    # 3. Spoofed project_id inside personal cabinet file refused across read/edit/delete.
    file_a.write_text(file_a.read_text(encoding="utf-8").replace(PID_A, PID_B), encoding="utf-8")
    with pytest.raises(AmbiguousChangeNumberError, match="不一致"):
        svc.get_change_request(a1.change_number, project_id=PID_A)
    with pytest.raises(AmbiguousChangeNumberError, match="不一致"):
        svc.update_change_request(a1.change_number, lookup_project_id=PID_A, background="Denied")
    with pytest.raises(AmbiguousChangeNumberError, match="不一致"):
        svc.delete_change_request(a1.change_number, project_id=PID_A)
    assert file_a.exists()


@pytest.mark.parametrize("case", ["different_number", "missing_number", "two_numbers", "two_projects", "two_sections"])
def test_explicit_pair_required_before_edit_delete_or_cache_update(tmp_path, monkeypatch, case):
    root, _ = _make_workspace(tmp_path, monkeypatch)
    db = DatabaseManager(str(root))
    db.init_schema()
    try:
        service = ChangeService(str(root), db=db)
        first = _create_change(service, PID_A, "Alpha")
        other = _create_change(service, PID_B, "Beta")
        number = first.change_number
        assert number == other.change_number
        path = Path(first.file_path)
        text = path.read_text(encoding="utf-8")
        row = f"| 变更编号 | {number} |"
        project = f"| 项目编号 | {PID_A} |"
        start, end = text.index("### 3.0 "), text.index("### 3.1 ")
        change = {
            "different_number": text.replace(row, row.replace(number, number[:-3] + "002")),
            "missing_number": text.replace(row, ""),
            "two_numbers": text.replace(row, row + "\n" + row),
            "two_projects": text.replace(project, project.replace(PID_A, PID_B) + "\n" + project),
            "two_sections": text[:end] + text[start:end] + text[end:],
        }[case]
        assert text != change
        path.write_text(change, encoding="utf-8")

        def state():
            assert service._repo is not None
            return (path.read_bytes(), Path(other.file_path).read_bytes(), service._repo.list_all())

        before = state()
        for action in (
            lambda: service.get_change_request(number, PID_A),
            lambda: service.read_change_files(number, PID_A),
            lambda: service.update_change_request(number, lookup_project_id=PID_A, background="edited"),
            lambda: service.transition_status(number, "submitted", project_id=PID_A),
            lambda: service.delete_change_request(number, PID_A),
            lambda: service.create_change_request(
                PID_A, "SCPT", "DEF", ["MODULE"], "tester", "Retry", "Need", change_number=number,
            ),
        ):
            with pytest.raises(AmbiguousChangeNumberError):
                action()
        assert service.list_change_requests(PID_A) == []
        assert service.list_all_changes(project_id=PID_A) == []
        assert [item.project_id for item in service.list_all_changes()] == [PID_B]
        assert service.get_change_request(number, PID_B).background == "Beta background"
        assert state() == before
    finally:
        db.close()


@pytest.mark.parametrize("personal", [False, True])
def test_list_keeps_only_verified_project_pairs_across_cabinets(tmp_path, monkeypatch, personal):
    root, _ = _make_workspace(tmp_path, monkeypatch)
    if personal:
        register_personal_workspace(root)
    service = planning_changes(root)
    first = _create_change(service, PID_A, "Alpha")
    second = _create_change(service, PID_A, "Another")
    other = _create_change(service, PID_B, "Beta")
    assert first.change_number == other.change_number
    path = Path(first.file_path)
    content = path.read_text(encoding="utf-8")
    path.write_text(content.replace(f"| 项目编号 | {PID_A} |", f"| 项目编号 | {PID_B} |"), encoding="utf-8")
    before = path.read_bytes()
    assert [c.change_number for c in service.list_change_requests(PID_A)] == [second.change_number]
    assert {(c.project_id, c.change_number) for c in service.list_all_changes()} == {
        (PID_A, second.change_number), (PID_B, other.change_number),
    }
    monkeypatch.setenv("COLUMNS", "180")
    listing = _invoke(root, "list", PID_A, "--full")
    assert second.change_number in listing and first.change_number not in listing
    assert "Beta background" in _invoke(root, "show", other.change_number, "--pid", PID_B)
    _invoke(root, "show", first.change_number, "--pid", PID_A, code=1)
    assert path.read_bytes() == before


@pytest.mark.parametrize("layout", ["11_监控", "00_项目管理"])
def test_verified_legacy_singleton_can_be_listed_and_reused(tmp_path, monkeypatch, layout):
    root, projects = _make_workspace(tmp_path, monkeypatch)
    service = ChangeService(str(root))
    first = _create_change(service, PID_A, "Alpha")
    original = Path(first.file_path)
    legacy = projects[PID_A] / layout / "01_变更管理" / "01_变更单" / original.parent.name / original.name
    legacy.parent.mkdir(parents=True)
    original.rename(legacy)
    before = legacy.read_bytes()
    assert [c.change_number for c in service.list_change_requests(PID_A)] == [first.change_number]
    replay = service.create_change_request(
        PID_A, "SCPT", "DEF", ["MODULE"], "tester", "Retry", "Need", change_number=first.change_number,
    )
    assert Path(replay.file_path) == legacy and replay.background == "Alpha background"
    assert legacy.read_bytes() == before and not original.exists()
