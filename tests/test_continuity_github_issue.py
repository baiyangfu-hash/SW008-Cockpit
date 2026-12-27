"""Exercise the production Click route using only synthetic REST records and an empty home."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from auto_pm.ui.cli.__main__ import cli

API = "https://api.github.com/repos/example/sample"
OBSERVED = "2025-01-01T00:00:00Z"


def record(number: int = 5) -> dict[str, object]:
    return {
        "id": 7000000000 + number,
        "number": number,
        "repository_url": API,
        "url": f"{API}/issues/{number}",
        "html_url": f"https://github.com/example/sample/issues/{number}",
        "state": "open",
        "title": "说明书",
        "body": "第一行\n第二行",
        "created_at": "2024-10-02T00:00:00Z",
        "updated_at": OBSERVED,
        "closed_at": None,
    }


@pytest.fixture(autouse=True)
def empty_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    for key in (
        "HOME",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.delenv("AUTO_PM_CONTROL_ROOT", raising=False)
    monkeypatch.delenv("AUTO_PM_WORKSPACE", raising=False)


def invoke(
    value: object,
    *,
    repo: str = "example/sample",
    digest: str | None = None,
    observed: str = OBSERVED,
    expires: str | None = None,
    separator: bool = False,
) -> Result:
    raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    args = [
        "--workspace",
        "absent",
        "continuity",
        *(["--"] if separator else []),
        "github-issue",
        "--public-repo",
        repo,
        "--sha256",
        digest or hashlib.sha256(raw).hexdigest(),
        "--observed-at",
        observed,
        "--expires-at",
        expires or tomorrow,
    ]
    result = CliRunner().invoke(cli, args, input=raw)
    assert not list(Path.cwd().iterdir())
    return result


@pytest.mark.parametrize("separator", [False, True])
def test_read_only_without_app_context(separator: bool) -> None:
    done = invoke(record(), separator=separator)
    assert done.exit_code == 0, done.output
    for expected in (
        "example/sample#5 [open]",
        "说明书",
        "第一行 第二行",
        "不构成审批或执行授权",
        "https://github.com/example/sample/issues/5",
        OBSERVED,
        "失效",
    ):
        assert expected in done.stdout


def test_closed_and_empty_body() -> None:
    closed = dict(record(6), state="closed", closed_at=OBSERVED, body=None)
    result = invoke([record(), closed])
    assert result.exit_code == 0
    assert "#6 [closed]" in result.stdout and "（空）" in result.stdout


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"html_url": "https://github.com/example/sample/issues/500"}, "来源"),
        ({"url": API + "/issues/5"}, "来源"),
        ({"repository_url": API + "2"}, "来源"),
        ({"repository": {"full_name": "example/sample", "private": True}}, "公开仓库"),
        ({"pull_request": {}}, "PR"),
        ({"number": True}, "编号"),
        ({"id": 0}, "编号"),
        ({"title": " "}, "标题"),
        ({"state": "approved"}, "状态"),
        ({"body": []}, "正文"),
        ({"updated_at": "2025-01-01T00:00:01Z"}, "时间"),
        ({"created_at": "2024-02-30T00:00:00Z"}, "时间"),
        ({"closed_at": OBSERVED}, "关闭"),
        ({"id": record()["id"]}, "重复"),
    ],
)
def test_reject_whole_batch(change: dict[str, object], reason: str) -> None:
    result = invoke([record(), {**record(6), **change}])
    assert result.exit_code == 1 and reason in result.stderr
    assert not result.stdout


def test_duplicate_number_with_different_id() -> None:
    result = invoke([record(), dict(record(), id=42)])
    assert result.exit_code == 1 and "重复" in result.stderr and not result.stdout


@pytest.mark.parametrize("raw", [b'{"id":1,"id":2}', b"[]", b"NaN", b"\xff", b" " * 1048577])
def test_bad_input(raw: bytes) -> None:
    result = invoke(raw)
    assert result.exit_code == 1 and result.stderr and not result.stdout


def test_wrong_repository_or_digest() -> None:
    other = invoke(record(), repo="example/other")
    mismatch = invoke(record(), digest="0" * 64)
    assert other.exit_code == mismatch.exit_code == 1
    assert "来源" in other.stderr and "SHA-256" in mismatch.stderr


def test_observation_and_expiration() -> None:
    boundary = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    expired = invoke(record(), expires=boundary)
    invalid = invoke(record(), expires=OBSERVED)
    future = invoke(record(), observed="2099-01-01T00:00:00Z", expires="2100-01-01T00:00:00Z")
    assert expired.exit_code == invalid.exit_code == future.exit_code == 1
    assert "已过期" in expired.stderr and "有效区间" in invalid.stderr and "未来" in future.stderr
