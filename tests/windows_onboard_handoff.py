"""Replay the argv read from the real Windows cockpit clipboard using disposable profiles."""

import argparse
import json
import os
import subprocess
from pathlib import Path
from typing import Any

_PERSONAL_FLAG = "--personal-handoff"


def prepare(root: Path) -> None:
    from auto_pm.application.core.project_git_conversion import (
        convert_git_binding,
        preview_git_conversion,
    )
    from auto_pm.infrastructure.personal_workspace import register_personal_workspace

    slot = register_personal_workspace(root)
    assert convert_git_binding(preview_git_conversion(root)) == slot


def clone_path(root: Path, *, registered: bool) -> dict[str, str]:
    """Derive the fixture's UI spelling without reading the UI or trusting text equality."""
    from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
    from auto_pm.infrastructure.personal_workspace import checkout_identity, personal_state_root

    def checked(path: Path) -> Path:
        if not path.is_absolute():
            raise ValueError("Expected an absolute clone path")
        safe = require_safe_workspace_path(Path(path.anchor), path, label="clone")
        if not (safe / ".git").is_dir():
            raise ValueError("Expected a local Git directory")
        return safe.resolve(strict=True)

    canonical = checked(root)
    identity = checkout_identity(canonical)
    # A displays identity.json's checkout. B displays the resolved takeover preview.
    display = Path(os.path.normcase(str(canonical))) if registered else canonical
    target = checked(display)
    if not root.samefile(display) or not canonical.samefile(target) or checkout_identity(target) != identity:
        raise ValueError("Display path does not identify the original clone")
    slot = personal_state_root(root)
    shown_slot = personal_state_root(display)
    if slot is None:
        if registered or shown_slot is not None:
            raise ValueError("Missing or unexpected registration")
    elif shown_slot is None or not slot.samefile(shown_slot):
        raise ValueError("Different personal ledger")
    return {
        "folder": str(display),
        "checkout": identity,
        "project_id": f"LOCAL-{slot.name[:16].upper()}" if slot else "",
    }


def run(argv: list[str], environment: dict[str, str], code: int) -> dict[str, Any]:
    result = subprocess.run(
        argv, env=environment, capture_output=True, encoding="utf-8", timeout=60
    )
    assert result.returncode == code, (
        f"Unexpected copied CLI exit {result.returncode}, expected {code}"
    )
    return json.loads(result.stdout)


def verify(root: Path, bundle: Path, clipboard: Path, baseline: bool) -> None:
    # Keep both installed argv from the native clipboard and fill only the requirement fields.
    clarify, copied = [
        json.loads(line)
        for line in clipboard.read_text(encoding="utf-8-sig").splitlines()
        if line.startswith("[")
    ]
    objective_position = clarify.index("--objective") + 1
    assert clarify[objective_position] == "<用户需求原文>"
    clarify[objective_position] = "明确合成说明文档的只读核验步骤"
    clarify += ["--acceptance", "README.md 可读取", "--scope", "README.md"]
    executable = bundle / "runtime/python.exe"
    assert Path(copied[0]).resolve() == executable.resolve()
    assert Path(copied[5]).resolve() == (bundle / "trial_cli.py").resolve()
    assert Path(copied[copied.index("--workspace") + 1]).resolve() == root.resolve()
    assert Path(copied[copied.index("--control-root") + 1]).resolve() == root.resolve()
    assert copied[-1] == "--json" and ("agent", "onboard") == tuple(copied[10:12])
    assert (_PERSONAL_FLAG in copied) is (not baseline)
    assert clarify[:11] == copied[:11] and clarify[11] == "clarify"
    assert clarify[12 : clarify.index("--objective")] == copied[12:-1]
    assert "--json" in clarify
    identity_position = copied.index("--expect-identity") + 1
    original_env = os.environ.copy()
    original = run(copied, original_env, 0)
    assert original["zero_orders"] is True
    project = original["project"]
    assert project["source"] == "personal-workspace" and project["managed_git"] is True
    assert project["binding_identity"] == copied[identity_position]
    clarification = run(clarify, original_env, 0)
    assert clarification["ok"] and clarification["read_only"]
    assert clarification["project"]["project_id"] == project["project_id"]
    assert clarification["project"]["binding_identity"] == project["binding_identity"]
    assert clarification["validated_scope_paths"] == ["README.md"]

    redirected = root.parent / "agent-redirected-appdata"
    redirected.mkdir()
    isolated = {**original_env, "LOCALAPPDATA": str(redirected)}
    blocked = run(copied, isolated, 1)
    assert blocked["ok"] is False and "project" not in blocked
    blocked_clarify = run(clarify, isolated, 1)
    assert blocked_clarify["ok"] is False and "project" not in blocked_clarify
    for refusal in (blocked, blocked_clarify):
        if baseline:
            assert "Workspace Registry 不存在" in refusal["reason"]
        else:
            assert refusal["reason_code"] == "PERSONAL_REGISTRATION_UNAVAILABLE"
    assert not any(redirected.iterdir()), "Copied commands changed the empty profile"

    if not baseline:
        self_describing = [part for part in copied if part != _PERSONAL_FLAG]
        assert (
            run(self_describing, original_env, 0)["project"]["binding_identity"]
            == project["binding_identity"]
        )
        legacy = self_describing.copy()
        legacy[legacy.index("--expect-identity") + 1] = project["binding_identity"].removeprefix(
            "personal:"
        )
        assert run(legacy, original_env, 1)["reason_code"] == "HANDOFF_SOURCE_UNAVAILABLE"
        neutral = run(legacy, isolated, 1)
        assert (
            neutral["reason_code"] == "HANDOFF_SOURCE_UNAVAILABLE"
            and "授权" not in neutral["reason"]
        )

    wrong_env = {
        **isolated,
        "USERPROFILE": str(redirected),
        "APPDATA": str(redirected),
        "HOME": str(redirected),
    }
    subprocess.run(
        [
            str(executable),
            "-I",
            "-B",
            "-X",
            "utf8",
            "-c",
            "from auto_pm.infrastructure.personal_workspace import register_personal_workspace;"
            "import sys; register_personal_workspace(sys.argv[1])",
            str(root),
        ],
        env=wrong_env,
        capture_output=True,
        timeout=60,
        check=True,
    )
    wrong_account = run(copied, wrong_env, 1)
    wrong_argv = copied.copy()
    wrong_argv[identity_position] = "0" * 24
    wrong_identity = run(wrong_argv, original_env, 1)
    clarify_wrong_profile = run(clarify, wrong_env, 1)
    wrong_clarify = clarify.copy()
    wrong_clarify[identity_position] = "0" * 24
    clarify_wrong_identity = run(wrong_clarify, original_env, 1)
    for refusal in (wrong_account, wrong_identity, clarify_wrong_profile, clarify_wrong_identity):
        assert refusal["ok"] is False and "project" not in refusal
        assert "项目绑定身份与交接时不一致" in refusal["reason"]
        if not baseline:
            assert refusal["reason_code"] == "BINDING_IDENTITY_MISMATCH"

    retried = run(copied, original_env, 0)
    assert (
        retried["project"]["binding_identity"] == project["binding_identity"]
        and retried["zero_orders"] is True
    )
    print(
        json.dumps(
            {
                "mode": "baseline" if baseline else "candidate",
                "argv_source": "packaged EXE clipboard",
                "authorized_original": 0,
                "zero_orders": True,
                "managed_git": True,
                "redirected": {
                    "exit": 1,
                    "reason": blocked.get("reason_code", "missing_team_registry"),
                },
                "wrong_profile": 1,
                "wrong_identity": 1,
                "authorized_retry": 0,
                "clarify": {
                    "authorized_original": 0,
                    "read_only": clarification["read_only"],
                    "original_binding": True,
                    "validated_scope_paths": clarification["validated_scope_paths"],
                    "redirected": {
                        "exit": 1,
                        "reason": blocked_clarify.get("reason_code", "missing_team_registry"),
                    },
                    "wrong_profile": 1,
                    "wrong_identity": 1,
                },
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "mode", choices=("prepare", "candidate", "baseline", "registered-path", "takeover-path")
    )
    parser.add_argument("root", type=Path)
    parser.add_argument("bundle", type=Path, nargs="?")
    parser.add_argument("clipboard", type=Path, nargs="?")
    args = parser.parse_args()
    if args.mode == "prepare":
        prepare(args.root)
    elif args.mode in ("registered-path", "takeover-path"):
        try:
            print(json.dumps(clone_path(args.root, registered=args.mode == "registered-path")))
        except (OSError, RuntimeError, ValueError):
            raise SystemExit("Cannot verify synthetic clone identity") from None
    else:
        if args.bundle is None or args.clipboard is None:
            parser.error("candidate and baseline require a bundle and the native clipboard capture")
        verify(args.root, args.bundle, args.clipboard, args.mode == "baseline")
