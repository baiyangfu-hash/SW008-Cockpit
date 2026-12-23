from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from click.testing import CliRunner

from auto_pm.app_context import AppContext
from auto_pm.application.core import paths
from auto_pm.application.core.protocols import ProjectServiceProtocol
from auto_pm.application.workbench_facade import WorkbenchFacade
from auto_pm.ui.cli.__main__ import cli


@pytest.fixture
def preference_locations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "用户 目录"
    home.mkdir()
    config_home = home / "配置 目录"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("APPDATA", str(config_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.delenv("AUTO_PM_WORKSPACE", raising=False)

    package = tmp_path / "只读 安装" / "auto_pm"
    module_path = package / "application" / "core" / "paths.py"
    module_path.parent.mkdir(parents=True)
    monkeypatch.setattr(paths, "__file__", str(module_path))
    return Path(paths.get_config_file_path()), package / ".auto-pm-workspace"


def test_workspace_resolution_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preference_locations: tuple[Path, Path],
) -> None:
    config, legacy = preference_locations
    anchor = tmp_path / "原始 工作区"
    caller = anchor / "启动 目录"
    caller.mkdir(parents=True)
    (anchor / ".auto-pm").mkdir()
    preference = tmp_path / "用户 工作区"
    preference.mkdir()
    previous = tmp_path / "历史 工作区"
    previous.mkdir()
    explicit = caller / "显式 工作区"
    explicit.mkdir()
    from_env = caller / "环境 工作区"
    from_env.mkdir()
    monkeypatch.setenv("AUTO_PM_CALLER_CWD", str(caller))

    assert config.is_relative_to(Path.home())
    assert not config.is_relative_to(legacy.parent)
    assert paths.WorkspacePaths.resolve().workspace_root == anchor

    # Legacy relative values are relative to the old record, including when started elsewhere.
    legacy.write_text("  ../../历史 工作区\n", encoding="utf-8")
    assert paths.WorkspacePaths.resolve().workspace_root == previous
    assert not config.exists()

    config.parent.mkdir(parents=True)
    config.write_text(str(preference), encoding="utf-8")
    assert paths.WorkspacePaths.resolve().workspace_root == preference

    monkeypatch.setenv("AUTO_PM_WORKSPACE", from_env.name)
    assert paths.WorkspacePaths.resolve().workspace_root == from_env
    assert paths.WorkspacePaths.resolve(explicit.name).workspace_root == explicit


def test_unusable_workspace_preferences_fall_back_to_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preference_locations: tuple[Path, Path],
) -> None:
    config, legacy = preference_locations
    caller = tmp_path / "启动 目录"
    caller.mkdir()
    (caller / ".auto-pm").mkdir()
    previous = tmp_path / "可用 历史工作区"
    previous.mkdir()
    file_path = tmp_path / "普通 文件"
    file_path.touch()
    monkeypatch.setenv("AUTO_PM_CALLER_CWD", str(caller))
    config.parent.mkdir(parents=True)
    config.write_text(str(tmp_path / "已移除 工作区"), encoding="utf-8")
    legacy.write_text(str(previous), encoding="utf-8")

    assert paths.WorkspacePaths.resolve().workspace_root == previous

    config.write_bytes(b"\xff")
    assert paths.WorkspacePaths.resolve().workspace_root == previous

    legacy.write_text(str(file_path), encoding="utf-8")
    assert paths.WorkspacePaths.resolve().workspace_root == caller


def test_cli_distinguishes_missing_and_stale_install_preferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preference_locations: tuple[Path, Path],
) -> None:
    config, legacy = preference_locations
    a, b = tmp_path / "A", tmp_path / "B"
    for root, pid in ((a, "SW-2099-881"), (b, "SW-2099-882")):
        (root / ".auto-pm").mkdir(parents=True)
        (root / ".copier-answers.yml").write_text(
            f"project_id: {pid}\nproject_name: {root.name}\nstack: python\n", encoding="utf-8"
        )
    caller = b / "start"
    caller.mkdir()
    monkeypatch.setenv("AUTO_PM_CALLER_CWD", str(caller))
    monkeypatch.delenv("AUTO_PM_CONTROL_ROOT", raising=False)

    def listing(expected: Path, *args: str, warn: bool = False) -> None:
        result = CliRunner().invoke(cli, [*args, "project", "list", "--json"])
        assert result.exit_code == 0, result.output
        assert [Path(row["path"]) for row in json.loads(result.stdout)] == [expected]
        assert ("旧安装" in result.stderr) is warn
        if warn:
            assert "只读" in result.stderr and "-w" in result.stderr and "启动目录" in result.stderr
            assert "missing-private" not in result.stderr

    listing(b)
    legacy.write_text(str(a), encoding="utf-8")
    listing(a)
    listing(b, "-w", str(b))
    legacy.write_text(str(tmp_path / "missing-private"), encoding="utf-8")
    old = legacy.read_bytes()
    listing(b, warn=True)
    listing(a, "-w", str(a))
    assert legacy.read_bytes() == old and not config.exists()
    paths.write_workspace_preference(str(a))
    listing(a)


@pytest.mark.parametrize("record", [b"missing-private", b"  ", b"\xff"])
def test_stale_install_preference_stops_before_context_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preference_locations: tuple[Path, Path], record: bytes,
) -> None:
    config, legacy = preference_locations
    legacy.write_bytes(record)
    monkeypatch.setenv("AUTO_PM_CALLER_CWD", str(tmp_path))
    # Even project show writes AI context. No callback may run on an implicit fallback.
    from auto_pm.ui.cli.project import cmd_show

    monkeypatch.setattr(cmd_show, "callback", lambda **kwargs: pytest.fail("unexpected dispatch"))
    for context in (None, AppContext()):
        result = CliRunner().invoke(cli, ["project", "show", "SW-2099-882", "--json"], obj=context)
        assert result.exit_code == 1, result.output
        assert json.loads(result.stdout)["code"] == "STALE_INSTALL_WORKSPACE"
        assert "未执行" in result.stderr and "-w" in result.stderr
        assert "missing-private" not in result.output and str(tmp_path) not in result.output
    assert legacy.read_bytes() == record and not config.exists()


@pytest.mark.parametrize("args", [["project", "recycle-list", "--json"], ["handoff", "list", "--json-output"]])
def test_stale_workspace_json_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preference_locations: tuple[Path, Path], args: list[str],
) -> None:
    config, legacy = preference_locations
    workspace = tmp_path / "synthetic"
    (workspace / ".auto-pm").mkdir(parents=True)
    monkeypatch.setenv("AUTO_PM_CALLER_CWD", str(workspace))
    monkeypatch.delenv("AUTO_PM_CONTROL_ROOT", raising=False)
    runner = CliRunner()
    clean = runner.invoke(cli, args)
    assert clean.exit_code == 0 and json.loads(clean.stdout) == []

    legacy.write_bytes(b"missing-private")
    plain = runner.invoke(cli, args[:-1])
    refused = runner.invoke(cli, args)
    assert plain.exit_code == refused.exit_code == 1 and plain.stdout == ""
    assert refused.stderr == plain.stderr and "-w" in refused.stderr
    assert "missing-private" not in refused.output
    assert json.loads(refused.stdout) == {
        "ok": False, "code": "STALE_INSTALL_WORKSPACE", "message": refused.stderr.strip(),
    }

    explicit = runner.invoke(cli, ["-w", str(workspace), *args])
    assert explicit.exit_code == 0 and explicit.stdout == clean.stdout and explicit.stderr == clean.stderr
    assert legacy.read_bytes() == b"missing-private" and not config.exists()


def test_direct_cli_resolvers_also_stop_before_using_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preference_locations: tuple[Path, Path],
) -> None:
    from auto_pm.ui.cli import continuity_backup, release

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("unexpected dispatch")

    _, legacy = preference_locations
    legacy.write_text("missing-private", encoding="utf-8")
    monkeypatch.setenv("AUTO_PM_CALLER_CWD", str(tmp_path))
    monkeypatch.setattr(release, "check_for_updates", unexpected)
    monkeypatch.setattr(continuity_backup, "inspect_backup_copy", unexpected)
    for args in (
        ["release", "check-update"],
        ["continuity", "inspect-backup-copy", "sample", "--sha256", "0" * 64, "--output-dir", "out"],
    ):
        for context in (None, AppContext()):
            result = CliRunner().invoke(cli, [*args, "--json"], obj=context)
            assert result.exit_code == 1, result.output
            assert json.loads(result.stdout)["code"] == "STALE_INSTALL_WORKSPACE"
            assert "未执行" in result.stderr and "-w" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="Windows normalizes trailing spaces in directory names")
def test_saved_workspace_preserves_trailing_spaces(
    tmp_path: Path, preference_locations: tuple[Path, Path]
) -> None:
    _, legacy = preference_locations
    previous = tmp_path / "历史 工作区"
    neighbor = tmp_path / "新 工作区"
    selected = tmp_path / "新 工作区 "
    for workspace in (previous, neighbor, selected):
        workspace.mkdir()
    legacy.write_text(str(previous), encoding="utf-8")
    paths.write_workspace_preference(str(selected))

    assert paths.read_workspace_preference() == selected

    selected.rmdir()

    assert paths.read_workspace_preference() == previous


def test_workspace_preference_replaces_the_previous_file_atomically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preference_locations: tuple[Path, Path],
) -> None:
    config, legacy = preference_locations
    previous = tmp_path / "原 工作区"
    requested = tmp_path / "新 工作区"
    previous.mkdir()
    requested.mkdir()
    legacy_bytes = (str(previous) + "\r\n").encode("utf-8")
    legacy.write_bytes(legacy_bytes)
    paths.write_workspace_preference(str(previous))
    replace = paths.os.replace
    fail_replace = True

    def replace_preference(source: str | Path, target: str | Path) -> None:
        assert Path(target) == config
        assert Path(source).parent == config.parent
        assert Path(source) != config
        assert config.read_text(encoding="utf-8") == str(previous)
        assert Path(source).read_text(encoding="utf-8") == str(requested)
        if fail_replace:
            raise PermissionError("preference replacement denied")
        replace(source, target)

    monkeypatch.setattr(paths.os, "replace", replace_preference)
    with pytest.raises(PermissionError, match="preference replacement denied"):
        paths.write_workspace_preference(str(requested))
    assert list(config.parent.iterdir()) == [config]
    assert paths.read_workspace_preference() == previous

    fail_replace = False
    paths.write_workspace_preference(str(requested))
    assert list(config.parent.iterdir()) == [config]
    assert paths.read_workspace_preference() == requested
    assert legacy.read_bytes() == legacy_bytes


@pytest.mark.parametrize("failure", ["absent", "invalid", "empty", "rejected", "raised"])
def test_unsuccessful_workspace_reload_does_not_replace_the_last_selection(
    failure: str,
    tmp_path: Path,
    preference_locations: tuple[Path, Path],
) -> None:
    previous = tmp_path / "原 工作区"
    previous.mkdir()
    requested = tmp_path / "待打开 工作区"
    if failure == "invalid":
        requested.touch()
    else:
        requested.mkdir()
    paths.write_workspace_preference(str(previous))
    project = cast(ProjectServiceProtocol, SimpleNamespace(workspace_root=str(previous)))
    attempted = []

    def reload(path: str) -> dict[str, object]:
        attempted.append(path)
        if failure == "raised":
            raise RuntimeError("reload raised")
        return {"success": False, "message": "reload rejected", "workspace_root": str(previous)}

    facade = WorkbenchFacade(project, reload_callback=None if failure == "absent" else reload)
    result = facade.save_workspace_root("" if failure == "empty" else str(requested))

    assert not result.success
    assert result.message
    assert result.payload is not None
    assert result.payload["config_saved"] is False
    assert result.payload["runtime_reloaded"] is False
    assert result.payload["workspace_root"] == str(previous)
    assert result.payload["saved_workspace_root"] == str(previous)
    assert attempted == ([str(requested)] if failure in {"rejected", "raised"} else [])
    assert paths.read_workspace_preference() == previous


@pytest.mark.parametrize("can_save", [True, False])
def test_successful_workspace_reload_reports_actual_persistence(
    can_save: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preference_locations: tuple[Path, Path],
) -> None:
    previous = tmp_path / "原 工作区"
    requested = tmp_path / "新 工作区"
    previous.mkdir()
    requested.mkdir()
    paths.write_workspace_preference(str(previous))
    project = cast(ProjectServiceProtocol, SimpleNamespace(workspace_root=str(previous)))

    def reload(path: str) -> dict[str, object]:
        assert path == str(requested)
        assert paths.read_workspace_preference() == previous
        project.workspace_root = path
        return {"success": True, "workspace_root": path}

    def deny_replace(source: str | Path, target: str | Path) -> None:
        raise PermissionError("preference replacement denied")

    if not can_save:
        monkeypatch.setattr(paths.os, "replace", deny_replace)

    facade = WorkbenchFacade(project, reload_callback=reload)
    result = facade.save_workspace_root(str(requested))

    assert result.success is can_save
    assert result.payload is not None
    assert result.payload["config_saved"] is can_save
    assert result.payload["runtime_reloaded"] is True
    assert result.payload["workspace_root"] == project.workspace_root == str(requested)
    saved = requested if can_save else previous
    assert result.payload["saved_workspace_root"] == str(saved)
    assert paths.read_workspace_preference() == saved
    if not can_save:
        assert "preference replacement denied" in result.message
