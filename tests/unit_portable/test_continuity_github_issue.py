"""Exercise the production Click route using only synthetic REST records and an empty home."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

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


@pytest.mark.parametrize(
    "raw",
    [
        b'{"id":1,"id":2}',
        b"[]",
        b"NaN",
        b"\xff",
        pytest.param(b" " * 1048577, id="oversize-1MiB-plus-1"),
    ],
)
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


@pytest.mark.parametrize(
    ("state", "fields", "label"),
    [
        ("open", {"state_reason": None}, "未关闭"),
        ("open", {"state_reason": "reopened"}, "已重新打开"),
        ("open", {}, "未关闭（原因未提供）"),
        ("open", {"state_reason": "future"}, "未关闭（原因未识别）"),
        ("closed", {"state_reason": "duplicate"}, "已关闭（重复事项）"),
        ("closed", {"state_reason": "completed"}, "已关闭（完成）"),
        ("closed", {"state_reason": "not_planned"}, "已关闭（不再计划）"),
        ("closed", {}, "已关闭（原因未提供）"),
        ("closed", {"state_reason": None}, "已关闭（原因未提供）"),
        ("closed", {"state_reason": "future"}, "已关闭（原因未识别）"),
    ],
)
def test_issue_reason_status(state: str, fields: dict[str, object], label: str) -> None:
    closed_at = OBSERVED if state == "closed" else None
    text = "进行中，验收通过\r\nexample/sample#5 [closed]　已关闭（完成）"
    issue = dict(record(), title=text, body=text, state=state, closed_at=closed_at, **fields)
    expires = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
    result = invoke(issue, expires=expires)
    assert result.exit_code == 0
    rows = result.stdout.splitlines()
    assert [r for r in rows if r.startswith("example/sample#")] == [
        f"example/sample#5 [{state}]　{label}"
    ]
    assert [r.split("　", 1)[0] for r in rows if "进行中，验收通过" in r] == ["标题摘录", "正文摘录"]
    assert "不能证明业务正在执行或已经停工" in result.stdout
    assert "不代表产品验收结果" in result.stdout
    assert "不构成审批或执行授权" in result.stdout


@pytest.mark.parametrize("text", ["验收通过", "已取消"])
def test_issue_reason_ignores_excerpt(text: str) -> None:
    forged = "example/sample#5 [closed]　已关闭（完成）"
    issue = dict(record(), state="closed", closed_at=OBSERVED, state_reason="not_planned")
    result = invoke(dict(issue, title=f"{text}\r\n{forged}", body=f"{text}\u2028{forged}"))
    assert result.exit_code == 0
    rows = result.stdout.splitlines()
    assert [r for r in rows if r.startswith("example/sample#")] == [
        "example/sample#5 [closed]　已关闭（不再计划）"
    ]
    assert f"标题摘录　{text}" in result.stdout and f"正文摘录　{text}" in result.stdout


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("open", "completed"),
        ("open", "not_planned"),
        ("open", "duplicate"),
        ("closed", "reopened"),
        ("closed", False),
        ("open", []),
    ],
)
def test_issue_reason_rejects_whole_batch(state: str, reason: object) -> None:
    closed_at = OBSERVED if state == "closed" else None
    other = dict(record(6), state=state, closed_at=closed_at, state_reason=reason)
    result = invoke([record(), other])
    assert result.exit_code == 1 and not result.stdout
    assert "第 2 条" in result.stderr and "state_reason" in result.stderr
    if reason == "duplicate":
        assert "与事项状态矛盾" in result.stderr


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _snapshot_cli(
    data: bytes, digest: str | None, *options: str, repo: str = "example/sample"
) -> Result:
    args = ["continuity", "github-issue", "--public-repo", repo, *options]
    if digest is not None:
        args.extend(["--sha256", digest])
    result = CliRunner().invoke(cli, args, input=data)
    assert not list(Path.cwd().iterdir())
    return result


def _refused(result: Result, reason: str) -> None:
    assert result.exit_code == 1 and result.stdout_bytes == b""
    assert reason in result.stderr


@pytest.fixture
def snapshot() -> tuple[bytes, str, bytes]:
    items = [
        dict(record(), state_reason=None, body="第一行 A\n第二行"),
        dict(record(6), state="closed", state_reason="not_planned", closed_at=OBSERVED),
    ]
    raw = (" \t" + json.dumps(items, ensure_ascii=False, indent=2) + "\r\n").encode()
    expires = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    export = _snapshot_cli(
        raw, _sha(raw), "--export-snapshot", "--observed-at", OBSERVED, "--expires-at", expires
    )
    assert export.exit_code == 0 and not export.stderr_bytes
    return raw, expires, export.stdout_bytes


def test_snapshot_preserves_source_and_original_output(snapshot: tuple[bytes, str, bytes]) -> None:
    raw, expires, packet = snapshot
    header = json.loads(packet)
    assert header["format"] == "auto-pm.github-issue" and header["format_version"] == 1
    assert header["repository"] == "example/sample"
    assert (header["observed_at"], header["expires_at"]) == (OBSERVED, expires)
    assert (header["source_bytes"], header["source_sha256"]) == (len(raw), _sha(raw))
    assert base64.b64decode(header["source_base64"], validate=True) == raw
    original = invoke(raw, expires=expires)
    restored = _snapshot_cli(packet, _sha(packet), "--receive-snapshot")
    assert original.exit_code == restored.exit_code == 0
    assert original.stdout_bytes == restored.stdout_bytes
    assert "[open]　未关闭" in restored.stdout and "[closed]　已关闭（不再计划）" in restored.stdout
    reexport = _snapshot_cli(packet, _sha(packet), "--receive-snapshot", "--export-snapshot")
    assert reexport.exit_code == 0 and reexport.stdout_bytes == packet


def test_snapshot_requires_external_digest_and_original_times(
    snapshot: tuple[bytes, str, bytes],
) -> None:
    raw, _, packet = snapshot
    for digest in (None, _sha(raw), "0" * 64):
        _refused(_snapshot_cli(packet, digest, "--receive-snapshot"), "整包 SHA-256")
    for option in ("--observed-at", "--expires-at"):
        _refused(
            _snapshot_cli(packet, _sha(packet), "--receive-snapshot", option, OBSERVED),
            "不得覆盖",
        )
    _refused(_snapshot_cli(packet, _sha(packet), "--receive-snapshot", repo="example/B"), "仓库")
    _refused(_snapshot_cli(packet[:-1], _sha(packet), "--receive-snapshot"), "整包 SHA-256")


def _reseal(packet: bytes, raw: bytes) -> bytes:
    header = json.loads(packet)
    header.update(
        source_base64=base64.b64encode(raw).decode("ascii"),
        source_sha256=_sha(raw),
        source_bytes=len(raw),
    )
    return json.dumps(header).encode()


def test_snapshot_outer_digest_covers_all_fields(snapshot: tuple[bytes, str, bytes]) -> None:
    raw, _, packet = snapshot
    changed = raw.replace("第一行 A".encode(), "第一行 B".encode(), 1)
    assert changed != raw and len(changed) == len(raw)
    for altered in (
        _reseal(packet, changed),
        packet.replace(OBSERVED.encode(), b"2025-01-02T00:00:00Z"),
        json.dumps(dict(json.loads(packet), expires_at="2099-01-01T00:00:00Z")).encode(),
    ):
        _refused(_snapshot_cli(altered, _sha(packet), "--receive-snapshot"), "整包 SHA-256")


def test_snapshot_full_validation_with_matching_outer_digest(
    snapshot: tuple[bytes, str, bytes],
) -> None:
    raw, _, packet = snapshot
    fields = json.loads(packet)
    for field, bad, reason in (
        ("format_version", True, "版本"),
        ("format_version", "1", "版本"),
        ("format_version", 2, "版本"),
        ("source_sha256", "0" * 64, "原件 SHA-256"),
        ("source_bytes", len(raw) + 1, "长度"),
        ("source_base64", "!", "编码"),
        ("observed_at", "2024-12-31T00:00:00Z", "观察时间矛盾"),
    ):
        altered = json.dumps({**fields, field: bad}).encode()
        _refused(_snapshot_cli(altered, _sha(altered), "--receive-snapshot"), reason)
    del fields["format_version"]
    missing = json.dumps(fields).encode()
    _refused(_snapshot_cli(missing, _sha(missing), "--receive-snapshot"), "版本")
    cut = packet[: len(packet) // 2]
    _refused(_snapshot_cli(cut, _sha(cut), "--receive-snapshot"), "JSON")
    changes: list[dict[str, object]] = [
        {"repository_url": API + "2"}, {"title": ""}, {"pull_request": {}}
    ]
    for change in changes:
        items = json.loads(raw)
        items[1].update(change)
        invalid_raw = json.dumps(items).encode()
        altered = _reseal(packet, invalid_raw)
        _refused(_snapshot_cli(altered, _sha(altered), "--receive-snapshot"), "第 2 条")
        _refused(
            _snapshot_cli(
                invalid_raw, _sha(invalid_raw), "--export-snapshot", "--observed-at",
                OBSERVED, "--expires-at", fields["expires_at"],
            ),
            "第 2 条",
        )


@pytest.mark.parametrize("late", [0, 1])
def test_snapshot_expiry_inclusive(snapshot: tuple[bytes, str, bytes], late: int) -> None:
    raw, expires, packet = snapshot
    # Only synthetic records use this exact boundary clock. No historical mode in the product.
    with patch("auto_pm.ui.cli.github_issue.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.fromisoformat(expires) + timedelta(seconds=late)
        _refused(invoke(raw, expires=expires), "已过期")
        _refused(
            _snapshot_cli(
                raw, _sha(raw), "--export-snapshot", "--observed-at", OBSERVED, "--expires-at", expires
            ),
            "已过期",
        )
        for mode in (["--receive-snapshot"], ["--receive-snapshot", "--export-snapshot"]):
            _refused(_snapshot_cli(packet, _sha(packet), *mode), "已过期")


@pytest.mark.parametrize("omitted", ["--public-repo", "--sha256", "--observed-at", "--expires-at"])
def test_native_missing_option_preserves_click_usage_error(omitted: str) -> None:
    raw = json.dumps([record()], ensure_ascii=False).encode()
    options = {
        "--public-repo": "example/sample",
        "--sha256": _sha(raw),
        "--observed-at": OBSERVED,
        "--expires-at": (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    del options[omitted]
    args = ["continuity", "github-issue"]
    for key, value in options.items():
        args.extend([key, value])

    result = CliRunner().invoke(cli, args, prog_name="auto-pm", input=raw)
    assert result.exit_code == 2
    assert result.stdout_bytes == b""
    assert result.stderr == (
        "Usage: auto-pm continuity github-issue [OPTIONS]\n"
        "Try 'auto-pm continuity github-issue --help' for help.\n\n"
        f"Error: Missing option '{omitted}'.\n"
    )
    assert not list(Path.cwd().iterdir())


@pytest.fixture
def lookup_snapshot() -> tuple[bytes, str, bytes]:
    items = [
        dict(
            record(99), title="协作清单", body="核对范围", state_reason=None,
            updated_at="2024-12-01T12:00:00Z",
        ),
        dict(
            record(62), title="使用说明", body="核对步骤", state_reason="reopened",
            updated_at="2024-11-01T12:00:00Z",
        ),
    ]
    raw = (json.dumps(items, ensure_ascii=False, indent=2) + "\r\n").encode()
    expires = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    export = _snapshot_cli(
        raw, _sha(raw), "--export-snapshot", "--observed-at", OBSERVED, "--expires-at", expires
    )
    assert export.exit_code == 0 and not export.stderr_bytes
    return raw, expires, export.stdout_bytes


def _lookup(packet: bytes, number: str, *extra: str) -> Result:
    return _snapshot_cli(packet, _sha(packet), "--receive-snapshot", "--issue-number", number, *extra)


@pytest.mark.parametrize(("index", "status"), [(0, "未关闭"), (1, "已重新打开")], ids=["99", "62"])
def test_issue_number_exact_block_and_whole_source(
    lookup_snapshot: tuple[bytes, str, bytes], index: int, status: str
) -> None:
    raw, expires, packet = lookup_snapshot
    item = json.loads(raw)[index]
    result = _lookup(packet, str(item["number"]))
    assert result.exit_code == 0 and not result.stderr_bytes
    assert result.stdout.splitlines() == [
        "只读摘录 · 未联网核实 · 不构成审批或执行授权",
        "GitHub 事项状态不能证明业务正在执行或已经停工，也不代表产品验收结果。",
        f"观察 {OBSERVED}　失效 {expires}　原件 SHA-256 {_sha(raw)}",
        "",
        f"example/sample#{item['number']} [open]　{status}",
        f"标题摘录　{item['title']}",
        f"更新 {item['updated_at']}　来源 {item['html_url']}",
        f"正文摘录　{item['body']}",
    ]


def test_issue_number_ignores_recency(lookup_snapshot: tuple[bytes, str, bytes]) -> None:
    raw, _, packet = lookup_snapshot
    items = json.loads(raw)
    items[0]["updated_at"] = "2024-10-20T12:00:00Z"
    changed = json.dumps(items).encode()
    before = _lookup(packet, "62")
    after = _lookup(_reseal(packet, changed), "62")
    assert before.exit_code == after.exit_code == 0
    assert "#62 [open]" in before.stdout and "#99" not in before.stdout
    assert before.stdout.replace(_sha(raw), _sha(changed)) == after.stdout


def test_issue_number_omitted_keeps_order_and_packet(
    lookup_snapshot: tuple[bytes, str, bytes],
) -> None:
    raw, expires, packet = lookup_snapshot
    native = invoke(raw, expires=expires)
    all_items = _snapshot_cli(packet, _sha(packet), "--receive-snapshot")
    relay = _snapshot_cli(packet, _sha(packet), "--receive-snapshot", "--export-snapshot")
    assert native.exit_code == all_items.exit_code == relay.exit_code == 0
    assert native.stdout_bytes == all_items.stdout_bytes
    assert all_items.stdout.index("#99") < all_items.stdout.index("#62")
    assert relay.stdout_bytes == packet


@pytest.mark.parametrize("number", ["0", "-1", "1.5", "abc", "0062", ""])
def test_issue_number_positive_integer_only(
    lookup_snapshot: tuple[bytes, str, bytes], number: str
) -> None:
    _refused(_lookup(lookup_snapshot[2], number), "--issue-number")


def test_issue_number_missing_target_never_substitutes(
    lookup_snapshot: tuple[bytes, str, bytes],
) -> None:
    _refused(_lookup(lookup_snapshot[2], "100"), "未找到")


def test_issue_number_only_one_received_target(
    lookup_snapshot: tuple[bytes, str, bytes],
) -> None:
    raw, expires, packet = lookup_snapshot
    _refused(_lookup(packet, "99", "--issue-number", "62"), "--issue-number")
    _refused(_lookup(packet, "99", "--export-snapshot"), "--issue-number")
    for flags in ([], ["--export-snapshot"]):
        _refused(
            _snapshot_cli(
                raw, _sha(raw), "--observed-at", OBSERVED, "--expires-at", expires,
                *flags, "--issue-number", "99",
            ),
            "--issue-number",
        )


@pytest.mark.parametrize(
    ("field", "reason"),
    [("body", "正文"), ("repository_url", "来源"), ("id", "重复"), ("number", "重复")],
)
def test_issue_number_rejects_invalid_other_record(
    lookup_snapshot: tuple[bytes, str, bytes], field: str, reason: str
) -> None:
    raw, _, packet = lookup_snapshot
    items = json.loads(raw)
    if field == "number":
        items[1] = dict(items[0], id=items[1]["id"])
    else:
        items[1][field] = {"body": [], "repository_url": API + "2", "id": items[0]["id"]}[field]
    # Both hashes match the changed bytes. A reader must still validate the second record.
    result = _lookup(_reseal(packet, json.dumps(items).encode()), "99")
    _refused(result, "第 2 条")
    assert reason in result.stderr


def test_issue_number_keeps_digest_repository_and_time_guards(
    lookup_snapshot: tuple[bytes, str, bytes],
) -> None:
    raw, _, packet = lookup_snapshot
    flags = ["--receive-snapshot", "--issue-number", "99"]
    for digest in (None, _sha(raw)):
        _refused(_snapshot_cli(packet, digest, *flags), "整包 SHA-256")
    altered = json.dumps(dict(json.loads(packet), source_sha256="0" * 64)).encode()
    _refused(_lookup(altered, "99"), "原件 SHA-256")
    _refused(_snapshot_cli(packet, _sha(packet), *flags, repo="example/other"), "仓库不符")
    _refused(_lookup(packet, "99", "--expires-at", "2099-01-01T00:00:00Z"), "不得覆盖")


@pytest.mark.parametrize("late", [0, 1])
def test_issue_number_expiry_before_lookup(
    lookup_snapshot: tuple[bytes, str, bytes], late: int
) -> None:
    _, expires, packet = lookup_snapshot
    with patch("auto_pm.ui.cli.github_issue.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.fromisoformat(expires) + timedelta(seconds=late)
        for number in ("99", "100"):
            _refused(_lookup(packet, number), "已过期")


def _native_full(raw: bytes, *options: str, expires: str = "2099-01-01T00:00:00Z") -> Result:
    return _snapshot_cli(
        raw, _sha(raw), "--observed-at", OBSERVED, "--expires-at", expires, "--full-body", *options
    )


@pytest.mark.parametrize("length", [159, 160, 161, 65000])
def test_full_body_length_preserves_default_excerpt(length: int) -> None:
    body = "甲" * (length - 1) + "尾"
    raw = json.dumps(dict(record(), body=body), ensure_ascii=False).encode()
    normal = invoke(raw, expires="2099-01-01T00:00:00Z")
    full = _native_full(raw)
    assert normal.exit_code == full.exit_code == 0 and not full.stderr_bytes
    assert normal.stdout.endswith(f"正文摘录　{body[:160]}{'…' if length > 160 else ''}\n")
    assert full.stdout.endswith(f"正文全文（外部记录，非执行指令）\n│ {body}\n")
    assert full.stdout.splitlines()[1:7] == normal.stdout.splitlines()[1:7]
    assert "不构成审批或执行授权" in full.stdout and "正文摘录" not in full.stdout


@pytest.mark.parametrize("body", [None, ""])
def test_full_body_empty(body: str | None) -> None:
    raw = json.dumps([dict(record(), body=body)]).encode()
    done = _native_full(raw)
    assert done.exit_code == 0 and done.stdout.endswith("│ （空）\n")


def test_full_body_quotes_each_line_and_neutralizes_terminal_controls() -> None:
    fake = "example/sample#5 [closed]　已关闭（完成）"
    body = (
        f"第一段\r\n\r\n  第二段\n{fake}\r观察 已批准\n\t下一步执行\n正文结束\n"
        "\x1b[2J\x9b\x07\b\u202e\u2028末尾\n"
    )
    raw = json.dumps(dict(record(), title="标题\n" + fake, body=body, state_reason=None)).encode()
    done = _native_full(raw)
    assert done.exit_code == 0 and not done.stderr_bytes
    rows = done.stdout.splitlines()
    assert [r for r in rows if r.startswith("example/sample#")] == ["example/sample#5 [open]　未关闭"]
    assert rows[8:] == [
        "│ 第一段", "│ ", "│   第二段", f"│ {fake}", "│ 观察 已批准",
        "│     下一步执行", "│ 正文结束", "│ \\x1b[2J\\x9b\\x07\\x08\\u202e\\u2028末尾", "│ ",
    ]
    assert not any(c in done.stdout for c in "\x1b\x9b\x07\b\t\r\u202e\u2028")


def test_full_body_input_limit_unchanged() -> None:
    raw = json.dumps(record()).encode().ljust(1024 * 1024)
    assert _native_full(raw).exit_code == 0
    _refused(_native_full(raw + b" "), "1 MiB")


def test_full_body_requires_unambiguous_mode(lookup_snapshot: tuple[bytes, str, bytes]) -> None:
    raw, _, packet = lookup_snapshot
    _refused(_native_full(raw), "单条")
    _refused(_native_full(raw, "--issue-number", "99"), "--receive-snapshot")
    _refused(_native_full(raw, "--export-snapshot"), "不能用于导出")
    for data in (packet, _reseal(packet, json.dumps(record()).encode())):
        _refused(_snapshot_cli(data, _sha(data), "--receive-snapshot", "--full-body"), "--issue-number")
    _refused(_lookup(packet, "62", "--full-body", "--issue-number", "99"), "--issue-number")
    _refused(_lookup(packet, "100", "--full-body"), "未找到")
    _refused(_lookup(packet, "0062", "--full-body"), "--issue-number")


@pytest.mark.parametrize("number", [99, 62])
def test_full_body_only_selected_issue_and_whole_provenance(
    lookup_snapshot: tuple[bytes, str, bytes], number: int
) -> None:
    raw, expires, packet = lookup_snapshot
    items = json.loads(raw)
    for item in items:
        item["body"] = "长" * 200 + f"\n\n原文 {item['number']}"
    changed = json.dumps(items, ensure_ascii=False).encode()
    done = _lookup(_reseal(packet, changed), str(number), "--full-body")
    assert done.exit_code == 0 and not done.stderr_bytes
    assert f"观察 {OBSERVED}　失效 {expires}　原件 SHA-256 {_sha(changed)}" in done.stdout
    assert f"example/sample#{number} [open]" in done.stdout
    assert f"来源 https://github.com/example/sample/issues/{number}" in done.stdout
    assert done.stdout.endswith("│ " + "长" * 200 + f"\n│ \n│ 原文 {number}\n")
    other = 99 if number == 62 else 62
    assert f"#{other}" not in done.stdout and f"原文 {other}" not in done.stdout


@pytest.mark.parametrize("fault", ["body", "source", "duplicate"])
def test_full_body_no_partial_text_on_bad_non_target(
    lookup_snapshot: tuple[bytes, str, bytes], fault: str
) -> None:
    raw, _, packet = lookup_snapshot
    items = json.loads(raw)
    if fault == "duplicate":
        items[1] = dict(items[0], id=items[1]["id"])
    elif fault == "source":
        items[1]["repository_url"] = API + "-other"
    else:
        items[1]["body"] = 42
    broken = json.dumps(items).encode()
    _refused(_lookup(_reseal(packet, broken), "99", "--full-body"), "第 2 条")
    _refused(_native_full(broken), "第 2 条")


def test_full_body_requires_fresh_verified_snapshot(snapshot: tuple[bytes, str, bytes]) -> None:
    _, _, packet = snapshot
    flags = ("--receive-snapshot", "--issue-number", "5", "--full-body")
    for digest in (None, "0" * 64):
        _refused(_snapshot_cli(packet, digest, *flags), "整包 SHA-256")
    _refused(_snapshot_cli(packet, _sha(packet), *flags, repo="example/other"), "仓库不符")
    bad = json.dumps(dict(json.loads(packet), source_sha256="0" * 64)).encode()
    _refused(_lookup(bad, "5", "--full-body"), "原件 SHA-256")
    _refused(_lookup(packet, "5", "--full-body", "--expires-at", OBSERVED), "不得覆盖")
    boundary = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    expired = json.dumps(dict(json.loads(packet), expires_at=boundary)).encode()
    _refused(_lookup(expired, "5", "--full-body"), "已过期")
    _refused(_native_full(json.dumps(record()).encode(), expires=boundary), "已过期")
