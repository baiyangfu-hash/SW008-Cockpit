"""Synthetic dual-seat M1 patch handoff, offline reconnect, and fail-closed note history tests (#99).

NOTE: Synthetic two-clone automation (box-a / box-b with isolated profiles and unshared personal
ContinuityStore instances) closes CI regression only; it does NOT replace physical dual-PC
acceptance performed by the project owner.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from auto_pm.application.core.claim_note_service import ClaimNoteRefusedError, ClaimNoteService
from auto_pm.application.core.claim_service import Claim, ClaimError, ClaimService
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.control_root_guard import authority_path_covered
from auto_pm.infrastructure.personal_workspace import register_personal_workspace

_ENV_PROFILE_KEYS = (
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
)


def _git(cwd: Path, *args: str, stdin: bytes | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=stdin,
        capture_output=True,
        check=True,
    )
    return result.stdout.decode("utf-8").strip()


@contextmanager
def _isolated_profile(profile_root: Path) -> Iterator[None]:
    profile_root.mkdir(parents=True, exist_ok=True)
    previous = {key: os.environ.get(key) for key in _ENV_PROFILE_KEYS}
    try:
        for key in _ENV_PROFILE_KEYS:
            os.environ[key] = str(profile_root)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _init_dual_seat_env(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.name", "Fixture Seed")
    _git(seed, "config", "user.email", "seed@example.invalid")
    (seed / "docs").mkdir()
    (seed / "docs" / "target.md").write_text("# Target Doc\nv1\n", encoding="utf-8")
    (seed / "docs" / "other.md").write_text("# Other Doc\nv1\n", encoding="utf-8")
    _git(seed, "add", "docs/target.md", "docs/other.md")
    _git(seed, "commit", "-m", "synthetic baseline")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-u", "origin", "main")
    base_sha = _git(seed, "rev-parse", "HEAD")

    box_a = tmp_path / "box-a"
    box_b = tmp_path / "box-b"
    for dest, name in ((box_a, "Seat A"), (box_b, "Seat B")):
        subprocess.run(["git", "clone", str(origin), str(dest)], check=True, capture_output=True)
        _git(dest, "config", "user.name", name)
        _git(dest, "config", "user.email", f"{name.lower().replace(' ', '-')}@example.invalid")
    return origin, box_a, box_b, base_sha


def _push_raw_claim_commit(origin: Path, card: str, message: str, *, parent: str = "") -> str:
    tree = _git(origin, "mktree", stdin=b"")
    args = [
        "-c",
        "user.name=corrupt-test",
        "-c",
        "user.email=corrupt@example.invalid",
        "commit-tree",
        tree,
        "-m",
        message,
    ]
    if parent:
        args += ["-p", parent]
    commit = _git(origin, *args)
    _git(origin, "update-ref", f"refs/heads/claims/{card}", commit)
    return commit


def _remote_tip(origin: Path, card: str) -> str:
    return _git(origin, "rev-parse", f"refs/heads/claims/{card}")


def _extract_patch_paths(patch_text: str) -> list[str]:
    paths: list[str] = []
    for raw_line in patch_text.splitlines():
        if raw_line.startswith("diff --git "):
            tokens = raw_line[len("diff --git ") :].split()
            if len(tokens) != 2:
                raise ClaimNoteRefusedError(f"无法解析补丁头路径：{raw_line!r}")
            for side, prefix in ((tokens[0], "a/"), (tokens[1], "b/")):
                if not side.startswith(prefix):
                    raise ClaimNoteRefusedError(f"补丁路径缺少 {prefix} 前缀：{side!r}")
                paths.append(side[len(prefix) :])
        elif raw_line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            paths.append(raw_line.split(" ", 2)[2])
        elif raw_line.startswith("--- ") and raw_line != "--- /dev/null":
            rel = raw_line[4:].removeprefix("a/")
            paths.append(rel)
        elif raw_line.startswith("+++ ") and raw_line != "+++ /dev/null":
            rel = raw_line[4:].removeprefix("b/")
            paths.append(rel)
    if not paths:
        raise ClaimNoteRefusedError("补丁未包含任何可核验的目标文件路径")
    return list(dict.fromkeys(paths))


def verify_patch_handoff(
    *,
    receiver_root: Path,
    patch_file: Path,
    declared_base_sha: str,
    expected_patch_sha256: str,
    claim: Claim,
) -> list[str]:
    """Read-only 4-gate M1 verifier before applying a handed-off patch to a clean receiver tree."""
    if not patch_file.is_file():
        raise ClaimNoteRefusedError(f"找不到待核验补丁文件：{patch_file}")
    if _git(receiver_root, "status", "--porcelain"):
        raise ClaimNoteRefusedError("接收工位存在未清理改动，已拒绝接收补丁")

    receiver_head = _git(receiver_root, "rev-parse", "HEAD")
    if declared_base_sha.strip() != receiver_head:
        raise ClaimNoteRefusedError(
            f"基线提交不匹配：补丁基线 {declared_base_sha[:12]}，接收端 HEAD {receiver_head[:12]}"
        )

    patch_bytes = patch_file.read_bytes()
    actual_sha256 = hashlib.sha256(patch_bytes).hexdigest()
    if actual_sha256 != expected_patch_sha256.lower():
        raise ClaimNoteRefusedError(
            f"补丁 SHA-256 不匹配：声明 {expected_patch_sha256[:16]}，实测 {actual_sha256[:16]}"
        )

    try:
        patch_text = patch_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ClaimNoteRefusedError("补丁不是有效 UTF-8 文本") from error

    touched_paths = _extract_patch_paths(patch_text)
    allowed_roots = list(claim.paths)
    for rel in touched_paths:
        normalized = rel.strip().replace("\\", "/")
        parts = normalized.split("/")
        if (
            not normalized
            or normalized.startswith("/")
            or ".." in parts
            or ":" in normalized
            or not re.fullmatch(r"[^\x00-\x1f\x7f]+", normalized)
        ):
            raise ClaimNoteRefusedError(f"补丁包含非法或越权路径：{rel!r}")
        if not authority_path_covered(normalized, allowed_roots, windows=False):
            raise ClaimNoteRefusedError(
                f"补丁改动文件越出卡 {claim.card} 授权范围：{normalized}"
            )

    dry_run = subprocess.run(
        ["git", "-C", str(receiver_root), "apply", "--check", str(patch_file)],
        capture_output=True,
        text=True,
    )
    if dry_run.returncode != 0:
        detail = (dry_run.stderr or dry_run.stdout).strip()
        raise ClaimNoteRefusedError(f"补丁无法干净应用于当前基线：{detail}")

    return touched_paths


def _valid_claim_body(card: str, *, owner: str = "alice", note: object | None = None) -> str:
    payload: dict[str, Any] = {
        "owner": owner,
        "machine": "box-a",
        "paths": ["docs/target.md"],
        "goal": "M1 synthetic",
        "status": "active",
        "claimed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "expires_at": (datetime.now(UTC) + timedelta(hours=4)).isoformat(timespec="seconds"),
    }
    if note is not None:
        payload["note"] = note
    return f"claim {card}\n" + json.dumps(payload, ensure_ascii=False)


class TestClaimNoteCorruptedHistoryFailClosed:
    @pytest.mark.parametrize(
        "bad_history_body",
        [
            "claim BAD-HIST",
            "claim BAD-HIST\n   \n",
            "claim BAD-HIST\n{truncated-json",
            "claim BAD-HIST\n[]",
            "claim BAD-HIST\n123",
            "claim BAD-HIST\nnull",
            _valid_claim_body("BAD-HIST", note=["not", "a", "dict"]),
            _valid_claim_body("BAD-HIST", note="not-a-dict"),
        ],
    )
    def test_corrupted_history_below_valid_tip_blocks_log_and_add(
        self, tmp_path: Path, bad_history_body: str
    ) -> None:
        origin, box_a, _, base_sha = _init_dual_seat_env(tmp_path)
        bad_commit = _push_raw_claim_commit(origin, "BAD-HIST", bad_history_body)
        # Put a valid renew/claim commit on top of the corrupted historical commit so
        # only a full --first-parent history verification catches the corrupted ancestor.
        tip_commit = _push_raw_claim_commit(
            origin,
            "BAD-HIST",
            _valid_claim_body("BAD-HIST", owner="alice"),
            parent=bad_commit,
        )

        notes = ClaimNoteService(box_a, machine="box-a")
        with pytest.raises(ClaimNoteRefusedError) as log_err:
            notes.log("BAD-HIST")
        assert "BAD-HIST" in str(log_err.value)
        assert bad_commit[:12] in str(log_err.value)

        with pytest.raises(ClaimNoteRefusedError) as add_err:
            notes.add(
                "BAD-HIST",
                kind="deliver",
                sender="alice",
                to="bob",
                next_step="review patch",
                git_head=base_sha,
                verify="test",
                changed=["docs/target.md"],
            )
        assert "BAD-HIST" in str(add_err.value)
        assert bad_commit[:12] in str(add_err.value)
        assert _remote_tip(origin, "BAD-HIST") == tip_commit

    def test_valid_non_note_claim_commits_skip_cleanly(self, tmp_path: Path) -> None:
        _, box_a, _, base_sha = _init_dual_seat_env(tmp_path)
        claims = ClaimService(box_a, machine="box-a")
        notes = ClaimNoteService(box_a, machine="box-a")

        claims.open("CLEAN-1", paths=["docs/target.md"], goal="seat A", owner="alice")
        claims.renew("CLEAN-1", owner="alice")
        claims.add_paths("CLEAN-1", owner="alice", paths=["docs/target.md"])
        written = notes.add(
            "CLEAN-1",
            kind="deliver",
            sender="alice",
            to="bob",
            next_step="verify patch",
            git_head=base_sha,
            verify="test",
            changed=["docs/target.md"],
        )
        claims.release("CLEAN-1", owner="alice")

        history = notes.log("CLEAN-1")
        assert len(history) == 1
        assert history[0].commit == written.commit
        assert history[0].kind == "deliver"


class TestM1DualSeatPatchHandoff:
    def test_positive_offline_edit_reconnect_verify_and_isolated_ledgers(
        self, tmp_path: Path
    ) -> None:
        origin, box_a, box_b, base_sha = _init_dual_seat_env(tmp_path)
        profile_a = tmp_path / "profile-a"
        profile_b = tmp_path / "profile-b"

        with _isolated_profile(profile_a):
            state_a = register_personal_workspace(box_a)
            store_a = ContinuityStore(box_a)
            store_a.initialize("2099-01-01T00:00:00+00:00", "seat-a")

        with _isolated_profile(profile_b):
            state_b = register_personal_workspace(box_b)
            store_b = ContinuityStore(box_b)
            store_b.initialize("2099-01-01T00:00:00+00:00", "seat-b")

        assert state_a != state_b

        svc_a = ClaimService(box_a, machine="box-a")
        notes_a = ClaimNoteService(box_a, machine="box-a")
        opened = svc_a.open("M1-99", paths=["docs/target.md"], goal="single doc delivery", owner="alice")
        assert opened.status == "active"

        # Go offline on Seat A: edits are local and patch is exported, remote note writes fail closed.
        _git(box_a, "remote", "set-url", "origin", str(tmp_path / "offline-origin.git"))
        (box_a / "docs" / "target.md").write_text("# Target Doc\nv2 from seat A\n", encoding="utf-8")
        patch_bytes = subprocess.run(
            ["git", "-C", str(box_a), "diff", "--", "docs/target.md"],
            capture_output=True,
            check=True,
        ).stdout
        patch_file = tmp_path / "handoff-M1-99.patch"
        patch_file.write_bytes(patch_bytes)
        patch_sha = hashlib.sha256(patch_bytes).hexdigest()

        with pytest.raises(ClaimError):
            notes_a.add(
                "M1-99",
                kind="deliver",
                sender="alice",
                to="bob",
                next_step="verify and apply patch",
                git_head=base_sha,
                refs_outside=[f"{patch_file.name}#{patch_sha}"],
                verify="test",
                changed=["docs/target.md"],
            )

        # Clean working tree on Seat A before delivery reconnect and release.
        _git(box_a, "checkout", "--", "docs/target.md")
        _git(box_a, "remote", "set-url", "origin", str(origin))

        delivered = notes_a.add(
            "M1-99",
            kind="deliver",
            sender="alice",
            to="bob",
            next_step="verify and apply patch",
            git_head=base_sha,
            refs_outside=[f"{patch_file.name}#{patch_sha}"],
            verify="test",
            changed=["docs/target.md"],
        )
        assert delivered.kind == "deliver"
        assert svc_a.release("M1-99", owner="alice") is True

        # Seat B fetches claim + notes from origin, verifies 4 M1 gates, and applies cleanly.
        svc_b = ClaimService(box_b, machine="box-b")
        notes_b = ClaimNoteService(box_b, machine="box-b")
        claims_on_b = {item.card: item for item in svc_b.all_claims(fetch=True)}
        claim_b = claims_on_b["M1-99"]
        note_list = notes_b.log("M1-99", fetch=True)
        assert len(note_list) == 1
        outside_refs = note_list[0].data["refs_outside"]
        assert isinstance(outside_refs, list) and len(outside_refs) == 1
        expected_sha = str(outside_refs[0]["sha256"])

        touched = verify_patch_handoff(
            receiver_root=box_b,
            patch_file=patch_file,
            declared_base_sha=note_list[0].text("git_head"),
            expected_patch_sha256=expected_sha,
            claim=claim_b,
        )
        assert touched == ["docs/target.md"]
        subprocess.run(
            ["git", "-C", str(box_b), "apply", str(patch_file)],
            check=True,
            capture_output=True,
        )
        assert (box_b / "docs" / "target.md").read_text(encoding="utf-8") == "# Target Doc\nv2 from seat A\n"
        # Personal ledger storage remains isolated outside both clones.
        assert not (box_a / ".auto-pm").exists()
        assert not (box_b / ".auto-pm").exists()

    def test_negative_m1_rejections_leave_receiver_clean(self, tmp_path: Path) -> None:
        _, box_a, box_b, base_sha = _init_dual_seat_env(tmp_path)
        svc_a = ClaimService(box_a, machine="box-a")
        notes_a = ClaimNoteService(box_a, machine="box-a")
        svc_a.open("M1-NEG", paths=["docs/target.md"], goal="restricted scope", owner="alice")

        # Valid single-file patch prepared from base_sha.
        (box_a / "docs" / "target.md").write_text("# Target Doc\nvalid change\n", encoding="utf-8")
        good_patch = tmp_path / "good.patch"
        good_patch.write_bytes(
            subprocess.run(
                ["git", "-C", str(box_a), "diff", "--", "docs/target.md"],
                capture_output=True,
                check=True,
            ).stdout
        )
        good_sha = hashlib.sha256(good_patch.read_bytes()).hexdigest()
        notes_a.add(
            "M1-NEG",
            kind="deliver",
            sender="alice",
            to="bob",
            next_step="verify patch",
            git_head=base_sha,
            refs_outside=[f"good.patch#{good_sha}"],
            verify="test",
            changed=["docs/target.md"],
        )

        svc_b = ClaimService(box_b, machine="box-b")
        claim_b = {item.card: item for item in svc_b.all_claims(fetch=True)}["M1-NEG"]
        before_target = (box_b / "docs" / "target.md").read_bytes()
        before_other = (box_b / "docs" / "other.md").read_bytes()

        # 1. Baseline SHA mismatch
        with pytest.raises(ClaimNoteRefusedError, match="基线提交不匹配"):
            verify_patch_handoff(
                receiver_root=box_b,
                patch_file=good_patch,
                declared_base_sha="0" * 40,
                expected_patch_sha256=good_sha,
                claim=claim_b,
            )

        # 2. Tampered patch / SHA-256 mismatch
        tampered = tmp_path / "tampered.patch"
        tampered.write_bytes(good_patch.read_bytes().replace(b"valid change", b"tampered"))
        with pytest.raises(ClaimNoteRefusedError, match="SHA-256 不匹配"):
            verify_patch_handoff(
                receiver_root=box_b,
                patch_file=tampered,
                declared_base_sha=base_sha,
                expected_patch_sha256=good_sha,
                claim=claim_b,
            )

        # 3a. Out-of-scope file in patch
        (box_a / "docs" / "other.md").write_text("# Other Doc\nunauthorized\n", encoding="utf-8")
        out_of_scope_patch = tmp_path / "out_of_scope.patch"
        out_of_scope_bytes = subprocess.run(
            ["git", "-C", str(box_a), "diff"],
            capture_output=True,
            check=True,
        ).stdout
        out_of_scope_patch.write_bytes(out_of_scope_bytes)
        with pytest.raises(ClaimNoteRefusedError, match="越出卡 M1-NEG 授权范围"):
            verify_patch_handoff(
                receiver_root=box_b,
                patch_file=out_of_scope_patch,
                declared_base_sha=base_sha,
                expected_patch_sha256=hashlib.sha256(out_of_scope_bytes).hexdigest(),
                claim=claim_b,
            )

        # 3b. Path traversal (`..`) inside patch
        traversal_bytes = good_patch.read_bytes().replace(b"docs/target.md", b"../escape.md")
        traversal_patch = tmp_path / "traversal.patch"
        traversal_patch.write_bytes(traversal_bytes)
        with pytest.raises(ClaimNoteRefusedError, match="非法或越权路径"):
            verify_patch_handoff(
                receiver_root=box_b,
                patch_file=traversal_patch,
                declared_base_sha=base_sha,
                expected_patch_sha256=hashlib.sha256(traversal_bytes).hexdigest(),
                claim=claim_b,
            )

        # 4. git apply --check conflict after receiver moved ahead on target.md
        (box_b / "docs" / "target.md").write_text("# Target Doc\nconflicting v2\n", encoding="utf-8")
        _git(box_b, "add", "docs/target.md")
        _git(box_b, "commit", "-m", "conflicting receiver commit")
        moved_head = _git(box_b, "rev-parse", "HEAD")
        with pytest.raises(ClaimNoteRefusedError, match="无法干净应用"):
            verify_patch_handoff(
                receiver_root=box_b,
                patch_file=good_patch,
                declared_base_sha=moved_head,
                expected_patch_sha256=good_sha,
                claim=claim_b,
            )
        assert _git(box_b, "status", "--porcelain") == ""

        # Reset box_b back to base_sha and assert byte-identical clean state wasn't dirtied by earlier checks
        _git(box_b, "reset", "--hard", base_sha)
        assert (box_b / "docs" / "target.md").read_bytes() == before_target
        assert (box_b / "docs" / "other.md").read_bytes() == before_other
        assert _git(box_b, "status", "--porcelain") == ""
