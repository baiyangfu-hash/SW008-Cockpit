"""Unit tests for portable Fault (a) ZIP SHA-256 and proxy-event independent readback."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from tests.fault_a_portable_acceptance import (
    FAULT_SCOPE,
    ZIP_NAME,
    readback_fault_a_receipt,
    summarize_and_verify_proxy_events,
)

COMMIT = "24e973004ba848155537b967c774b6cd47abbea9"


def _make_kit(tmp_path: Path, *, events: list[dict[str, Any]] | None = None, **overrides: Any) -> Path:
    kit = tmp_path / "kit"
    (kit / "acceptance").mkdir(parents=True)
    zip_bytes = b"synthetic-portable-zip-bytes"
    zip_path = kit / ZIP_NAME
    zip_path.write_bytes(zip_bytes)
    zip_sha = hashlib.sha256(zip_bytes).hexdigest()

    default_events = [
        {"phase": "phase1_online", "host": "api.github.com", "action": "allowed"},
        {"phase": "phase2_fault_a", "host": "example.com", "action": "allowed"},
        {"phase": "phase2_fault_a", "host": "api.github.com", "action": "blocked"},
        {"phase": "phase3_recovered", "host": "api.github.com", "action": "allowed"},
    ]
    receipt: dict[str, Any] = {
        "ok": True,
        "zip_sha256": zip_sha,
        "fault_scope": FAULT_SCOPE,
        "bundle_build": {"packaging_commit": COMMIT},
        "phases": {
            "phase1_online": {"gui_state": "connected", "gui_message": "已连接"},
            "phase2_fault_a": {
                "gui_state": "unavailable",
                "gui_message": "仅 GitHub 不可达，本地功能照常，未核验远端门禁",
                "external_https": {"ok": True, "status": 200},
            },
            "phase3_recovered": {"gui_state": "connected", "gui_message": "已恢复"},
        },
        "proxy_events": default_events if events is None else events,
    }
    receipt.update(overrides)
    (kit / "acceptance" / "fault-a-report.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return kit


def test_readback_verifies_zip_sha256_and_proxy_proof(tmp_path: Path) -> None:
    kit = _make_kit(tmp_path)
    verified = readback_fault_a_receipt(kit, COMMIT)
    assert verified["packaging_commit"] == COMMIT
    assert verified["fault_scope"] == FAULT_SCOPE
    assert verified["proxy_proof"] == {
        "phase1_online_github_allowed": 1,
        "phase2_fault_a_github_blocked": 1,
        "phase2_fault_a_non_github_allowed": 1,
        "phase3_recovered_github_allowed": 1,
    }


def test_readback_rejects_tampered_zip_sha256(tmp_path: Path) -> None:
    kit = _make_kit(tmp_path)
    (kit / ZIP_NAME).write_bytes(b"different-zip-payload")
    with pytest.raises(ValueError, match="SHA-256"):
        readback_fault_a_receipt(kit, COMMIT)


def test_readback_rejects_missing_github_block_in_proxy_events(tmp_path: Path) -> None:
    events = [
        {"phase": "phase1_online", "host": "api.github.com", "action": "allowed"},
        {"phase": "phase2_fault_a", "host": "example.com", "action": "allowed"},
        {"phase": "phase3_recovered", "host": "api.github.com", "action": "allowed"},
    ]
    kit = _make_kit(tmp_path, events=events)
    with pytest.raises(ValueError, match="phase2_fault_a_github_blocked"):
        readback_fault_a_receipt(kit, COMMIT)


def test_readback_rejects_missing_non_github_allow_during_fault(tmp_path: Path) -> None:
    events = [
        {"phase": "phase1_online", "host": "api.github.com", "action": "allowed"},
        {"phase": "phase2_fault_a", "host": "api.github.com", "action": "blocked"},
        {"phase": "phase3_recovered", "host": "api.github.com", "action": "allowed"},
    ]
    with pytest.raises(ValueError, match="phase2_fault_a_non_github_allowed"):
        summarize_and_verify_proxy_events(events)


def test_readback_rejects_commit_mismatch_and_offline_mislabeling(tmp_path: Path) -> None:
    kit = _make_kit(tmp_path)
    with pytest.raises(ValueError, match="expected commit"):
        readback_fault_a_receipt(kit, "0" * 40)

    bad_msg_kit = _make_kit(tmp_path / "bad_msg")
    receipt_path = bad_msg_kit / "acceptance" / "fault-a-report.json"
    data = json.loads(receipt_path.read_text(encoding="utf-8"))
    data["phases"]["phase2_fault_a"]["gui_message"] = "整机断网"
    receipt_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="offline host"):
        readback_fault_a_receipt(bad_msg_kit, COMMIT)
