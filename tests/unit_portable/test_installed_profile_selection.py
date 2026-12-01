import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "select_installed_profile.py"
spec = importlib.util.spec_from_file_location("installed_profile", SCRIPT)
assert spec and spec.loader
profile = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profile)


@pytest.mark.parametrize(("paths", "expected"), [
    ({"auto_pm/domain/change/change_service.py", "tests/installed_completion_probe.py", "README.md"}, "completion"),
    ({"auto_pm/application/core/release_ops.py", "tests/installed_release_probe.py", "README.md"}, "release"),
    ({"auto_pm/domain/change/change_service.py", "auto_pm/application/core/release_ops.py"}, "full"),
    ({"README.md"}, "full"),
    ({"auto_pm/domain/change/change_service.py", "auto_pm/application/core/pm_facade_service.py"}, "full"),
    ({"auto_pm/application/core/release_ops.py", "tests/test_installed_product.py"}, "full"),
    ({"auto_pm/application/core/release_ops.py", ".github/workflows/standalone.yml"}, "full"),
    ({"auto_pm/application/core/release_ops.py", "tests/select_installed_profile.py"}, "full"),
    (set(), "full"),
])
def test_profile_allowlists(paths, expected):
    assert profile.changed_profile(paths) == expected


def test_live_pr_diff_and_forced_full(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    def git(*args):
        result = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True, check=True)
        return result.stdout.strip()

    git("init")
    git("config", "user.email", "synthetic@example.invalid")
    git("config", "user.name", "Synthetic")
    product = checkout / "auto_pm/ui/cli/release.py"
    product.parent.mkdir(parents=True)
    product.write_text("", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    product.write_text("# synthetic\n", encoding="utf-8")
    git("commit", "-am", "release")
    head = git("rev-parse", "HEAD")
    event = tmp_path / "event.json"
    repo = "example/synthetic"
    env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": repo}

    def write_event(head_sha, head_repo=repo):
        event.write_text(json.dumps({"pull_request": {
            "base": {"repo": {"full_name": repo}, "sha": base},
            "head": {"repo": {"full_name": head_repo}, "sha": head_sha},
        }}), encoding="utf-8")

    write_event(head)
    assert profile.select(checkout, env)[0] == "release"
    for event_type in ("push", "workflow_dispatch"):
        assert profile.select(checkout, {**env, "GITHUB_EVENT_NAME": event_type})[0] == "full"
    write_event(head, "fork/synthetic")
    assert profile.select(checkout, env)[0] == "full"
    write_event("f" * 40)
    assert profile.select(checkout, env)[0] == "full"

    # An unrelated descendant contains both reported revisions but is not the candidate.
    write_event(head)
    git("commit", "--allow-empty", "-m", "another commit")
    assert profile.select(checkout, env)[0] == "full"

    # GitHub's test merge has exactly the event base and head as parents.
    git("checkout", "-B", "synthetic-merge", base)
    git("merge", "--no-ff", "--no-edit", head)
    assert profile.select(checkout, env)[0] == "release"
    git("checkout", "-f", "-B", "synthetic-changes", head)

    # Deleting an otherwise allowed file always requires all installed checks.
    git("rm", "auto_pm/ui/cli/release.py")
    git("commit", "-m", "delete")
    write_event(git("rev-parse", "HEAD"))
    assert profile.select(checkout, env)[0] == "full"

    # Test file modes in Git's index; this also works without Windows symlink privilege.
    for mode in ("100755", "120000"):
        git("checkout", "-f", "-B", "synthetic-changes", head)
        blob = git("rev-parse", f"{head}:auto_pm/ui/cli/release.py")
        git("update-index", "--cacheinfo", f"{mode},{blob},auto_pm/ui/cli/release.py")
        git("commit", "-m", "change mode")
        write_event(git("rev-parse", "HEAD"))
        assert profile.select(checkout, env)[0] == "full"

    git("checkout", "-f", "-B", "synthetic-changes", head)
    # A rename from release code into a shared path includes both the removal and addition.
    product.rename(checkout / "shared.py")
    git("add", "-A")
    git("commit", "-m", "move")
    write_event(git("rev-parse", "HEAD"))
    assert profile.select(checkout, env)[0] == "full"
    event.write_text("{}", encoding="utf-8")
    assert profile.select(checkout, env)[0] == "full"


def test_filename_cannot_add_an_allowlisted_record(tmp_path, monkeypatch):
    base, head = "a" * 40, "b" * 40
    event = tmp_path / "event.json"
    repo = "example/synthetic"
    event.write_text(json.dumps({"pull_request": {
        "base": {"repo": {"full_name": repo}, "sha": base},
        "head": {"repo": {"full_name": repo}, "sha": head},
    }}), encoding="utf-8")
    env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": repo}
    # Newlines, quotes, and a GitHub output assignment are all part of a single filename.
    name = b'tests/installed_release_probe.py\nREADME.md\n"profile=release"'
    raw = b":000000 100644 0000000 abc1234 A\0" + name + b"\0"
    monkeypatch.setattr(profile, "git", lambda repo, cmd, *rest: head.encode() if cmd == "rev-list" else raw)
    assert profile.select(tmp_path, env)[0] == "full"
