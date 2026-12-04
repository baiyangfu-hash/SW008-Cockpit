"""A project's existing Git guards must survive both cockpit installers."""
import json
import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from auto_pm.application.core.project_service import ProjectService
from auto_pm.ui.cli.__main__ import cli


def git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=check, timeout=60,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    profile = tmp_path / "profile"
    profile.mkdir()
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, str(profile))
    root = tmp_path / "engineering space"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    project = root / "SW-2026-008_Synthetic"
    project.mkdir()
    (project / ".copier-answers.yml").write_text(
        json.dumps({"project_id": "SW-2026-008", "project_name": "Synthetic", "stack": "python"}),
        encoding="utf-8",
    )
    registry = root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({
        "schema_version": "workspace-registry.v1",
        "projects": [{"project_id": "SW-2026-008", "project_root": project.name,
                      "development_root": project.name}],
    }), encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Synthetic registry")
    return root


def install(root):
    return CliRunner().invoke(cli, ["-w", str(root), "git-hook", "install"])


def test_conflict_preserves_both_hooks_and_original_still_runs(repo):
    hooks = repo / ".git" / "hooks"
    original = hooks / "commit-msg"
    original.write_bytes(b"#!/bin/sh\necho synthetic-original >&2\nexit 1\n")
    original.chmod(0o755)
    saved = original.read_bytes()
    result = install(repo)
    assert result.exit_code != 0, result.output
    assert not (hooks / "pre-commit").exists()
    assert original.read_bytes() == saved
    refusal = git(repo, "commit", "--allow-empty", "-m", "original guard", check=False)
    assert refusal.returncode != 0 and "synthetic-original" in refusal.stderr


def test_both_installed_hooks_run_without_a_project_launcher(repo, monkeypatch):
    first = install(repo)
    assert first.exit_code == 0, first.output
    assert not (repo / "main.py").exists()
    hooks = repo / ".git" / "hooks"
    recorded = {n: (hooks / n).stat().st_mtime_ns for n in ("pre-commit", "commit-msg")}
    assert install(repo).exit_code == 0
    assert {n: (hooks / n).stat().st_mtime_ns for n in recorded} == recorded
    (repo / "README.md").write_text("Synthetic update\n", encoding="utf-8")
    git(repo, "add", "README.md")
    monkeypatch.setenv("GIT_TRACE", "1")
    documented = git(repo, "commit", "-m", "Update synthetic documentation", check=False)
    assert documented.returncode == 0, documented.stderr
    assert "hooks/pre-commit" in documented.stderr and "hooks/commit-msg" in documented.stderr
    monkeypatch.delenv("GIT_TRACE")
    (repo / "example.py").write_text("answer = 42\n", encoding="utf-8")
    git(repo, "add", "example.py")
    refused = git(repo, "commit", "-m", "Synthetic unapproved example", check=False)
    assert refused.returncode != 0 and "auto-pm pre-commit" in refused.stderr, refused.stderr
    message_guard = git(repo, "hook", "run", "commit-msg", "--", ".git/COMMIT_EDITMSG", check=False)
    assert message_guard.returncode != 0 and "auto-pm commit-msg" in message_guard.stderr, message_guard.stderr


def test_custom_hooks_path_is_preserved_by_both_installers(repo, tmp_path):
    other = tmp_path / "common-hooks"
    other.mkdir()
    git(repo, "config", "core.hooksPath", str(other))
    result = install(repo)
    assert result.exit_code != 0 and "hooksPath" in result.output
    result = ProjectService(str(repo)).install_git_hooks(str(repo))
    assert not result["success"] and "hooksPath" in result["message"]
    assert not list(other.iterdir())
    assert not (repo / ".git" / "hooks" / "pre-commit").exists()


def test_professional_installer_and_uninstaller_preserve_custom_hooks(repo):
    service = ProjectService(str(repo))
    path = repo / ".git" / "hooks" / "pre-commit"
    original = b"#!/bin/sh\n# runs before auto-pm pre-commit checks\nexit 1\n"
    path.write_bytes(original)
    path.chmod(0o755)
    assert not service.is_git_hooks_installed(str(repo))
    assert not service.install_git_hooks(str(repo))["success"]
    assert not service.uninstall_git_hooks(str(repo))["success"]
    assert path.read_bytes() == original
    path.unlink()
    assert service.install_git_hooks(str(repo))["success"]
    assert service.is_git_hooks_installed(str(repo))
    assert service.uninstall_git_hooks(str(repo))["success"]
    assert not path.exists()


def test_retry_after_partial_install_and_upgrade_only_recognised_content(tmp_path):
    import hashlib

    from auto_pm.infrastructure.git_hook_install import HookInstallError, install_owned_hooks

    directory = tmp_path / "hooks"
    directory.mkdir()
    (directory / "pre-commit").write_bytes(b"previous generated version")
    previous = {"pre-commit": hashlib.sha256(b"previous generated version").hexdigest()}
    scripts = {"pre-commit": b"#!/bin/sh\nexit 0\n", "commit-msg": b"#!/bin/sh\nexit 0\n"}
    install_owned_hooks(directory, scripts, previous=previous)
    assert (directory / "pre-commit").read_bytes() == scripts["pre-commit"]
    timestamp = (directory / "pre-commit").stat().st_mtime_ns
    (directory / "commit-msg").unlink()
    install_owned_hooks(directory, scripts, previous=previous)
    assert (directory / "commit-msg").read_bytes() == scripts["commit-msg"]
    assert (directory / "pre-commit").stat().st_mtime_ns == timestamp
    modified = b"previous generated version with local changes"
    (directory / "pre-commit").write_bytes(modified)
    with pytest.raises(HookInstallError):
        install_owned_hooks(directory, scripts, previous=previous)
    assert (directory / "pre-commit").read_bytes() == modified


def test_only_original_portable_commands_can_relocate(repo, monkeypatch):
    import shlex
    from auto_pm.ui.cli import git_hook

    def launcher(base):
        return shlex.join([f"{base}/runtime/python.exe", "-I", "-B", "-X", "utf8", f"{base}/trial_cli.py"])

    old = launcher("C:/Former user's trial")
    new = launcher("E:/New trial")
    monkeypatch.setattr(git_hook, "_installed_launcher", lambda: old)
    assert install(repo).exit_code == 0
    hooks = repo / ".git/hooks"
    originals = {name: (hooks / name).read_bytes() for name in ("pre-commit", "commit-msg")}
    monkeypatch.setattr(git_hook, "_installed_launcher", lambda: new)
    msg = hooks / "commit-msg"
    custom = originals["commit-msg"].replace(b"-I -B", b"-I -S")
    msg.write_bytes(custom)
    assert install(repo).exit_code != 0
    assert msg.read_bytes() == custom and (hooks / "pre-commit").read_bytes() == originals["pre-commit"]
    msg.write_bytes(originals["commit-msg"])
    assert install(repo).exit_code == 0
    for name, original in originals.items():
        assert (hooks / name).read_bytes() == original.replace(old.encode(), new.encode())


def test_project_repair_identifies_exact_prior_scoped_script(repo, monkeypatch):
    from auto_pm.application.core import project_service

    def launch_at(root):
        return [root + "/runtime/python.exe", "-I", "-B", "-X", "utf8", root + "/trial_cli.py"]

    monkeypatch.setattr(project_service, "hook_launcher_argv", lambda: launch_at("C:/Previous"))
    service = ProjectService(str(repo))
    assert service.install_git_hooks(str(repo))["success"]
    hook = repo / ".git/hooks/pre-commit"
    original = hook.read_bytes()
    monkeypatch.setattr(project_service, "hook_launcher_argv", lambda: launch_at("E:/New bundle"))
    assert not service.is_git_hooks_installed(str(repo))
    assert service.is_git_hooks_installed(str(repo), include_earlier_portable=True)
    edited = original + b"# personal edit\n"
    hook.write_bytes(edited)
    assert not service.is_git_hooks_installed(str(repo), include_earlier_portable=True)
    assert not service.install_git_hooks(str(repo))["success"] and hook.read_bytes() == edited
    hook.write_bytes(original)
    # The authority governing the registered project must still match exactly.
    assert not ProjectService(str(repo.parent)).install_git_hooks(str(repo))["success"]
    assert service.install_git_hooks(str(repo))["success"]
    assert hook.read_bytes() != original and service.is_git_hooks_installed(str(repo))


def test_repair_only_leaves_absent_or_incomplete_hook_pairs_intact(repo):
    hooks = repo / ".git/hooks"

    def repair():
        return CliRunner().invoke(cli, ["-w", str(repo), "git-hook", "install", "--repair-existing"])

    assert repair().exit_code != 0 and not (hooks / "pre-commit").exists()
    assert install(repo).exit_code == 0
    result = repair()
    assert result.exit_code == 0 and "无需修复" in result.output
    original = (hooks / "pre-commit").read_bytes()
    (hooks / "commit-msg").unlink()
    assert repair().exit_code != 0 and not (hooks / "commit-msg").exists()
    assert (hooks / "pre-commit").read_bytes() == original
