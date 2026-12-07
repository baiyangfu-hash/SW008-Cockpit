"""Operate the ten remaining A-class entries through an installed CLI on synthetic workspaces."""
import json
import os

import pytest

from auto_pm.domain.spec.core.vault import LEGACY_VAULT_DIR
from test_m1_hooks import add_team_projects, git, open_personal, root as root, workspace_cli

PID = "SW-2099-911"
OTHER = "SW-2099-912"


def invoke(root, *args, refusal=None):
    answer = workspace_cli(root, *map(str, args))
    if refusal is None:
        assert answer.exit_code == 0, (answer.output, repr(answer.exception))
    else:
        assert answer.exit_code and refusal in answer.output, (answer.output, repr(answer.exception))
    return answer.output


@pytest.fixture
def ordinary(root, monkeypatch):
    from auto_pm.application.core.lease_handover_service import AGENT_MARKERS

    for marker in list(os.environ):
        if marker in AGENT_MARKERS or marker.startswith(("CODEX_", "CLAUDE", "AUTO_PM_")):
            monkeypatch.delenv(marker)
    monkeypatch.chdir(root)
    git(root, "branch", "-M", "main")
    open_personal(root)
    return root


def test_constraint_guard_heal_and_file_workflow(ordinary, tmp_path):
    file = ordinary / "sample.txt"
    file.write_bytes(b"\xef\xbb\xbf" * 2 + b"text")
    invoke(ordinary, "constraint", "guard", file)
    invoke(ordinary, "constraint", "heal", "--file", file)
    assert file.read_bytes().lstrip(b"\xef\xbb\xbf") == b"text" and file.read_bytes().count(b"\xef\xbb\xbf") < 2
    invoke(ordinary, "workflow", "run", "file-modify", "--file", file)
    record, = json.loads(invoke(ordinary, "workflow", "history", "--json"))
    assert record["steps_completed"] == 2 and record["status"] == "success"
    outside = tmp_path / "other.txt"
    outside.write_bytes(b"\xef\xbb\xbf" * 2 + b"retain")
    before = outside.read_bytes()
    for args in (("constraint", "guard"), ("constraint", "heal", "--file"), ("workflow", "run", "file-modify", "--file")):
        invoke(ordinary, *args, outside, refusal="workspace 外")
    assert outside.read_bytes() == before
    assert json.loads(invoke(ordinary, "workflow", "history", "--json")) == [record]


def test_session_output_and_archive_share_one_project(root, monkeypatch):
    monkeypatch.chdir(root)
    add_team_projects(root, PID, OTHER)
    left, right = (root / f"{pid}_Synthetic" for pid in (PID, OTHER))
    source = left / f"PM_SESSION_{PID}.md"
    source.write_text("## 2. Current Focus\nMy focus\n## 6. 实施\nFirst step\n", encoding="utf-8")
    before = source.read_bytes()
    for command, options in (("view", ["--output"]), ("archive", ["--section", "6", "--archive-file"])):
        invoke(root, "pm-session", command, "--project-id", PID, *options, right / "other.md", refusal="归属")
    assert not (right / "other.md").exists() and source.read_bytes() == before
    invoke(root, "pm-session", "view", "--project-id", PID, "--output", left / "view.md")
    assert "My focus" in (left / "view.md").read_text(encoding="utf-8")
    invoke(root, "pm-session", "archive", "--section", "6", "--project-id", PID, "--archive-file", left / "archive.md")
    assert "First step" in (left / "archive.md").read_text(encoding="utf-8")
    assert "First step" not in source.read_text(encoding="utf-8")
    assert source.with_suffix(".md.bak_archive").read_bytes() == before


@pytest.mark.parametrize("args", [("check", "--fix", "--check-id", "SHC-002"), ("index",),
                                    ("frontmatter", "--fix"), ("sync",)])
def test_spec_writes_resolve_workspace_and_check_real_source(ordinary, tmp_path, args):
    alternate = tmp_path / "unrelated"
    alternate.mkdir()
    invoke(ordinary, "spec", *args, "-w", alternate, refusal="原控制根")
    invoke(ordinary, "spec", *args, refusal="spec_registry.json")
    folder = ordinary / LEGACY_VAULT_DIR
    folder.mkdir()
    spec = folder / "PM-001.md"
    spec.write_text("# Synthetic specification\n", encoding="utf-8")
    data = {"version": "1.0", "specs": {"PM-001": {"canonical_path": f"{folder.name}/{spec.name}",
            "title": "Synthetic", "number": "001", "version": "1.0", "domain": "pm", "lifecycle": "stable"}}}
    (folder / "spec_registry.json").write_text(json.dumps(data), encoding="utf-8")
    output = workspace_cli(ordinary, "spec", *args)
    if args[0] == "sync" and output.exit_code == 1:
        assert "健康自检汇总" in output.output and "需要整改" in output.output
    else:
        assert output.exit_code == 0, (output.output, repr(output.exception))
    if args[0] in ("index", "sync"):
        assert (folder / "00_INDEX_全局规范索引.md").is_file()
    if args[0] == "frontmatter":
        assert "spec_id:" in spec.read_text(encoding="utf-8")


def test_pr_open_checks_the_actual_root_before_any_remote(ordinary, tmp_path):
    other = tmp_path / "wrong-root"
    other.mkdir()
    git(other, "init", "-q")
    invoke(other, "--control-root", ordinary, "pr", "open", "codex", "one",
           "--task-card", "card.md", "--no-fetch", refusal="原控制根")
    invoke(ordinary, "pr", "open", "codex", "one", "--task-card", "card.md",
           "--no-fetch", refusal="没有登记的工位")

def test_pr_preview_from_real_station_and_synthetic_scope_judge(ordinary):
    from auto_pm.infrastructure.control_root_guard import managed_worktree_path

    card = ordinary / "card.md"
    card.write_text("# Synthetic scope\n> 安全回路：否\n> 路径根：.\n> 隔离基线：WORKTREE\n"
                    "| 路径 | 基线状态 |\n|---|---|\n| `note.txt` | 计划新增 |\n", encoding="utf-8")
    judge = ordinary / "reviews/tools/pr_scope_check.py"
    judge.parent.mkdir(parents=True)
    judge.write_text(
        "import argparse, os, subprocess\n"
        "p = argparse.ArgumentParser()\n"
        "for flag in ('--base', '--head', '--repo'): p.add_argument(flag, required=True)\n"
        "a = p.parse_args()\n"
        "files = subprocess.check_output(['git','-C',a.repo,'diff','--name-only',a.base,a.head],text=True).splitlines()\n"
        "raise SystemExit(0 if files == ['note.txt'] and 'note.txt' in os.environ['PR_BODY'] else 1)\n",
        encoding="utf-8",
    )
    git(ordinary, "add", "card.md", "reviews")
    git(ordinary, "commit", "-qm", "Synthetic scope")
    bare = ordinary.parent / "team.git"
    git(ordinary, "init", "--bare", str(bare))
    git(ordinary, "remote", "add", "origin", str(bare))
    git(ordinary, "push", "-u", "origin", "main")
    invoke(ordinary, "claim", "open", "example", "--as", "codex", "--paths", "note.txt", "--goal", "Synthetic note")
    refs_before = git(bare, "show-ref").stdout
    invoke(ordinary, "worktree", "open", "codex", "example", "--no-fetch")
    station = managed_worktree_path(ordinary) / "codex"
    (station / "note.txt").write_text("Synthetic", encoding="utf-8")
    git(station, "add", "note.txt")
    git(station, "commit", "-qm", "CHG-SCPT-2099-911 Synthetic note")
    args = ("pr", "open", "codex", "example", "--task-card", "card.md", "--no-fetch", "--dry-run")
    assert "note.txt" in invoke(ordinary, *args)
    (station / "extra.txt").write_text("Synthetic", encoding="utf-8")
    git(station, "add", "extra.txt")
    git(station, "commit", "-qm", "CHG-SCPT-2099-911 Synthetic extra")
    invoke(ordinary, *args, refusal="越界检查不通过")
    assert git(bare, "show-ref").stdout == refs_before


def test_team_session_reuses_default_archive_without_crossing_projects(root):
    from auto_pm.application.core.pm_session_service import ARCHIVE_DIR_NAME, ARCHIVE_DIR_PARENT

    add_team_projects(root, PID, OTHER)
    left, right = (root / f"{pid}_Synthetic" for pid in (PID, OTHER))
    source = left / f"PM_SESSION_{PID}.md"
    source.write_text("## 5. Plans\nFirst note\n## 6. Work\nSecond note\n", encoding="utf-8")
    archive = left / ARCHIVE_DIR_PARENT / ARCHIVE_DIR_NAME / f"PM_SESSION_{PID}_archive_auto.md"
    cmd = ("pm-session", "archive", "--project-id", PID, "--section")
    invoke(root, *cmd, "5")
    first = archive.read_bytes()
    assert b"First note" in first
    invoke(root, *cmd, "6")
    assert first.rstrip() in archive.read_bytes() and b"Second note" in archive.read_bytes()
    assert b"Second note" not in source.read_bytes()

    foreign = right / ARCHIVE_DIR_PARENT / ARCHIVE_DIR_NAME / f"PM_SESSION_{OTHER}_archive_auto.md"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("# Existing team archive\n", encoding="utf-8")
    source.write_text("## 5. Plans\nThird note\n", encoding="utf-8")
    backup = source.with_suffix(".md.bak_archive")
    watched = (source, backup, archive, foreign)
    before = [path.read_bytes() for path in watched]
    invoke(root, *cmd, "5", "--archive-file", foreign, refusal="归属")
    assert [path.read_bytes() for path in watched] == before


def test_existing_versioned_archive_beside_legacy_session_is_not_a_project(root):
    add_team_projects(root, PID)
    project = root / f"{PID}_Synthetic"
    (project / ".copier-answers.yml").unlink()
    source = project / f"PM_SESSION_{PID}.md"
    source.write_text("## 6. Work\nNew note\n", encoding="utf-8")
    old = project / f"PM_SESSION_{PID}_archive_V0.6.0.md"
    old.write_text("# Historical archive\nPrevious note\n", encoding="utf-8")
    invoke(root, "pm-session", "archive", "--project-root", project, "--section", "6", "--archive-file", old)
    text = old.read_text(encoding="utf-8")
    assert text.startswith("# Historical archive\nPrevious note\n") and text.count("New note") == 1
    assert "New note" not in source.read_text(encoding="utf-8")
