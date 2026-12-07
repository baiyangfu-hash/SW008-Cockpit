from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from auto_pm.application.core import paths
from auto_pm.application.core.protocols import ProjectServiceProtocol
from auto_pm.application.workbench_facade import WorkbenchFacade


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
