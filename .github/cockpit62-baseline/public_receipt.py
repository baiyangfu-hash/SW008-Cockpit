"""Run the one-shot local Windows probe and expose only its fixed receipt fields."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

RECEIPT_NAME = "cockpit62-public-receipt.json"
PHASES = (
    "prerequisites", "cim_preflight", "framework64_wpf_preflight", "compile_desktop_driver",
    "native_preflight", "archive_verification", "bundled_runtime_preflight", "prepare_fixture",
    "select_existing_registration", "snapshot", "native_clipboard", "copy_snapshot",
    "isolated_profile_replay", "close_packaged_exe", "cleanup", "complete",
)
STAGE_CODES = (
    "compile_desktop_driver", "native_preflight", "official_zip_download", "bundled_python",
    "bundled_git", "prepare_fixture", "switch_registration", "snapshot", "native_clipboard",
    "copy_snapshot", "isolated_profile_replay", "close_packaged_exe",
)
POSITIVE = ("a_own", "b1_own")
NEGATIVE = ("b0_reject_a", "b1_reject_a")
CHECKS = POSITIVE + NEGATIVE
SNAPSHOTS = ("after_native_copy", *(f"after_{name}" for name in CHECKS))
ROOTS = ("project_a", "project_b1", "profile_a", "profile_b0", "profile_b1", "temporary")
WRAPPER_PHASES = (
    "bootstrap_failed", "child_finished", "child_failed", "child_timeout",
    "invalid_private_receipt", "missing_private_receipt",
)
NO_RAW_CHANNELS = ("GITHUB_", "ACTIONS_", "RUNNER_")


def as_dict(value):
    return value if isinstance(value, dict) else {}


def exit_fields(value, key, output_key):
    code = as_dict(value).get(key)
    return {output_key: code} if type(code) is int and -(2**31) <= code < 2**31 else {}


def count_fields(value, keys):
    return {
        key: value[key] for key in keys
        if type(value.get(key)) is int and 0 <= value[key] <= 1_000_000
    }


def snapshot_receipt(snapshots):
    receipt = {}
    consistent = bool(snapshots)
    for phase in SNAPSHOTS:
        data = as_dict(snapshots.get(phase))
        raw_differences = data.get("differences")
        compared = (
            type(data.get("unchanged")) is bool
            and isinstance(raw_differences, dict)
            and data.get("snapshot_unavailable", False) is False
        )
        difference_map = as_dict(raw_differences)
        differences = {
            root: count_fields(as_dict(difference_map[root]), ("added", "removed", "changed"))
            for root in ROOTS if root in difference_map
        }
        unchanged = compared and data["unchanged"] is True and not difference_map
        receipt[phase] = {"compared": compared, "unchanged": unchanged, "differences": differences}
        consistent = consistent and unchanged
    return receipt, consistent


def check_receipt(checks):
    receipt = {}
    for phase in CHECKS:
        data = as_dict(checks.get(phase))
        item = {**exit_fields(data, "process_exit_code", "exit_code"), "passed": False}
        if phase in POSITIVE:
            item["binding_and_project_match"] = data.get("binding_and_project_match") is True
            item["unique_row_dual_id_match"] = data.get("unique_row_dual_id_match") is True
            item.update(count_fields(data, ("open_notes_count",)))
            item["passed"] = (
                data.get("passed") is True and item.get("exit_code") == 0
                and item["binding_and_project_match"] and item["unique_row_dual_id_match"]
                and item.get("open_notes_count") == 1
            )
        else:
            refusal = as_dict(data.get("refusal"))
            if refusal.get("reason") == "missing_registration":
                item["refusal"] = "missing_registration"
            elif refusal.get("reason") == "unexpected_or_missing":
                item["refusal"] = "unexpected_or_missing"
            item["no_disclosure"] = data.get("no_disclosure") is True
            item["passed"] = (
                data.get("passed") is True and item.get("exit_code") == 1
                and item.get("refusal") == "missing_registration" and item["no_disclosure"]
            )
        receipt[phase] = item
    return receipt


def public_view(raw, wrapper_phase, child_exit=None):
    raw = as_dict(raw)
    if wrapper_phase not in WRAPPER_PHASES:
        wrapper_phase = "child_failed"
    stage = raw.get("stage")
    if wrapper_phase != "child_finished" or stage not in PHASES:
        stage = wrapper_phase
    native = as_dict(raw.get("stages"))
    exit_codes = {
        phase: entry["exit_code"] for phase in STAGE_CODES
        if (entry := exit_fields(native.get(phase), "exit_code", "exit_code"))
    }
    wrapper_exit = exit_fields({"exit": child_exit}, "exit", "runner_exit_code")
    evidence = as_dict(raw.get("evidence"))
    preparation = as_dict(evidence.get("preparation"))
    owner_session_confirmed = preparation.get("owner_session") == "confirmed"
    for profile, phase in (("a", "prepare_a_note"), ("b1", "prepare_b1_note")):
        code = exit_fields(preparation.get(profile), "process_exit_code", phase)
        exit_codes.update(code)
    checks = check_receipt(as_dict(evidence.get("checks")))
    snapshots, snapshots_unchanged = snapshot_receipt(as_dict(evidence.get("snapshots")))
    private_cleanup = as_dict(raw.get("cleanup"))
    cleanup = {
        "owned_clipboard_cleared_and_empty": private_cleanup.get("clipboard") == "owned_copy_cleared_and_empty_verified",
        "unrelated_clipboard_untouched": private_cleanup.get("clipboard") == "nonempty_untouched",
        "clipboard_capture_removed": private_cleanup.get("clipboard_capture_removed") is True,
        "fixture_scratch_removed": private_cleanup.get("temporary_directory_removed") is True,
    }
    exe_started = raw.get("desktop_replay_attempted") is True
    exe_start_known = exe_started or (bool(raw) and raw.get("exe_start_intent") is False)
    zip_verified = raw.get("archive_verified") is True
    passed = (
        wrapper_phase == "child_finished" and child_exit == 0 and stage == "complete"
        and raw.get("passed") is True and exe_started and zip_verified and owner_session_confirmed
        and exit_codes.get("prepare_a_note") == 0 and exit_codes.get("prepare_b1_note") == 0
        and exit_codes.get("native_preflight") == 0 and exit_codes.get("native_clipboard") == 0
        and exit_codes.get("close_packaged_exe") == 0
        and all(profile["passed"] for profile in checks.values()) and snapshots_unchanged
        and cleanup["owned_clipboard_cleared_and_empty"]
        and cleanup["clipboard_capture_removed"] and cleanup["fixture_scratch_removed"]
    )
    return {
        "stage": stage, "exe_started": exe_started, "exe_start_known": exe_start_known,
        "baseline_passed": passed, "official_zip_verified": zip_verified,
        "desktop_preflight_passed": exit_codes.get("native_preflight") == 0,
        "owner_session_confirmed": owner_session_confirmed,
        "snapshots_unchanged": snapshots_unchanged, "exit_codes": exit_codes,
        "checks": checks, "snapshots": snapshots, "cleanup": cleanup, **wrapper_exit,
    }


def reject_duplicate_keys(pairs):
    output = {}
    for key, value in pairs:
        if key in output:
            raise ValueError("Duplicate receipt key")
        output[key] = value
    return output


def child_environment(environ):
    # GitHub command files and action-service credentials are intentionally unavailable
    # to the private child. Application owner/agent markers are left untouched.
    return {key: value for key, value in environ.items() if not key.upper().startswith(NO_RAW_CHANNELS)}


def run_once(build_command, runner_temp):
    raw = {}
    child_exit = None
    wrapper_phase = "bootstrap_failed"
    try:
        with tempfile.TemporaryDirectory(prefix="cockpit62-private-", dir=runner_temp) as directory:
            private_receipt = Path(directory) / "raw-receipt.json"
            wrapper_phase = "child_failed"
            try:
                result = subprocess.run(
                    build_command(private_receipt), cwd=directory, env=child_environment(os.environ),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    check=False, timeout=1060,
                )
                child_exit = result.returncode
                wrapper_phase = "child_finished"
            except subprocess.TimeoutExpired:
                wrapper_phase = "child_timeout"
            if private_receipt.is_file():
                with private_receipt.open(encoding="utf-8") as stream:
                    text = stream.read(256 * 1024 + 1)
                if len(text) > 256 * 1024:
                    raise ValueError("Oversize private receipt")
                raw = json.loads(text, object_pairs_hook=reject_duplicate_keys)
                if not isinstance(raw, dict):
                    wrapper_phase = "invalid_private_receipt"
            elif wrapper_phase == "child_finished":
                wrapper_phase = "missing_private_receipt"
    except (OSError, subprocess.SubprocessError, ValueError):
        if wrapper_phase == "child_finished":
            wrapper_phase = "invalid_private_receipt"
        else:
            wrapper_phase = "child_failed"
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - this is the public egress boundary.
        wrapper_phase = "child_failed"
    return public_view(raw, wrapper_phase, child_exit)


def publish_once(build_command, runner_temp):
    receipt = public_view({}, "bootstrap_failed")
    try:
        receipt = run_once(build_command, runner_temp)
        output = Path(runner_temp) / RECEIPT_NAME
        with output.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(receipt, ensure_ascii=True, sort_keys=True) + "\n")
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - emit no uncontrolled exception text.
        receipt["stage"] = "public_receipt_write_failed"
        receipt["baseline_passed"] = False
    print(json.dumps(receipt, ensure_ascii=True, sort_keys=True))
    return 0 if receipt["baseline_passed"] else 1


def windows_command(private_receipt):
    system_root = Path(os.environ["SystemRoot"])
    powershell = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    runner = Path(__file__).resolve().with_name("Run-Cockpit62.ps1")
    return [str(powershell), "-NoProfile", "-NonInteractive", "-File", str(runner),
            "-Receipt", str(private_receipt)]


def main():
    runner_temp = os.environ.get("RUNNER_TEMP")
    if not runner_temp:
        print(json.dumps(public_view({}, "bootstrap_failed"), sort_keys=True))
        return 1
    return publish_once(windows_command, runner_temp)


if __name__ == "__main__":
    sys.exit(main())
