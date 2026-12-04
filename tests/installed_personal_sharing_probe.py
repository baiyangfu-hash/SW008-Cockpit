"""Exercise the installed cockpit with two isolated user profiles and one local Git remote."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import auto_pm
from auto_pm.ui.agent_handoff import installed_cli_argv

PID = "SW-2099-902"
PROJECT = PID + "_SharedDrawing"
FILE = PROJECT + "/drawing.md"
REQUEST = "REQ-SYNTHETIC-ALICE-902"
PRIVATE = "PRIVATE-ALICE-UNSHARED-902"
PRIVATE_CHANGE = "PRIVATE-UNSUBMITTED-CHANGE-902"
PUBLIC = "Shared drawing revision 2"
SPECS = "00_Obsidian_Base全局规范文件仓库"


def profile(directory: Path) -> dict[str, str]:
    directory.mkdir(parents=True)
    # Remove caller overrides that could point Git or the application at real user data.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AUTO_PM_"))}
    env.update(
        HOME=str(directory),
        USERPROFILE=str(directory),
        LOCALAPPDATA=str(directory / "local"),
        APPDATA=str(directory / "roaming"),
        XDG_DATA_HOME=str(directory / "data"),
        XDG_CONFIG_HOME=str(directory / "config"),
        XDG_STATE_HOME=str(directory / "state"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="file",
        GIT_TERMINAL_PROMPT="0",
        PYTHONUTF8="1",
    )
    # The product deliberately strips inherited GIT_* overrides for some operations.
    # Configure the same file-only protocol policy in this disposable user's config.
    (directory / ".gitconfig").write_text(
        "[user]\n name = Synthetic Tester\n email = synthetic@example.invalid\n"
        '[protocol]\n allow = never\n[protocol "file"]\n allow = always\n',
        encoding="utf-8",
    )
    return env


def run(args: list[str], cwd: Path, env: dict[str, str]) -> bytes:
    r = subprocess.run(args, cwd=cwd, env=env, capture_output=True, timeout=90)
    if r.returncode != 0:
        raise AssertionError(
            f"{args[:6]} exited {r.returncode}\n"
            + (r.stdout + r.stderr).decode("utf-8", errors="replace")
        )
    return r.stdout


def git(cwd: Path, env: dict[str, str], *args: str) -> bytes:
    return run(["git", *args], cwd, env)


def cli(root: Path, env: dict[str, str], *args: str) -> str:
    args = [sys.executable, "-I", "-X", "utf8", "-m", "auto_pm.ui.cli", "-w", str(root), *args]
    return run(args, root, env).decode("utf-8")


def select_checkout(root: Path, env: dict[str, str]) -> Path:
    # Call the exact registration API used by the desktop's folder selection. GUI driving
    # is covered separately; each subsequent CLI invocation below is a fresh process.
    source = (
        "import sys; from auto_pm.infrastructure.personal_workspace import register_personal_workspace; "
        "print(register_personal_workspace(sys.argv[1]))"
    )
    state = Path(
        run([sys.executable, "-I", "-X", "utf8", "-c", source, str(root)], root, env)
        .decode()
        .strip()
    )
    assert state.is_dir() and not state.is_relative_to(root), state
    return state


def seed(root: Path) -> None:
    project = root / PROJECT
    project.mkdir()
    (project / ".copier-answers.yml").write_text(
        json.dumps(
            {
                "project_id": PID,
                "project_name": "Shared Drawing",
                "stack": "python",
                "business_line": "SW",
            }
        ),
        encoding="utf-8",
    )
    (root / FILE).write_text("Shared drawing revision 1\n", encoding="utf-8")
    registry = root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [
                    {"project_id": PID, "project_root": PROJECT, "development_root": PROJECT}
                ],
            }
        ),
        encoding="utf-8",
    )
    specs = root / SPECS
    specs.mkdir()
    (specs / "drawing.md").write_text("# Synthetic standard\n", encoding="utf-8")
    (specs / "spec_registry.json").write_text(
        json.dumps(
            {
                "specs": {
                    "TEST-902": {
                        "domain": "python",
                        "lifecycle": "stable",
                        "version": "1.0.0",
                        "canonical_path": SPECS + "/drawing.md",
                    }
                }
            }
        ),
        encoding="utf-8",
    )


def verify_shared_objects(remote: Path, env: dict[str, str]) -> None:
    # Include commits/messages, trees/path names, blobs and annotated tags, including objects
    # that would not be found by searching only the current tree or the default branch.
    objects = git(remote, env, "cat-file", "--batch-all-objects", "--batch")
    assert PUBLIC.encode() in objects
    assert PRIVATE.encode() not in objects
    assert PRIVATE_CHANGE.encode() not in objects
    assert REQUEST.encode() not in objects


def verify(base: Path) -> dict[str, object]:
    package = Path(auto_pm.__file__).resolve()
    assert package.is_relative_to(Path(sys.prefix).resolve()), (
        f"installed product required: {package}"
    )
    alice = profile(base / "profile-A")
    bob = profile(base / "profile-B")
    remote = base / "team.git"
    git(base, alice, "init", "--bare", "--initial-branch=main", str(remote))
    a = base / "alice" / "project"
    b = base / "bob" / "project"
    for dest, env in [(a, alice), (b, bob)]:
        dest.parent.mkdir()
        git(base, env, "clone", "--no-local", str(remote), str(dest))
        if dest == a:
            seed(a)
            git(a, alice, "add", "--", PROJECT, SPECS, "SYS-2026-001_WorkspaceGovernance")
            git(a, alice, "commit", "-m", "Initial shared project")
            git(a, alice, "push", "origin", "main")
    baseline = git(remote, alice, "show-ref")
    private_a = select_checkout(a, alice)
    private_b = select_checkout(b, bob)
    assert private_a != private_b

    # Include a submitted scope: it exercises both the database and generated file-backed CHG/ledger.
    cli(
        a,
        alice,
        "pm",
        "plan",
        "--project-id",
        PID,
        "--request-id",
        REQUEST,
        "--objective",
        PRIVATE,
        "--acceptance",
        "drawing verified",
        "--kind",
        "iteration",
        "--scope",
        FILE,
        "--declared-dirty",
        FILE,
        "--risk",
        "synthetic only",
        "--non-goal",
        "no external service",
        "--adapter",
        "manual",
        "--approved-model",
        "synthetic",
        "--original-request",
        PRIVATE,
        "--safety-circuit",
        "否",
        "--check",
        "git diff --check => 0",
        "--rollback",
        "discard the synthetic revision",
    )
    a_drafts = json.loads(cli(a, alice, "pm", "drafts", "--project-id", PID))["drafts"]
    assert len(a_drafts) == 1 and a_drafts[0]["draft"]["request_id"] == REQUEST
    assert PRIVATE in json.dumps(a_drafts)
    created = cli(a, alice, "change", "create", "--pid", PID, "--domain", "SCPT", "--nature", "OPT",
                  "--scope", "MODULE", "--applicant", "Synthetic Alice", "--necessity", "Review one drawing",
                  "--background", PRIVATE_CHANGE)
    number = re.search(r"CHG-SCPT-\d{4}-\d+", created)
    assert number, created
    change_id = number.group()
    assert PRIVATE_CHANGE in cli(a, alice, "change", "show", change_id, "--pid", PID)
    portable_handoff = None
    if sys.platform == "win32" and (Path(sys.executable).parent / "python312._pth").is_file():
        # Simulate an Agent launched independently of the GUI on a PC with
        # neither a system Git nor the GUI's bundled Git on its PATH.
        shell_env = {**alice, "PATH": str(Path(os.environ["SystemRoot"]) / "System32")}
        assert shutil.which("git", path=shell_env["PATH"]) is None
        handoff = installed_cli_argv(str(a), str(a))
        assert str(Path(sys.executable).parent.parent / "trial_cli.py") in handoff
        status = json.loads(run([*handoff, "pm", "orient", PID, "--json"], base, shell_env))
        submitted, = status["planning_workflow"]
        assert submitted["request_id"] == REQUEST and submitted["revision"] == 1 and submitted["plan_hash"]
        assert submitted["next_action"] == "AWAIT_HUMAN_SCOPE_REVIEW"
        assert status["human_proof"]["status"] == "LEGACY_CONFIRMATION"
        assert status["agent_handoffs"] == {}
        marked_env = {**shell_env, "AUTO_PM_AGENT": "synthetic-unregistered"}
        note = json.loads(run([
            *handoff, "pm", "inbox", "note", "--project-id", PID, "--title", "Synthetic note",
            "--original-words", "Keep the identity of the calling terminal.",
        ], base, marked_env))
        assert note["note"]["recorded_by"] == "unknown-agent"
        portable_handoff = "PASS"
    assert git(remote, alice, "show-ref") == baseline, "Planning updated remote refs"
    changed = git(a, alice, "status", "--porcelain", "--ignored", "--untracked-files=all")
    assert not changed, f"Private files in checkout: {changed!r}"
    assert not json.loads(cli(b, bob, "pm", "drafts", "--project-id", PID))["drafts"]

    (a / FILE).write_text(PUBLIC + "\n", encoding="utf-8")
    git(a, alice, "add", "--", FILE)
    git(a, alice, "commit", "-m", "Share drawing revision 2")
    git(a, alice, "push", "origin", "main")
    assert git(remote, alice, "for-each-ref", "--format=%(refname)").splitlines() == [
        b"refs/heads/main"
    ]
    assert git(remote, alice, "diff", "--name-only", "HEAD~", "HEAD").decode().splitlines() == [
        FILE
    ]
    git(b, bob, "pull", "--ff-only")
    assert (b / FILE).read_text(encoding="utf-8").strip() == PUBLIC
    assert change_id not in cli(b, bob, "change", "list", PID)
    assert PRIVATE_CHANGE in cli(a, alice, "change", "show", change_id, "--pid", PID)
    assert not json.loads(cli(b, bob, "pm", "drafts", "--project-id", PID))["drafts"]
    assert a_drafts == json.loads(cli(a, alice, "pm", "drafts", "--project-id", PID))["drafts"]
    verify_shared_objects(remote, alice)

    # Team tools stay available on explicit opt-in; a distinct public claim cannot copy private scope.
    cli(
        a,
        alice,
        "claim",
        "open",
        "SYNTHETIC-TEAM-902",
        "--paths",
        FILE,
        "--goal",
        "Public team coordination",
        "--as",
        "synthetic-reviewer",
    )
    shared_claim = git(
        remote, alice, "show", "-s", "--format=%B", "refs/heads/claims/SYNTHETIC-TEAM-902"
    )
    assert b"Public team coordination" in shared_claim
    verify_shared_objects(remote, alice)
    return {
        "result": "PASS",
        "package": str(package),
        "profiles": 2,
        "clones": 2,
        "private_scope_survived_reopen": True,
        "colleague_drafts": 0,
        "explicit_change_private_after_pull": change_id,
        "private_markers_in_remote_objects": 0,
        "shared_paths": [FILE],
        "explicit_public_claim": "PASS",
        "portable_agent_handoff_without_system_git": portable_handoff,
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=sys.argv[1], prefix="sw008-sharing-") as directory:
        print(json.dumps(verify(Path(directory).resolve()), ensure_ascii=True))
