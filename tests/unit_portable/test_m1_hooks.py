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
def root(tmp_path, monkeypatch):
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
    (root / "README.md").write_text("Synthetic project\n", encoding="utf-8")
    git(root, "add", "README.md")
    git(root, "commit", "-qm", "Synthetic project")
    return root


def add_team_projects(root, *ids):
    entries = []
    for pid in ids:
        project = root / f"{pid}_Synthetic"
        project.mkdir()
        (project / ".copier-answers.yml").write_text(
            json.dumps({"project_id": pid, "project_name": "Synthetic", "stack": "python"}), encoding="utf-8"
        )
        entries.append({"project_id": pid, "project_root": project.name, "development_root": project.name})
    registry = root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({"schema_version": "workspace-registry.v1", "projects": entries}), encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Synthetic registry")
    return registry


@pytest.fixture
def repo(root):
    add_team_projects(root, "SW-2026-008")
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


LEDGER = Path("04_监控/01_变更管理/02_变更记录/01_版本变更台账.md")
CHANGE = "CHG-DOCU-2099-001"


def open_personal(root):
    from auto_pm.application.core.personal_project import personal_project_mapping
    from auto_pm.infrastructure.personal_workspace import register_personal_workspace

    register_personal_workspace(root)
    return personal_project_mapping(root).project_id


def workspace_cli(root, *args):
    return CliRunner().invoke(cli, ["-w", str(root), *args])


@pytest.mark.parametrize("personal", [True, False], ids=["personal", "governed"])
def test_r1_entry_identifies_original_workspace(root, monkeypatch, personal):
    from datetime import UTC, datetime
    from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
    from auto_pm.infrastructure.continuity_store import ContinuityStore

    for name in AGENT_MARKERS:
        monkeypatch.delenv(name, raising=False)
    if personal:
        pid = open_personal(root)
    else:
        pid = "SW-2099-901"
        add_team_projects(root, pid, "SW-2099-902")
    ContinuityStore(root).initialize(datetime.now(UTC).isoformat(), "1.3.4")
    monkeypatch.chdir(root)
    located = workspace_cli(root, "context", "resolve", "--project-id", pid)
    assert located.exit_code == 0 and pid in located.output, located.output
    assert install(root).exit_code == 0
    repair = workspace_cli(root, "git-hook", "install", "--repair-existing")
    assert repair.exit_code == 0 and "无需修复" in repair.output, repair.output
    registered = workspace_cli(root, "agent", "register", "fixtureworker")
    assert registered.exit_code == 0, registered.output
    roster = workspace_cli(root, "agent", "list", "--json")
    assert roster.exit_code == 0 and not roster.stderr, roster.output
    assert [row["name"] for row in json.loads(roster.stdout)["registered"]] == ["fixtureworker"]
    with monkeypatch.context() as agent:
        agent.setenv("AUTO_PM_AGENT", "synthetic")
        denied = workspace_cli(root, "agent", "unregister", "fixtureworker")
        assert denied.exit_code and "本人" in denied.output
        assert workspace_cli(root, "agent", "list", "--json").stdout == roster.stdout
    removed = workspace_cli(root, "agent", "unregister", "fixtureworker")
    assert removed.exit_code == 0, removed.output
    assert json.loads(workspace_cli(root, "agent", "list", "--json").stdout)["registered"] == []


def test_r1_mismatched_root_and_runtime_still_refuse(root, tmp_path):
    registry = add_team_projects(root, "SW-2099-901", "SW-2099-902")
    other = tmp_path / "unrelated"
    other.mkdir()
    git(other, "init", "-q")
    mismatch = workspace_cli(other, "--control-root", str(root), "git-hook", "install")
    assert mismatch.exit_code, mismatch.output
    assert not (other / ".git/hooks/pre-commit").exists()
    entries = json.loads(registry.read_text(encoding="utf-8"))
    # A runtime declared by the second project must be checked too.
    entries["projects"][1]["runtime_root"] = "runtime"
    (root / "runtime/releases/synthetic").mkdir(parents=True)
    (root / "runtime/active_release.json").write_text('{"release_id":"synthetic"}', encoding="utf-8")
    registry.write_text(json.dumps(entries), encoding="utf-8")
    refusal = install(root)
    assert refusal.exit_code and "RUNTIME_IDENTITY_UNVERIFIED" in refusal.output, refusal.output
    assert not (root / ".git/hooks/pre-commit").exists()
    roster = workspace_cli(root, "agent", "list", "--json")
    assert "RUNTIME_IDENTITY_UNVERIFIED" in roster.stderr


def write_project_file(root, path, content):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def commit_result(root, message, *, rejected_by=None):
    before = git(root, "rev-parse", "HEAD").stdout
    index = git(root, "write-tree").stdout
    result = git(root, "commit", "-m", message, check=False)
    after = git(root, "rev-parse", "HEAD").stdout
    if rejected_by:
        assert result.returncode and rejected_by in result.stderr, result.stderr
        assert before == after and git(root, "write-tree").stdout == index
    else:
        assert result.returncode == 0 and before != after, result.stderr
        assert git(root, "rev-parse", "HEAD^{tree}").stdout == index


def test_r1_personal_git_enforces_code_rules_change_and_ledger(root):
    pid = open_personal(root)
    # Synthetic committed history models an existing, already approved change.
    # The hook must still check the current staged PID, status, and ledger.
    change = f"04_监控/01_变更管理/01_变更单/{CHANGE}.md"
    body = (f"## 3. 基本信息\n### 3.0 编号与项目\n| 变更编号 | {CHANGE} |\n| 项目编号 | {pid} |\n"
            "### 3.4 申请信息\n| 变更状态 | approved |\n")
    write_project_file(root, change, body)
    write_project_file(root, LEDGER, f"# Synthetic ledger\n{CHANGE}\n")
    git(root, "add", "--", change, LEDGER.as_posix())
    git(root, "commit", "-qm", "Synthetic historical change")
    assert install(root).exit_code == 0
    write_project_file(root, "pump.py", "counter = 1\n")
    git(root, "add", "pump.py")
    commit_result(root, "No card", rejected_by="auto-pm commit-msg")
    commit_result(root, "领卡占位: SYNTHETIC-001")
    for path in ("signal.scl", "auto_pm/infrastructure/git_hook_enforcer.py"):
        write_project_file(root, path, "// Synthetic placeholder\n")
        git(root, "add", path)
        commit_result(root, "领卡占位: SYNTHETIC-001", rejected_by="auto-pm commit-msg")
        git(root, "restore", "--staged", "--", path)
    write_project_file(root, "AGENTS.md", "# Synthetic rule\n")
    git(root, "add", "AGENTS.md")
    commit_result(root, "领卡占位: SYNTHETIC-001", rejected_by="auto-pm commit-msg")
    commit_result(root, CHANGE, rejected_by="暂存快照")
    write_project_file(root, change, body + "\nSynthetic note\n")
    git(root, "add", change)
    commit_result(root, CHANGE, rejected_by="台账")
    write_project_file(root, LEDGER, f"# Synthetic ledger\n{CHANGE}\n\nSynthetic note\n")
    git(root, "add", LEDGER.as_posix())
    commit_result(root, "CHG-DOCU-2099-999", rejected_by="暂存快照")
    write_project_file(root, change, body.replace(pid, "SW-2099-999") + "\nSynthetic note\n")
    git(root, "add", change)
    commit_result(root, CHANGE, rejected_by="PID")
    write_project_file(root, change, body + "\nSynthetic note\n")
    git(root, "add", change)
    commit_result(root, CHANGE)


def test_r1_governed_projects_do_not_share_card_or_common_files(root):
    ids = ("SW-2099-901", "SW-2099-902")
    add_team_projects(root, *ids)
    for pid in ids:
        project = root / f"{pid}_Synthetic"
        write_project_file(project, LEDGER, "# Synthetic ledger\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Synthetic ledgers")
    assert install(root).exit_code == 0
    code = [f"{pid}_Synthetic/example.py" for pid in ids]
    for path in code:
        write_project_file(root, path, "value = 1\n")
    git(root, "add", "--", *code)
    commit_result(root, "领卡占位: SYNTHETIC-002", rejected_by="归属项目不唯一")
    git(root, "restore", "--staged", "--", code[1])
    commit_result(root, "领卡占位: SYNTHETIC-002")
    write_project_file(root, "AGENTS.md", "# Shared rule without a project owner\n")
    git(root, "add", "AGENTS.md")
    commit_result(root, CHANGE, rejected_by="auto-pm pre-commit")


def test_r1_personal_root_cannot_claim_a_discovered_nested_project(root):
    open_personal(root)
    write_project_file(root, LEDGER, "# Root ledger\n")
    nested = "SW-2099-999_Synthetic"
    write_project_file(root, f"{nested}/.copier-answers.yml", json.dumps({
        "project_id": "SW-2099-999", "project_name": "Nested", "stack": "python",
    }))
    git(root, "add", LEDGER.as_posix(), nested)
    git(root, "commit", "-qm", "Synthetic nested boundary")
    assert install(root).exit_code == 0
    path = f"{nested}/example.py"
    write_project_file(root, path, "value = 1\n")
    git(root, "add", path)
    commit_result(root, "领卡占位: SYNTHETIC-003", rejected_by="auto-pm pre-commit")


def test_r1_legacy_root_alias_requires_registered_release_layout(repo):
    from auto_pm.infrastructure.git_hook_enforcer import StagedSnapshotError, _binding_for_staged_file, _project_bindings

    def bindings():
        return _project_bindings(repo, ProjectService(str(repo)).list_projects())

    with pytest.raises(StagedSnapshotError):
        _binding_for_staged_file("AGENTS.md", bindings())
    registry = repo / "SYS-2026-001_WorkspaceGovernance/workspace_registry.json"
    table = json.loads(registry.read_text(encoding="utf-8"))
    table["projects"][0]["runtime_root"] = "00_Infrastructure/auto_pm"
    registry.write_text(json.dumps(table), encoding="utf-8")
    (repo / "00_Infrastructure/auto_pm/releases").mkdir(parents=True)
    legacy = bindings()
    for path in ("AGENTS.md", "main.py", "reviews/tools/check.py"):
        assert _binding_for_staged_file(path, legacy).project_id == "SW-2026-008"
    with pytest.raises(StagedSnapshotError):
        _binding_for_staged_file("other.py", legacy)


def test_repair_picker_routes_professional_hook_without_replacing_it(root):
    open_personal(root)
    assert ProjectService(str(root)).install_git_hooks(str(root))["success"]
    path = root / ".git/hooks/pre-commit"
    original = path.read_bytes()
    result = workspace_cli(root, "git-hook", "install", "--repair-existing")
    assert result.exit_code and "专业" in result.output and "设置" in result.output, result.output
    assert path.read_bytes() == original and not (path.parent / "commit-msg").exists()
    other = path.parent / "commit-msg"
    other.write_bytes(b"team check")
    result = workspace_cli(root, "git-hook", "install", "--repair-existing")
    assert result.exit_code and "并存" in result.output, result.output
    assert path.read_bytes() == original and other.read_bytes() == b"team check"


@pytest.mark.parametrize("configuration", ["relative", "absolute"])
def test_explicit_default_looking_hooks_path_is_still_team_configuration(root, configuration):
    open_personal(root)
    directory = root / ".git/hooks"
    configured = ".git/hooks" if configuration == "relative" else directory.as_posix()
    git(root, "config", "core.hooksPath", configured)
    result = install(root)
    assert result.exit_code and "core.hooksPath" in result.output, result.output
    assert not ProjectService(str(root)).install_git_hooks(str(root))["success"]
    assert not (directory / "pre-commit").exists() and not (directory / "commit-msg").exists()
    assert git(root, "config", "--get", "core.hooksPath").stdout.strip() == configured
