"""Prepare synthetic v1.3.5 data and verify the native clipboard replay."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

BASELINE = "19c6b2e7044a15b9d586b01f758740e403f458ec"
SCHEMA = "agent-onboard.v1"
REGISTRY_PATH = "SYS-2026-001_WorkspaceGovernance/workspace_registry.json"
REFUSAL_REASON = (
    f"Workspace Registry 不存在: {REGISTRY_PATH}"
    "（个人单工程请先运行 `auto-pm -w <工程目录> studio open` 绑定个人工作区，或在桌面端选择该工程目录）"
)
NOTES = {
    "a": ("Cockpit 62 fixture note A", "合成原话 A：只核对原账本交接，不发起任务。"),
    "b1": ("Cockpit 62 fixture note B1", "合成原话 B1：验证另一份登记的原始记录。"),
}
PROJECT_DIRS = {"a": "Engineering sample A", "b1": "Engineering sample B1"}
NOTE_KEYS = ("note_id", "request_id")


class CheckFailed(Exception):
    """A fixture assertion failed without exposing raw product output."""


def require(condition, message):
    if not condition:
        raise CheckFailed(message)


def unique_keys(pairs):
    payload = {}
    for key, value in pairs:
        if key in payload:
            raise ValueError("Duplicate JSON object key")
        payload[key] = value
    return payload


def read_json(text, stage):
    try:
        payload = json.loads(text, object_pairs_hook=unique_keys)
    except (TypeError, ValueError):
        raise CheckFailed(f"{stage}: expected structured JSON") from None
    require(isinstance(payload, dict), f"{stage}: expected a JSON object")
    return payload


def json_file(path):
    return read_json(path.read_text(encoding="utf-8-sig"), path.name)


def save_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def save_evidence(path, evidence):
    pending = path.with_suffix(".pending")
    save_json(pending, evidence)
    pending.replace(path)


def parse_clipboard(text):
    last_line = next((line for line in reversed(text.splitlines()) if line.strip()), "")
    try:
        argv = json.loads(last_line)
    except ValueError:
        raise CheckFailed("Clipboard last nonblank line is not a JSON argument array") from None
    require(
        isinstance(argv, list) and bool(argv)
        and all(isinstance(arg, str) and arg and not any(c in arg for c in "\0\r\n") for arg in argv),
        "Invalid clipboard argument array",
    )
    return argv


def application_profile(scratch, profile):
    return str(scratch / f"profile-{profile}" / "Local")


def installed_argv(bundle, project):
    return [
        str(bundle / "runtime" / "python.exe"),
        "-I", "-B", "-X", "utf8", str(bundle / "trial_cli.py"),
        "--workspace", str(project), "--control-root", str(project),
    ]


def prepare_registration(scratch, bundle, profile, evidence):
    from auto_pm.application.core.agent_onboard_service import AgentOnboardService
    from auto_pm.application.core.project_git_conversion import (
        convert_git_binding,
        preview_git_conversion,
    )
    from auto_pm.infrastructure.personal_workspace import register_personal_workspace

    project = scratch / PROJECT_DIRS[profile]
    project.mkdir()
    (project / "README.md").write_text("Synthetic cockpit handoff fixture.\n", encoding="utf-8")
    slot = register_personal_workspace(project)
    require(convert_git_binding(preview_git_conversion(project)) == slot, "Original registration changed")
    project_id = f"LOCAL-{slot.name[:16].upper()}"
    prefix = installed_argv(bundle, project)
    handoff = AgentOnboardService(project).build_handoff(project_id, cli_argv=prefix)
    title, words = NOTES[profile]
    output = run(
        [*prefix, "pm", "inbox", "note", "--project-id", project_id,
         "--title", title, "--original-words", words],
        os.environ.copy(), project, 0, f"synthetic_note_{profile}", evidence=evidence,
    )
    note = output.get("note")
    require(
        output.get("schema_version") == "pm-inbox-note.v1"
        and output.get("created") is True
        and isinstance(note, dict)
        and note.get("project_id") == project_id
        and note.get("original_words") == words
        and isinstance(note.get("note_id"), str)
        and re.fullmatch(rf"NOTE-{re.escape(project_id)}-\d{{4,}}", note["note_id"])
        and isinstance(note.get("request_id"), str)
        and re.fullmatch(r"NOTE-REQ-[0-9a-f]{32}", note["request_id"]),
        "Synthetic note receipt is incomplete or belongs to another project",
    )
    return {
        "project_id": project_id, "binding_identity": handoff["binding_identity"],
        **{key: note[key] for key in NOTE_KEYS},
    }, handoff["command"]


def prepare(scratch, bundle):
    from auto_pm.application.core.studio_state_service import require_owner_session
    from auto_pm.infrastructure.studio_journal import StudioStateError

    build = json_file(bundle / "build.json")
    require(
        build.get("product_version") == "1.3.5" and build.get("packaging_commit") == BASELINE,
        "Unexpected baseline build identity",
    )
    evidence_path = scratch / "evidence.json"
    evidence = {"preparation": {}, "checks": {}, "snapshots": {}}
    try:
        require_owner_session()
    except StudioStateError:
        evidence["preparation"]["owner_session"] = "required"
        save_evidence(evidence_path, evidence)
        raise CheckFailed("Synthetic fixture setup requires an authorized owner session") from None
    evidence["preparation"]["owner_session"] = "confirmed"

    profile_a = application_profile(scratch, "a")
    require(os.environ.get("LOCALAPPDATA") == profile_a, "Fixture setup must start in profile A")
    registrations = {}
    try:
        for profile in ("a", "b1"):
            check = evidence["preparation"][profile] = {"process_exit_code": None, "passed": False}
            os.environ["LOCALAPPDATA"] = application_profile(scratch, profile)
            try:
                registration, argv = prepare_registration(scratch, bundle, profile, check)
                registrations[profile] = registration
                check["passed"] = True
            finally:
                save_evidence(evidence_path, evidence)
    finally:
        os.environ["LOCALAPPDATA"] = profile_a
    require(all(registrations["a"][key] != registrations["b1"][key] for key in registrations["a"]),
            "Synthetic A and B1 identifiers must differ")
    save_json(scratch / "expected.json", {**registrations, "b1_argv": argv})


def run(argv, env, cwd, expected_exit, stage, forbidden=(), evidence=None):
    try:
        result = subprocess.run(
            argv, env=env, cwd=cwd, capture_output=True, encoding="utf-8",
            errors="strict", timeout=60, check=False, shell=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise CheckFailed(f"{stage}: process launch, timeout or output decoding failure") from None
    if evidence is not None:
        evidence["process_exit_code"] = result.returncode
    require(result.returncode == expected_exit, f"{stage}: unexpected process exit {result.returncode}")
    if forbidden:
        for value in forbidden:
            require(value not in result.stdout and value not in result.stderr, f"{stage}: synthetic data disclosed")
        require(not result.stderr.strip(), f"{stage}: unexpected stderr")
    return read_json(result.stdout, stage)


def validate_argv(argv, expected, bundle, project):
    identity = expected["binding_identity"]
    require(
        isinstance(identity, str) and re.fullmatch("[0-9a-f]{24}", identity),
        "Fixture registration digest has an unexpected format",
    )
    require(
        len(argv) == 17 and argv[1:5] == ["-I", "-B", "-X", "utf8"]
        and argv[6] == "--workspace" and argv[8] == "--control-root"
        and argv[10:] == ["agent", "onboard", "--project-id", expected["project_id"],
                          "--expect-identity", identity, "--json"],
        "Copied command differs from the fixed v1.3.5 onboard contract",
    )
    for index, path in {
        0: bundle / "runtime" / "python.exe", 5: bundle / "trial_cli.py",
        7: project, 9: project,
    }.items():
        raw = Path(argv[index])
        require(raw.is_absolute() and raw.resolve(strict=True) == path.resolve(strict=True),
                "Copied command targets another installation or project")


def validate_original(result, expected, project, evidence=None):
    identity = result.get("project")
    boundary = result.get("read_boundary")
    require(
        result.get("schema_version") == SCHEMA
        and result.get("ok") is True and result.get("read_only") is True
        and result.get("zero_orders") is False and result.get("handoff_source") == "ledger"
        and isinstance(identity, dict)
        and identity.get("project_id") == expected["project_id"]
        and identity.get("binding_identity") == expected["binding_identity"]
        and identity.get("source") == "personal-workspace"
        and identity.get("managed_git") is True,
        "Positive control did not resolve the selected personal ledger and its registration",
    )
    for key in ("workspace_root", "control_root", "project_root"):
        value = identity.get(key)
        require(isinstance(value, str) and Path(value).is_absolute()
                and Path(value).resolve(strict=True) == project,
                "Positive control returned another root")
    pointers = result.get("resume_pointers")
    expected_note = {key: expected[key] for key in NOTE_KEYS}
    notes = pointers.get("open_notes") if isinstance(pointers, dict) else None
    note_matched = notes == [expected_note]
    if evidence is not None:
        evidence["binding_and_project_match"] = True
        evidence["open_notes_count"] = len(notes) if isinstance(notes, list) else None
        evidence["unique_row_dual_id_match"] = note_matched
    require(note_matched, "Positive control must return both expected IDs on the same, unique open note")
    require(
        isinstance(boundary, dict)
        and boundary.get("ledger_present") is True
        and boundary.get("mode") == "ephemeral_temp_snapshot_cleaned"
        and boundary.get("workspace_and_ledger_mutated") is False
        and boundary.get("ephemeral_temp_snapshot_cleaned") is True,
        "Positive control must confirm the original ledger read and temporary snapshot cleanup",
    )


def validate_refusal(result, evidence=None):
    reason = result.get("reason")
    if evidence is not None:
        evidence["refusal"] = (
            {"reason": "missing_registration", "registry_path": REGISTRY_PATH}
            if reason == REFUSAL_REASON else {"reason": "unexpected_or_missing"}
        )
    require(
        set(result) == {"schema_version", "ok", "reason"}
        and result.get("schema_version") == SCHEMA
        and result.get("ok") is False
        and reason == REFUSAL_REASON,
        "Cross-profile command did not yield the exact v1.3.5 missing-registration response",
    )


def file_hash(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def raise_walk_error(error):
    raise error


def snapshot(scratch):
    roots = {
        "project_a": scratch / PROJECT_DIRS["a"],
        "project_b1": scratch / PROJECT_DIRS["b1"],
        "profile_a": scratch / "profile-a",
        "profile_b0": scratch / "profile-b0",
        "profile_b1": scratch / "profile-b1",
        "temporary": scratch / "process-temp",
    }
    state = {}
    for label, root in roots.items():
        require(root.is_dir() and not root.is_symlink()
                and not getattr(root.lstat(), "st_file_attributes", 0) & 0x400,
                f"Snapshot root unavailable: {label}")
        entries = []
        for parent, dirs, files in os.walk(root, onerror=raise_walk_error):
            dirs.sort()
            files.sort()
            for name in dirs + files:
                path = Path(parent, name)
                relative = path.relative_to(root).as_posix()
                metadata = path.lstat()
                require(
                    not path.is_symlink() and not getattr(metadata, "st_file_attributes", 0) & 0x400,
                    f"Unexpected link or junction in snapshot: {label}",
                )
                if name in dirs:
                    entries.append([relative, "directory"])
                else:
                    require(path.is_file(), f"Unexpected non-file in snapshot: {label}")
                    digest = file_hash(path)
                    after = path.stat()
                    require(
                        (metadata.st_size, metadata.st_mtime_ns) == (after.st_size, after.st_mtime_ns),
                        f"Concurrent file change in snapshot: {label}",
                    )
                    entries.append([relative, "file", digest, metadata.st_size, metadata.st_mtime_ns])
        state[label] = entries
    return state


def snapshot_difference(scratch, previous):
    current = snapshot(scratch)
    differences = {}
    for label, before in previous.items():
        names_before = {entry[0]: entry[1:] for entry in before}
        names_after = {entry[0]: entry[1:] for entry in current[label]}
        common = names_before.keys() & names_after.keys()
        counts = {
            "added": len(names_after.keys() - names_before.keys()),
            "removed": len(names_before.keys() - names_after.keys()),
            "changed": sum(names_before[name] != names_after[name] for name in common),
        }
        if any(counts.values()):
            differences[label] = counts
    return differences


def assert_snapshot(scratch, previous, stage, evidence=None):
    try:
        differences = snapshot_difference(scratch, previous)
    except (CheckFailed, OSError):
        if evidence is not None:
            evidence[stage] = {"unchanged": False, "snapshot_unavailable": True}
        raise
    if evidence is not None:
        evidence[stage] = {"unchanged": not differences, "differences": differences}
    require(not differences, f"{stage}: persistent changes or leftover temporary files")


def baseline_snapshot(scratch):
    state = snapshot(scratch)
    for profile in ("a", "b1"):
        require(
            any(entry[0].endswith("/continuity.db") and entry[1] == "file"
                for entry in state[f"profile_{profile}"]),
            f"Snapshot did not include the continuity ledger for profile {profile}",
        )
    require(state["profile_b0"] == [["Local", "directory"]], "B0 is not a clean application profile")
    save_json(scratch / "before.json", state)


def record_copy_snapshot(scratch):
    evidence_path = scratch / "evidence.json"
    evidence = json_file(evidence_path)
    try:
        assert_snapshot(scratch, json_file(scratch / "before.json"), "after_native_copy",
                        evidence["snapshots"])
    finally:
        save_evidence(evidence_path, evidence)


def redacted_argv(profile):
    return [
        "<bundle>/runtime/python.exe", "-I", "-B", "-X", "utf8", "<bundle>/trial_cli.py",
        "--workspace", f"<project:{profile}>", "--control-root", f"<project:{profile}>",
        "agent", "onboard", "--project-id", f"<project-id:{profile}>",
        "--expect-identity", "<binding-digest>", "--json",
    ]


def verify(scratch, bundle):
    expected = json_file(scratch / "expected.json")
    previous = json_file(scratch / "before.json")
    evidence_path = scratch / "evidence.json"
    evidence = json_file(evidence_path)
    copy_snapshot = evidence["snapshots"].get("after_native_copy", {})
    require(copy_snapshot.get("unchanged") is True, "Missing unchanged post-copy snapshot")
    projects = {profile: (scratch / name).resolve(strict=True) for profile, name in PROJECT_DIRS.items()}
    clipboard = (scratch / "clipboard.txt").read_text(encoding="utf-8-sig")
    a_argv = parse_clipboard(clipboard)
    b1_argv = expected["b1_argv"]
    validate_argv(a_argv, expected["a"], bundle, projects["a"])
    validate_argv(b1_argv, expected["b1"], bundle, projects["b1"])
    original_env = os.environ.copy()
    require(original_env.get("LOCALAPPDATA") == application_profile(scratch, "a"),
            "The shell is outside isolated profile A")
    forbidden = tuple(value for profile in ("a", "b1")
                      for value in (*expected[profile].values(), *NOTES[profile]))

    for name, profile, target, argv, exit_code in (
        ("a_own", "a", "a", a_argv, 0),
        ("b1_own", "b1", "b1", b1_argv, 0),
        ("b0_reject_a", "b0", "a", a_argv, 1),
        ("b1_reject_a", "b1", "a", a_argv, 1),
    ):
        check = evidence["checks"][name] = {
            "argv": redacted_argv(target), "expected_exit_code": exit_code,
            "application_profile": profile, "process_exit_code": None, "passed": False,
        }
        env = {**original_env, "LOCALAPPDATA": application_profile(scratch, profile)}
        try:
            result = run(argv, env, projects[target], exit_code, name,
                         forbidden if exit_code else (), evidence=check)
            if exit_code:
                validate_refusal(result, check)
                check["no_disclosure"] = True
            else:
                validate_original(result, expected[profile], projects[target], check)
            check["contract_matched"] = True
        finally:
            try:
                assert_snapshot(scratch, previous, f"after_{name}", evidence["snapshots"])
                check["passed"] = check.get("contract_matched") is True
            finally:
                save_evidence(evidence_path, evidence)
    return evidence


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("prepare", "snapshot", "copy_snapshot", "verify"))
    parser.add_argument("scratch", type=Path)
    parser.add_argument("bundle", type=Path)
    arguments = parser.parse_args()
    try:
        if arguments.phase == "prepare":
            prepare(arguments.scratch, arguments.bundle)
        elif arguments.phase == "snapshot":
            baseline_snapshot(arguments.scratch)
        elif arguments.phase == "copy_snapshot":
            record_copy_snapshot(arguments.scratch)
        else:
            verify(arguments.scratch, arguments.bundle)
    except CheckFailed as error:
        print(str(error), file=sys.stderr)
        return 1
    except (ImportError, KeyError, OSError, RuntimeError, ValueError) as error:
        print(f"{arguments.phase}: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
