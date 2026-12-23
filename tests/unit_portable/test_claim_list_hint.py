"""Team occupancy guidance uses the same installed CLI and keeps JSON clean."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_agent_onboard import _snapshot_tree, _team_fixture_project

from auto_pm.application.core.claim_service import Claim, ClaimService
from auto_pm.ui.cli.__main__ import cli


@pytest.fixture
def team(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(tmp_path / "profile"))
    root = tmp_path / "team"
    _team_fixture_project(root, "SW-2099-881")
    return root


def _check_hint(text: str) -> None:
    assert "main.py" not in text
    assert "本次 CLI" in text and "控制根" in text
    assert "联网" in text and "`claim list`" in text
    assert "`claim list --no-fetch`" in text and "可能过期" in text and "不能" in text


@pytest.mark.parametrize("as_json", [False, True])
def test_no_ledger_keeps_read_only_guidance(team: Path, as_json: bool) -> None:
    before = _snapshot_tree(team)
    args = ["-w", str(team), "--control-root", str(team)]
    runner = CliRunner()
    result = runner.invoke(cli, [*args, "pm", "orient", "SW-2099-881", *(["--json"] if as_json else [])])
    assert result.exit_code == 0, result.output
    if as_json:
        assert isinstance(json.loads(result.stdout), dict)
    notice = result.stderr if as_json else result.stdout
    assert "[无账本]" in notice and "不要执行 continuity、pm 写命令" in notice
    _check_hint(next(line for line in notice.splitlines() if "[无账本]" in line))
    offline = runner.invoke(cli, [*args, "claim", "list", "--no-fetch", "--json"])
    assert offline.exit_code == 0 and json.loads(offline.stdout) == []
    assert "离线视图" in offline.stderr and _snapshot_tree(team) == before


def test_cached_claim_hint_stays_offline_and_json_keeps_claims(team: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = _snapshot_tree(team)
    reads: list[bool] = []

    def cached(self: ClaimService, *, fetch: bool = True) -> list[Claim]:
        reads.append(fetch)
        return [Claim("101", "fixture", "test", (), "", "", "", expires_at="2099-01-01T00:00:00+00:00")]

    monkeypatch.setattr(ClaimService, "all_claims", cached)
    args = ["-w", str(team), "--control-root", str(team), "pm", "control-root-status"]
    runner = CliRunner()
    result = runner.invoke(cli, args)
    assert result.exit_code == 0 and "[领卡占位]" in result.stderr
    _check_hint(next(line for line in result.stderr.splitlines() if "[领卡占位]" in line and "claim list" in line))
    data = runner.invoke(cli, [*args, "--json"])
    assert data.exit_code == 0 and json.loads(data.stdout)["claims"][0]["card"] == "101"
    assert "[领卡占位]" not in data.stderr and reads == [False, False]
    assert _snapshot_tree(team) == before
