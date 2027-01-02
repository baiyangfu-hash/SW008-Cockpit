"""Windows gate messages use synthetic files only. The orientation query is the real CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from auto_pm.infrastructure import memory_gate_status as gate
from auto_pm.ui.cli.__main__ import cli
from tests.unit_portable.test_agent_onboard import _snapshot_tree, _team_fixture_project

_UNAVAILABLE = ("setup_env.bat", "install_memory_gate.ps1", "memory_gate.pin.json", "-Repair", "UAC", "有新版本")


@pytest.mark.parametrize(
    ("case", "state", "expected"),
    [
        ("absent", "not_installed", "未检测到安装"),
        ("partial", "unreadable", "状态未核验"),
        ("missing-beat", "stale", "未读到有效心跳"),
        ("late", "stale", "心跳超时"),
        ("no-pin", "running", "版本未核验"),
        ("no-record", "running", "版本未核验"),
        ("different", "running", "与指定版本不一致"),
        ("match", "running", "与指定版本一致"),
    ],
)
def test_windows_gate_text(tmp_path: Path, case: str, state: str, expected: str) -> None:
    root, pin = tmp_path / "synthetic-gate", tmp_path / "pin.json"
    if case != "absent":
        root.mkdir()
    if case != "no-pin":
        pin.write_text(json.dumps({"bundle_sha256": "a" * 64}), encoding="utf-8")
    if case not in {"absent", "partial"}:
        digest = "b" if case == "different" else "a"
        installed = {} if case == "no-record" else {"bundle_sha256": digest * 64}
        (root / "manifest.json").write_text(json.dumps(installed), encoding="utf-8")
        if case != "missing-beat":
            (root / "state").mkdir()
            beat = 40 if case == "late" else 99
            (root / "state/state.json").write_text(json.dumps({"heartbeat": beat}), encoding="utf-8")
    before = _snapshot_tree(tmp_path)
    result = gate.read_gate_status(platform="win32", now=100, install_dir=root, pin_file=pin)
    assert result is not None and result.state == state
    line = result.line()
    assert expected in line and not any(token in line for token in _UNAVAILABLE)
    if state != "running":
        assert all(token in line for token in ("未核验", "暂停", "维护者", "pm orient", "旧环境"))
    elif case == "match":
        assert "暂停" not in line and "未核验" not in line
    else:
        assert "如任务要求指定版本" in line and "暂停" in line
    assert result.update_available == (case == "different")
    assert _snapshot_tree(tmp_path) == before
    print(case, line)


@pytest.mark.parametrize("case", ["absent", "read-error"])
def test_orient_preserves_json_and_reports_hint_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    root, pid = tmp_path / "team", "SW-2099-881"
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    _team_fixture_project(root, pid)
    before = _snapshot_tree(root)
    reader = gate.read_gate_status

    def synthetic(*, workspace_root: Path) -> gate.GateStatus | None:
        assert workspace_root == root
        if case == "read-error":
            raise OSError("synthetic-private")
        return reader(platform="win32", install_dir=tmp_path / "absent", pin_file=tmp_path / "absent-pin")

    monkeypatch.setattr(gate, "read_gate_status", synthetic)
    args = ["-w", str(root), "--control-root", str(root), "pm", "orient", pid]
    runner = CliRunner()
    text = runner.invoke(cli, args)
    machine = runner.invoke(cli, [*args, "--json"])
    assert text.exit_code == machine.exit_code == 0
    data = json.loads(machine.stdout)
    assert data["context"]["subject_project_id"] == pid and data["next_legal_action"] == "USE_INBOX"
    assert "总闸" not in machine.stdout
    hint = next(line for line in machine.stderr.splitlines() if "总闸" in line)
    assert hint in (text.stdout if case == "absent" else text.stderr)
    assert "暂停" in hint and "未核验" in hint and "synthetic-private" not in hint
    assert not any(token in hint for token in _UNAVAILABLE)
    assert before == _snapshot_tree(root)
    print(case, "CLI text + JSON rc=0 / USE_INBOX / unchanged /", hint)
