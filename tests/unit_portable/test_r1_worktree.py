"""R1.1 installed worktree lifecycle, using only disposable local Git repositories."""
import os
import subprocess
import sys

import pytest

from auto_pm.infrastructure.control_root_guard import managed_worktree_path
from test_m1_hooks import (
    CHANGE, LEDGER, add_team_projects, commit_result, git, install,
    open_personal, root as root, workspace_cli, write_project_file,
)


@pytest.fixture
def studio(root, monkeypatch):
    # A deterministic synthetic terminal independent of the host running pytest.
    for key in list(os.environ):
        if key.startswith(("CODEX_", "CLAUDE", "AUTO_PM_")) or key in ("VSCODE_PID", "AI_AGENT"):
            monkeypatch.delenv(key)
    monkeypatch.chdir(root)
    git(root, "branch", "-M", "main")
    return root


def worktree(root, *args, refused=None):
    result = workspace_cli(root, "worktree", *args)
    if refused is None:
        assert result.exit_code == 0, (result.output, result.exception)
    else:
        assert result.exit_code and refused in result.output, (result.output, result.exception)
    return result.output


@pytest.mark.parametrize("personal", [True, False], ids=["personal", "governed"])
def test_ordinary_workspace_open_close_and_sweep(studio, personal):
    if personal:
        open_personal(studio)
    else:
        add_team_projects(studio, "SW-2099-901", "SW-2099-902")
    original = git(studio, "rev-parse", "main").stdout
    station = managed_worktree_path(studio) / "codex"
    worktree(studio, "open", "codex", "ordinary", "--no-fetch")
    assert git(station, "rev-parse", "HEAD").stdout == original
    assert git(station, "branch", "--show-current").stdout.strip() == "codex/ordinary"
    write_project_file(station, "handoff.txt", "synthetic work in progress\n")
    worktree(studio, "close", "codex", "--no-fetch", refused="未提交")
    assert (station / "handoff.txt").read_text(encoding="utf-8") == "synthetic work in progress\n"
    git(station, "add", "handoff.txt")
    git(station, "commit", "-qm", "Synthetic handoff")
    worktree(studio, "sweep", "--apply", "--agent", "codex", "--no-fetch")
    assert station.is_dir() and git(studio, "rev-parse", "main").stdout == original
    git(studio, "merge", "--ff-only", "codex/ordinary")
    accepted = git(studio, "rev-parse", "main").stdout
    worktree(studio, "sweep", "--dry-run", "--agent", "codex", "--no-fetch")
    assert station.is_dir()
    worktree(studio, "sweep", "--apply", "--agent", "codex", "--no-fetch")
    assert not station.exists() and git(studio, "rev-parse", "main").stdout == accepted
    worktree(studio, "open", "codex", "next", "--no-fetch")
    worktree(studio, "close", "codex", "--no-fetch")
    assert not station.exists() and not git(studio, "branch", "--list", "codex/next").stdout


def test_wrong_checkout_mutations_leave_original_station_intact(studio, tmp_path):
    open_personal(studio)
    worktree(studio, "open", "codex", "original", "--no-fetch")
    station = managed_worktree_path(studio) / "codex"
    note = write_project_file(station, "local.txt", "private synthetic note\n")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    git(unrelated, "init", "-q")
    before = git(studio, "show-ref").stdout
    for checkout in (unrelated, station):
        for args in (("open", "cursor", "wrong", "--no-fetch"), ("close", "codex", "--no-fetch"),
                     ("release", "codex-abcdef"), ("reclaim", "--stale", "--apply"),
                     ("sweep", "--apply", "--no-fetch")):
            result = workspace_cli(checkout, "--control-root", str(studio), "worktree", *args)
            assert result.exit_code and "原控制根" in result.output, (args, result.output)
    assert git(studio, "show-ref").stdout == before
    assert note.read_text(encoding="utf-8") == "private synthetic note\n"


def test_linked_personal_commit_uses_primary_change_and_ledger(studio):
    pid = open_personal(studio)
    change_path = f"04_监控/01_变更管理/01_变更单/{CHANGE}.md"
    body = (f"## 3. 基本信息\n### 3.0 编号与项目\n| 变更编号 | {CHANGE} |\n| 项目编号 | {pid} |\n"
            "### 3.4 申请信息\n| 变更状态 | approved |\n")
    # Historical synthetic approved state in the primary checkout, no new signature.
    write_project_file(studio, change_path, body)
    write_project_file(studio, LEDGER, f"# Synthetic ledger\n{CHANGE}\n")
    git(studio, "add", "--", change_path, LEDGER.as_posix())
    git(studio, "commit", "-qm", "Synthetic approved history")
    original = git(studio, "rev-parse", "HEAD").stdout
    assert install(studio).exit_code == 0
    worktree(studio, "open", "codex", "linked", "--no-fetch")
    station = managed_worktree_path(studio) / "codex"
    write_project_file(station, "AGENTS.md", "# Synthetic engineering rules\n")
    git(station, "add", "AGENTS.md")
    commit_result(station, "CHG-DOCU-2099-999", rejected_by="控制根缺少")
    write_project_file(studio, LEDGER, "# No entry yet\n")
    commit_result(station, CHANGE, rejected_by="控制根项目台账")
    git(studio, "restore", "--", LEDGER.as_posix())
    # A stale working copy of the evidence on the station cannot overrule its primary.
    (station / change_path).unlink()
    (station / LEDGER).unlink()
    commit_result(station, CHANGE)
    assert git(studio, "rev-parse", "HEAD").stdout == original
    assert git(station, "diff", "--name-only", "main..HEAD").stdout.splitlines() == ["AGENTS.md"]


def test_alias_release_recovers_index_and_working_copy(studio, monkeypatch):
    open_personal(studio)
    monkeypatch.setenv("AUTO_PM_AGENT", "codex")
    monkeypatch.setenv("AUTO_PM_SESSION_ID", "aabbcc")
    worktree(studio, "open", "self", "rescue", "--no-fetch")
    station = managed_worktree_path(studio) / "codex-aabbcc"
    write_project_file(station, "draft.txt", "staged edition\n")
    git(station, "add", "draft.txt")
    write_project_file(station, "draft.txt", "working edition\n")
    write_project_file(station, "other.txt", "untracked note\n")
    with monkeypatch.context() as other:
        other.setenv("AUTO_PM_SESSION_ID", "ddeeff")
        worktree(studio, "release", "codex-aabbcc", refused="不能回收")
        assert git(station, "show", ":draft.txt").stdout == "staged edition\n"
    worktree(studio, "release", "--self")
    assert not station.exists()
    ref, = git(studio, "for-each-ref", "--format=%(refname)", "refs/rescue/codex-aabbcc/").stdout.splitlines()
    assert git(studio, "show", ref + ":draft.txt").stdout == "working edition\n"
    assert git(studio, "show", ref + ":other.txt").stdout == "untracked note\n"
    assert git(studio, "show", ref + "^2:draft.txt").stdout == "staged edition\n"
    assert git(studio, "rev-parse", ref + "^1").stdout == git(studio, "rev-parse", "codex/rescue").stdout


def test_reclaim_requires_departed_holder_and_preserves_draft(studio, monkeypatch):
    open_personal(studio)
    alias = "codex-abcdef"
    station = managed_worktree_path(studio) / alias
    monkeypatch.setenv("AUTO_PM_STATION_STALE_HOURS", "0.000000001")
    with subprocess.Popen([sys.executable, "-I", "-c", "input()"], stdin=subprocess.PIPE) as holder:
        with monkeypatch.context() as agent:
            agent.setenv("AUTO_PM_AGENT", "codex")
            agent.setenv("AUTO_PM_SESSION_ID", "abcdef")
            agent.setenv("VSCODE_PID", str(holder.pid))
            worktree(studio, "open", "self", "stale", "--no-fetch")
            worktree(studio, "reclaim", "--stale", "--apply", refused="只由用户")
        write_project_file(station, "draft.txt", "preserved synthetic draft\n")
        try:
            worktree(studio, "reclaim", "--stale", "--apply")
            assert station.is_dir()
        finally:
            holder.communicate(input=b"\n", timeout=15)
    worktree(studio, "reclaim", "--stale")
    assert station.is_dir()
    worktree(studio, "reclaim", "--stale", "--apply")
    assert not station.exists()
    ref, = git(studio, "for-each-ref", "--format=%(refname)", f"refs/rescue/{alias}/").stdout.splitlines()
    assert git(studio, "show", ref + ":draft.txt").stdout == "preserved synthetic draft\n"


def test_release_keeps_ignored_private_input_out_of_git(studio):
    open_personal(studio)
    write_project_file(studio, ".gitignore", "private.note\n__pycache__/\n")
    git(studio, "add", ".gitignore")
    git(studio, "commit", "-qm", "Synthetic ignore rules")
    worktree(studio, "open", "codex-aaaaaa", "keep-private", "--no-fetch")
    station = managed_worktree_path(studio) / "codex-aaaaaa"
    note = write_project_file(station, "private.note", "local-only synthetic input\n")
    worktree(studio, "release", "codex-aaaaaa", refused="非缓存")
    assert note.read_text(encoding="utf-8") == "local-only synthetic input\n"
    assert not git(studio, "for-each-ref", "refs/rescue/").stdout
    note.rename(studio.parent / "saved.note")
    write_project_file(station, "__pycache__/fixture.pyc", "regenerable placeholder")
    worktree(studio, "release", "codex-aaaaaa")
    assert not station.exists()
