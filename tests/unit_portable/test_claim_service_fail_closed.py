"""Fail-closed state parsing, UTC lease precision, and offline-reconnect recovery tests for ClaimService (#99)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from auto_pm.cli.__main__ import cli
from click.testing import CliRunner

from auto_pm.application.core.claim_note_service import ClaimNoteRefusedError, ClaimNoteService
from auto_pm.application.core.claim_service import (
    CORRUPTED_STATUS,
    Claim,
    ClaimError,
    ClaimService,
    claim_refusal,
)


def _git(cwd: Path, *args: str, stdin: bytes | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=stdin,
        capture_output=True,
        check=True,
    )
    return result.stdout.decode("utf-8").strip()


def _init_origin_and_clones(tmp_path: Path) -> tuple[Path, Path, Path]:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.name", "Test")
    _git(seed, "config", "user.email", "test@example.invalid")
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    (seed / "demo.txt").write_text("demo\n", encoding="utf-8")
    _git(seed, "add", "README.md", "demo.txt")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-u", "origin", "main")

    clone_a = tmp_path / "clone-a"
    clone_b = tmp_path / "clone-b"
    subprocess.run(["git", "clone", str(origin), str(clone_a)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(clone_b)], check=True, capture_output=True)
    return origin, clone_a, clone_b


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


class TestParseAndStateFailClosed:
    @pytest.mark.parametrize(
        ("raw_body", "expected_fragment"),
        [
            ("claim C1", "缺少 JSON"),
            ("claim C1\n   \n", "载荷为空"),
            ("claim C1\n{bad json", "语法损坏"),
            ("claim C1\n[]", "顶层必须是对象"),
            ("claim C1\n123", "顶层必须是对象"),
            ("claim C1\nnull", "顶层必须是对象"),
            ("claim C1\n" + json.dumps({"status": "active", "paths": ["a.py"]}), "owner"),
            ("claim C1\n" + json.dumps({"owner": "   ", "status": "active", "paths": ["a.py"]}), "owner"),
            ("claim C1\n" + json.dumps({"owner": "dev", "paths": ["a.py"]}), "status"),
            ("claim C1\n" + json.dumps({"owner": "dev", "status": "active", "paths": "a.py"}), "paths"),
            ("claim C1\n" + json.dumps({"owner": "dev", "status": "active", "paths": [123]}), "paths"),
            (
                "claim C1\n" + json.dumps({"owner": "dev", "status": "active", "paths": ["a.py"], "expires_at": 999}),
                "expires_at",
            ),
        ],
    )
    def test_corrupted_json_and_invalid_fields_fail_closed(self, raw_body: str, expected_fragment: str) -> None:
        claim = ClaimService._parse("C1", "deadbeef12345678", raw_body)
        assert claim.corrupted is True
        assert claim.free is False
        assert expected_fragment in claim.state_problem()
        payload = claim.as_json()
        assert payload["corrupted"] is True
        assert payload["free"] is False
        assert payload["state_error"]

    def test_corrupted_json_uses_explicit_corrupted_status(self) -> None:
        claim = ClaimService._parse("C1", "deadbeef12345678", "claim C1\n{not-json")
        assert claim.status == CORRUPTED_STATUS
        assert claim.corrupted is True
        assert claim.free is False

    @pytest.mark.parametrize("bad_status", ["paused", "pending", "expired", "ACTIVE", "unknown", "   "])
    def test_unknown_status_fails_closed(self, bad_status: str) -> None:
        future = (datetime.now(UTC) + timedelta(hours=2)).isoformat(timespec="seconds")
        body = "claim C2\n" + json.dumps(
            {
                "owner": "dev",
                "machine": "box",
                "paths": ["a.py"],
                "status": bad_status,
                "claimed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "expires_at": future,
            }
        )
        claim = ClaimService._parse("C2", "cafebabe12345678", body)
        assert claim.corrupted is True
        assert claim.free is False
        assert claim.is_free() is False

    @pytest.mark.parametrize(
        "bad_expires",
        [
            "",
            "   ",
            "not-a-timestamp",
            "2020-01-01",
            "2020-01-01T00:00:00",  # naive past timestamp: must NOT crash or fail open
            "2099-01-01T00:00:00",  # naive future timestamp: must NOT crash or fail open
            "2020-01-01 00:00:00",  # naive space-separated
        ],
    )
    def test_invalid_or_naive_expires_at_fails_closed_without_type_error(self, bad_expires: str) -> None:
        body = "claim C3\n" + json.dumps(
            {
                "owner": "dev",
                "machine": "box",
                "paths": ["a.py"],
                "status": "active",
                "claimed_at": "2020-01-01T00:00:00",  # also naive to verify age_days does not raise TypeError
                "expires_at": bad_expires,
            }
        )
        claim = ClaimService._parse("C3", "1111222233334444", body)
        assert claim.corrupted is True
        assert claim.free is False
        assert claim.is_expired() is False
        assert claim.age_days() is None
        assert claim.as_json()["free"] is False

    def test_utc_boundary_and_timezone_offset_normalization(self) -> None:
        # 2027-01-02T08:00:00+08:00 == 2027-01-02T00:00:00+00:00
        claim = Claim(
            card="C4",
            owner="dev",
            machine="box",
            paths=("a.py",),
            goal="boundary",
            claimed_at="2027-01-01T20:00:00Z",
            commit="abcd1234",
            status="active",
            expires_at="2027-01-02T08:00:00+08:00",
        )
        assert claim.corrupted is False

        before_boundary = datetime(2027, 1, 1, 23, 59, 59, tzinfo=UTC)
        at_boundary = datetime(2027, 1, 2, 0, 0, 0, tzinfo=UTC)
        after_boundary = datetime(2027, 1, 2, 0, 0, 1, tzinfo=UTC)

        assert claim.is_expired(now=before_boundary) is False
        assert claim.is_free(now=before_boundary) is False
        assert claim.is_expired(now=at_boundary) is True
        assert claim.is_free(now=at_boundary) is True
        assert claim.is_expired(now=after_boundary) is True
        assert claim.is_free(now=after_boundary) is True

    @pytest.mark.parametrize("free_status", ["released", "reclaimed"])
    def test_explicit_whitelist_free_statuses_are_free(self, free_status: str) -> None:
        body = "claim C5\n" + json.dumps(
            {
                "owner": "dev",
                "machine": "box",
                "paths": ["a.py"],
                "status": free_status,
                "claimed_at": "2027-01-01T00:00:00+00:00",
                "expires_at": "2027-01-02T00:00:00+00:00",
            }
        )
        claim = ClaimService._parse("C5", "aaaa1111bbbb2222", body)
        assert claim.corrupted is False
        assert claim.free is True


class TestRemoteCorruptedAndOfflineReconnect:
    def test_corrupted_remote_claim_blocks_all_writes_and_preserves_tip(self, tmp_path: Path) -> None:
        origin, clone_a, _ = _init_origin_and_clones(tmp_path)
        corrupted_tip = _push_raw_claim_commit(origin, "CORRUPT-1", "claim CORRUPT-1\n{broken-json")
        service = ClaimService(clone_a, machine="box-a")

        with pytest.raises(ClaimError, match="损坏|不可核验"):
            service.open("CORRUPT-1", paths=["demo.txt"], goal="try overwrite", owner="alice")
        assert _remote_tip(origin, "CORRUPT-1") == corrupted_tip

        with pytest.raises(ClaimError, match="损坏|不可核验"):
            service.release("CORRUPT-1", owner="alice")
        assert _remote_tip(origin, "CORRUPT-1") == corrupted_tip

        with pytest.raises(ClaimError, match="损坏|不可核验"):
            service.renew("CORRUPT-1", owner="alice")
        assert _remote_tip(origin, "CORRUPT-1") == corrupted_tip

        with pytest.raises(ClaimError, match="损坏|不可核验"):
            service.add_paths("CORRUPT-1", owner="alice", paths=["README.md"])
        assert _remote_tip(origin, "CORRUPT-1") == corrupted_tip

        with pytest.raises(ClaimError, match="损坏|不可核验"):
            service.reclaim(
                "CORRUPT-1",
                by="alice",
                reason="corrupted tip",
                approval_ref="user-confirmation:2027-01-02-owner-msg",
            )
        assert _remote_tip(origin, "CORRUPT-1") == corrupted_tip

        refusal = claim_refusal(clone_a, "CORRUPT-1", "alice", machine="box-a")
        assert "损坏" in refusal or "不可核验" in refusal

        note_service = ClaimNoteService(clone_a, machine="box-a")
        head = _git(clone_a, "rev-parse", "HEAD")
        with pytest.raises(ClaimNoteRefusedError, match="损坏|不可核验"):
            note_service.add(
                "CORRUPT-1",
                kind="draft",
                sender="alice",
                to="bob",
                next_step="check",
                git_head=head,
            )
        assert _remote_tip(origin, "CORRUPT-1") == corrupted_tip

    def test_corrupted_claim_with_readable_paths_blocks_path_overlap(self, tmp_path: Path) -> None:
        origin, clone_a, _ = _init_origin_and_clones(tmp_path)
        bad_tip = _push_raw_claim_commit(
            origin,
            "NAIVE-1",
            "claim NAIVE-1\n"
            + json.dumps(
                {
                    "owner": "bob",
                    "machine": "box-b",
                    "paths": ["demo.txt"],
                    "goal": "naive lease",
                    "status": "active",
                    "claimed_at": "2020-01-01T00:00:00",
                    "expires_at": "2020-01-01T01:00:00",
                }
            ),
        )
        service = ClaimService(clone_a, machine="box-a")
        with pytest.raises(ClaimError, match="损坏|不可核验"):
            service.open("OTHER-2", paths=["demo.txt"], goal="overlap", owner="alice")
        assert _remote_tip(origin, "NAIVE-1") == bad_tip

    def test_offline_refusal_and_reconnect_conflict_preserve_remote_tip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        origin, clone_a, clone_b = _init_origin_and_clones(tmp_path)
        svc_a = ClaimService(clone_a, machine="box-a")
        svc_b = ClaimService(clone_b, machine="box-b")

        opened = svc_a.open("SYNC-1", paths=["demo.txt"], goal="seat A", owner="alice")
        assert opened.status == "active"

        # Simulate offline on clone_a by pointing origin to a non-existent path
        _git(clone_a, "remote", "set-url", "origin", str(tmp_path / "missing-remote.git"))
        with pytest.raises(ClaimError, match="无法读取远程占位"):
            svc_a.renew("SYNC-1", owner="alice")
        assert "领卡占位未核实" in claim_refusal(clone_a, "SYNC-1", "alice", machine="box-a")
        assert _remote_tip(origin, "SYNC-1") == opened.commit

        # Reconnect clone_a to origin, then simulate remote divergence between fetch and push:
        # remote tip becomes corrupted while clone_a holds stale parent commit.
        _git(clone_a, "remote", "set-url", "origin", str(origin))
        original_commit_fn = svc_a._commit
        corrupted_remote_holder: list[str] = []

        def _corrupt_remote_before_push(card: str, payload: dict[str, Any], parent: str) -> str:
            if not corrupted_remote_holder:
                corrupted_remote_holder.append(
                    _push_raw_claim_commit(origin, card, f"claim {card}\n{{corrupted-after-fetch", parent=parent)
                )
            return original_commit_fn(card, payload, parent)

        monkeypatch.setattr(svc_a, "_commit", _corrupt_remote_before_push)
        with pytest.raises(ClaimError, match="已变化|阻断覆盖|保留远端现场"):
            svc_a.release("SYNC-1", owner="alice")
        assert _remote_tip(origin, "SYNC-1") == corrupted_remote_holder[0]

        # Seat B reconnecting after the corruption also sees corrupted state and refuses to overwrite
        with pytest.raises(ClaimError, match="损坏|不可核验"):
            svc_b.open("SYNC-1", paths=["demo.txt"], goal="takeover", owner="bob")
        assert _remote_tip(origin, "SYNC-1") == corrupted_remote_holder[0]

    def test_renew_compares_utc_datetimes_instead_of_lexicographic_strings(self, tmp_path: Path) -> None:
        origin, clone_a, _ = _init_origin_and_clones(tmp_path)
        # +08:00 timestamp that is 6 hours in the future (longer than default 4h lease),
        # but with a different offset string so string max() would compare wrong offsets.
        future_plus8 = (datetime.now(UTC) + timedelta(hours=6)).astimezone(
            datetime.fromisoformat("2027-01-01T00:00:00+08:00").tzinfo
        )
        _push_raw_claim_commit(
            origin,
            "TZ-1",
            "claim TZ-1\n"
            + json.dumps(
                {
                    "owner": "alice",
                    "machine": "box-a",
                    "paths": ["demo.txt"],
                    "goal": "tz test",
                    "status": "active",
                    "claimed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "expires_at": future_plus8.isoformat(timespec="seconds"),
                }
            ),
        )
        svc_a = ClaimService(clone_a, machine="box-a")
        renewed = svc_a.renew("TZ-1", owner="alice")
        assert renewed.written is True
        assert renewed.corrupted is False
        renewed_utc = datetime.fromisoformat(renewed.expires_at).astimezone(UTC)
        expected_utc = future_plus8.astimezone(UTC).replace(microsecond=0)
        assert renewed_utc >= expected_utc
        assert renewed.expires_at.endswith("+00:00")

    def test_cli_claim_list_surfaces_corrupted_state_and_offline_view(self, tmp_path: Path) -> None:
        origin, clone_a, _ = _init_origin_and_clones(tmp_path)
        _push_raw_claim_commit(origin, "BAD-JSON", "claim BAD-JSON\n{broken")

        runner = CliRunner()
        res_json = runner.invoke(cli, ["-w", str(clone_a), "claim", "list", "--json"])
        assert res_json.exit_code == 0, res_json.output
        rows = json.loads(res_json.output)
        assert len(rows) == 1
        assert rows[0]["card"] == "BAD-JSON"
        assert rows[0]["corrupted"] is True
        assert rows[0]["free"] is False
        assert rows[0]["state_error"]

        res_text = runner.invoke(cli, ["-w", str(clone_a), "claim", "list"])
        assert res_text.exit_code == 0, res_text.output
        assert "状态损坏/不可核验" in res_text.output

        # Point origin to missing path and confirm --no-fetch still reads cached view offline
        _git(clone_a, "remote", "set-url", "origin", str(tmp_path / "missing-remote.git"))
        res_offline = runner.invoke(cli, ["-w", str(clone_a), "claim", "list", "--no-fetch", "--json"])
        assert res_offline.exit_code == 0, res_offline.output
        assert "BAD-JSON" in res_offline.output

    def test_normal_lifecycle_open_release_takeover_and_expired_reclaim(self, tmp_path: Path) -> None:
        origin, clone_a, clone_b = _init_origin_and_clones(tmp_path)
        svc_a = ClaimService(clone_a, machine="box-a")
        svc_b = ClaimService(clone_b, machine="box-b")

        c1 = svc_a.open("FLOW-1", paths=["demo.txt"], goal="seat A", owner="alice")
        assert c1.corrupted is False
        assert c1.free is False
        assert claim_refusal(clone_a, "FLOW-1", "alice", machine="box-a") == ""

        # Release and normal takeover by Seat B
        assert svc_a.release("FLOW-1", owner="alice") is True
        assert svc_a.release("FLOW-1", owner="alice") is False  # idempotent
        c2 = svc_b.open("FLOW-1", paths=["demo.txt"], goal="seat B", owner="bob")
        assert c2.owner == "bob"
        assert c2.free is False

        # Verified UTC-expired claim can be reclaimed with valid user-confirmation evidence
        past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat(timespec="seconds")
        _push_raw_claim_commit(
            origin,
            "EXP-1",
            "claim EXP-1\n"
            + json.dumps(
                {
                    "owner": "bob",
                    "machine": "box-b",
                    "paths": ["README.md"],
                    "goal": "expired",
                    "status": "active",
                    "claimed_at": (datetime.now(UTC) - timedelta(hours=5)).isoformat(timespec="seconds"),
                    "expires_at": past,
                }
            ),
        )
        reclaimed = svc_a.reclaim(
            "EXP-1",
            by="alice",
            reason="lease expired",
            approval_ref="user-confirmation:2027-01-02-owner-ok",
        )
        assert reclaimed.written is True
        assert reclaimed.status == "reclaimed"
        assert reclaimed.free is True
