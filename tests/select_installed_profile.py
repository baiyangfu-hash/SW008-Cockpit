"""Select the wheel checks from the actual changes in a same-repository pull request."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

COMPLETION = {
    "auto_pm/domain/change/change_service.py",
    "auto_pm/domain/change/parser.py",
    "auto_pm/domain/change/status_journal.py",
    "auto_pm/application/change_facade.py",
    "auto_pm/ui/change_transition.py",
    "auto_pm/ui/contracts/dto/change_dto.py",
    "auto_pm/ui/cli/change.py",
    "auto_pm/ui/qml/bridges/change_bridge.py",
    "auto_pm/ui/qml/components/ChangeDetailPanel.qml",
    "auto_pm/ui/qml/views/ChangeCenterView.qml",
    "auto_pm/ui/qml/views/workspace/WsChangeTab.qml",
    "tests/unit_portable/test_change_completion.py",
    "tests/mission_completion_fixture.py",
    "tests/test_mission_completion.py",
    "tests/installed_completion_probe.py",
}
RELEASE = {
    "auto_pm/application/core/release_deploy.py",
    "auto_pm/application/core/release_deploy_check.py",
    "auto_pm/application/core/release_ledger.py",
    "auto_pm/application/core/release_ops.py",
    "auto_pm/application/core/release_ship.py",
    "auto_pm/application/core/release_wiring.py",
    "auto_pm/ui/cli/release.py",
    "tests/release_recovery_fixture.py",
    "tests/unit_portable/test_release_recovery_deploy.py",
    "tests/unit_portable/test_release_recovery_gate.py",
    "tests/unit_portable/test_release_recovery_pointers.py",
    "tests/unit_portable/test_release_recovery_prepared.py",
    "tests/unit_portable/test_release_recovery_receipt.py",
    "tests/unit_portable/test_release_recovery_status.py",
    "tests/installed_release_probe.py",
}


def changed_profile(paths: set[str]) -> str:
    changes = paths - {"README.md"}
    if changes and changes <= COMPLETION:
        return "completion"
    if changes and changes <= RELEASE:
        return "release"
    return "full"


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=30,
    ).stdout


def select(repo: Path, environment: dict[str, str]) -> tuple[str, str]:
    if environment.get("GITHUB_EVENT_NAME") != "pull_request":
        return "full", "Only pull requests may use focused acceptance"
    try:
        event = json.loads(Path(environment["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        pr = event["pull_request"]
        base, head = pr["base"], pr["head"]
        repository = environment["GITHUB_REPOSITORY"]
        if any(side["repo"]["full_name"] != repository for side in (base, head)):
            return "full", "External pull request"
        if not all(re.fullmatch(r"[0-9a-f]{40}", side["sha"]) for side in (base, head)):
            return "full", "Commit identifiers unavailable"
        # Checkout is either the reported head or GitHub's merge of these exact revisions.
        checkout, *parents = git(repo, "rev-list", "--parents", "-1", "HEAD").decode("ascii").split()
        if checkout != head["sha"] and parents != [base["sha"], head["sha"]]:
            return "full", "Checkout differs from the pull request revisions"
        raw = git(repo, "diff", "--raw", "--no-renames", "-z", f"{base['sha']}...{head['sha']}", "--")
        records = raw.decode("utf-8").split("\0")
        if records.pop() != "" or len(records) % 2:
            return "full", "Unrecognized diff record"
        paths = set()
        for metadata, name in zip(records[::2], records[1::2], strict=True):
            if not metadata.startswith(":"):
                return "full", "Unrecognized diff record"
            old_mode, new_mode, _, _, status = metadata[1:].split()
            regular = new_mode in {"100644", "100755"}
            if not regular or not ((status == "A" and old_mode == "000000") or
                                   (status == "M" and old_mode == new_mode)):
                return "full", "Change includes a deletion, type change or mode change"
            paths.add(name)
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        return "full", "Could not establish the pull request changes"
    return changed_profile(paths), f"Classified {len(paths)} changed paths"


def main() -> None:
    repo = Path(__file__).resolve().parents[1]
    profile, reason = select(repo, dict(os.environ))
    # Keep requiring the release probe if a later candidate removes a previously shipped file.
    # No source code or mutable branch names are used to establish its history.
    try:
        release_required = bool(git(repo, "rev-list", "-1", "HEAD", "--", "tests/installed_release_probe.py").strip())
    except (OSError, subprocess.SubprocessError):
        profile, reason, release_required = "full", "Probe history unavailable", True
    print(f"Installed wheel profile {profile} ({reason}). Release probe in history: {release_required}")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write(f"profile={profile}\nrequire_release={str(release_required).lower()}\n")


if __name__ == "__main__":
    main()
