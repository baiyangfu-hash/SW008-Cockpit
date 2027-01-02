"""Read public GitHub REST issue responses from stdin without a workspace or ledger."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
import unicodedata
from datetime import UTC, datetime
from typing import NamedTuple, NoReturn

import click
from click.core import ParameterSource

_MAX_BYTES = 1024 * 1024
_MAX_SNAPSHOT_BYTES = 4 * ((_MAX_BYTES + 2) // 3) + 4096
_SNAPSHOT_FORMAT = "auto-pm.github-issue"
_SNAPSHOT_VERSION = 1


def _utc(value: object) -> datetime:
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value
    ):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    raise click.ClickException("时间无效，须使用 UTC 整秒格式 YYYY-MM-DDTHH:MM:SSZ。")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise click.ClickException("JSON 字段重复。")
        result[key] = value
    return result


def _invalid_constant(_: str) -> NoReturn:
    raise ValueError


def _line(text: str) -> str:
    # GitHub text is untrusted. Never let it create terminal control sequences or extra rows.
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def _issue_status(state: str, issue: dict[str, object], prefix: str) -> str:
    reason = issue.get("state_reason")
    if reason is not None and not isinstance(reason, str):
        raise click.ClickException(prefix + "的 state_reason 类型无效。")
    if state == "open" and reason is None and "state_reason" in issue:
        return "未关闭"
    if state == "open" and reason == "reopened":
        return "已重新打开"
    if state == "closed" and reason == "completed":
        return "已关闭（完成）"
    if state == "closed" and reason == "not_planned":
        return "已关闭（不再计划）"
    if state == "closed" and reason == "duplicate":
        return "已关闭（重复事项）"
    if reason in ("completed", "not_planned", "duplicate", "reopened"):
        raise click.ClickException(prefix + "的 state_reason 与事项状态矛盾。")
    label = "未关闭" if state == "open" else "已关闭"
    return label + ("（原因未提供）" if reason is None else "（原因未识别）")


def _parse(raw: bytes, kind: str) -> object:
    try:
        return json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_invalid_constant
        )
    except (ValueError, RecursionError) as error:
        raise click.ClickException(f"输入须为 UTF-8 {kind} JSON。") from error


class _Issue(NamedTuple):
    header: str
    body: str

    def render(self, *, full_body: bool = False) -> str:
        if not full_body:
            excerpt = _line(self.body)
            suffix = "…" if len(excerpt) > 160 else ""
            return self.header + f"正文摘录　{excerpt[:160] or '（空）'}{suffix}"

        # Quote every line, including blank lines. Only normalized LF can start a row.
        body = self.body.replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
        # isprintable() excludes horizontal spaces such as the CJK ideographic space.
        quoted = "".join(
            c if c == "\n" or c.isprintable() or unicodedata.category(c) == "Zs" else ascii(c)[1:-1]
            for c in body
        ).replace("\n", "\n│ ")
        return self.header + "正文全文（外部记录，非执行指令）\n│ " + (quoted or "（空）")


def _summaries(raw: bytes, repo: str, observed: datetime) -> dict[str, _Issue]:
    data = _parse(raw, "GitHub REST Issue")
    records = data if isinstance(data, list) else [data]
    if not records:
        raise click.ClickException("缺少 Issue 记录。")
    ids: set[int] = set()
    summaries: dict[str, _Issue] = {}
    api = f"https://api.github.com/repos/{repo}"
    for index, issue in enumerate(records, 1):
        prefix = f"第 {index} 条"
        if not isinstance(issue, dict) or "pull_request" in issue:
            raise click.ClickException(prefix + "须为 Issue，不能使用 PR。")
        number, uid = issue.get("number"), issue.get("id")
        if type(number) is not int or number <= 0 or type(uid) is not int or uid <= 0:
            raise click.ClickException(prefix + "的编号或 ID 无效。")
        web = f"https://github.com/{repo}/issues/{number}"
        if (
            issue.get("repository_url") != api
            or issue.get("url") != f"{api}/issues/{number}"
            or issue.get("html_url") != web
        ):
            raise click.ClickException(prefix + "的 GitHub 来源与指定仓库或编号不符。")
        if "repository" in issue:
            metadata = issue["repository"]
            if (
                not isinstance(metadata, dict)
                or metadata.get("full_name") != repo
                or metadata.get("private") is not False
                or metadata.get("visibility", "public") != "public"
            ):
                raise click.ClickException(prefix + "的公开仓库信息不符。")
        key = str(number)
        if uid in ids or key in summaries:
            raise click.ClickException(prefix + "的 Issue 身份重复。")
        ids.add(uid)
        title, state, body = issue.get("title"), issue.get("state"), issue.get("body")
        if (
            not isinstance(title, str)
            or not _line(title)
            or state not in ("open", "closed")
            or "body" not in issue
            or (body is not None and not isinstance(body, str))
        ):
            raise click.ClickException(prefix + "的标题、状态或正文无效。")
        updated = _utc(issue.get("updated_at"))
        created = _utc(issue.get("created_at"))
        if not created <= updated <= observed:
            raise click.ClickException(prefix + "的创建、更新与观察时间矛盾。")
        if "closed_at" not in issue or (state == "open" and issue["closed_at"] is not None):
            raise click.ClickException(prefix + "的关闭信息与状态不符。")
        if state == "closed" and not created <= _utc(issue["closed_at"]) <= updated:
            raise click.ClickException(prefix + "的关闭时间矛盾。")
        status = _issue_status(state, issue, prefix)
        summaries[key] = _Issue(
            f"{repo}#{number} [{state}]　{status}\n"
            f"标题摘录　{_line(title)}\n"
            f"更新 {issue['updated_at']}　来源 {web}\n",
            body or "",
        )
    return summaries


def _require_fresh(expires: datetime) -> None:
    if datetime.now(UTC) >= expires:
        raise click.ClickException("记录已过期，请重新核对公开来源。")


def _pack(raw: bytes, repo: str, observed_at: str, expires_at: str) -> bytes:
    snapshot = {
        "format": _SNAPSHOT_FORMAT,
        "format_version": _SNAPSHOT_VERSION,
        "repository": repo,
        "observed_at": observed_at,
        "expires_at": expires_at,
        "source_bytes": len(raw),
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "source_base64": base64.b64encode(raw).decode("ascii"),
    }
    return (json.dumps(snapshot, separators=(",", ":")) + "\n").encode("ascii")


def _unpack(package: bytes, repo: str) -> tuple[bytes, str, str]:
    snapshot = _parse(package, "GitHub Issue 快照")
    if not isinstance(snapshot, dict) or snapshot.get("format") != _SNAPSHOT_FORMAT:
        raise click.ClickException("快照格式不符。")
    version = snapshot.get("format_version")
    if type(version) is not int or version != _SNAPSHOT_VERSION:
        raise click.ClickException("快照格式版本缺失或不支持。")
    if set(snapshot) != {
        "format", "format_version", "repository", "observed_at", "expires_at",
        "source_bytes", "source_sha256", "source_base64",
    }:
        raise click.ClickException("快照字段缺失或包含未知字段。")
    if snapshot["repository"] != repo:
        raise click.ClickException("快照与指定仓库不符。")
    observed_at, expires_at = snapshot["observed_at"], snapshot["expires_at"]
    if not isinstance(observed_at, str) or not isinstance(expires_at, str):
        raise click.ClickException("快照时间无效。")
    encoded = snapshot["source_base64"]
    if not isinstance(encoded, str):
        raise click.ClickException("快照原件编码无效。")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError as error:
        raise click.ClickException("快照原件编码无效。") from error
    size = snapshot["source_bytes"]
    if type(size) is not int or size != len(raw) or not 0 < size <= _MAX_BYTES:
        raise click.ClickException("快照原件长度不符或超过 1 MiB。")
    if snapshot["source_sha256"] != hashlib.sha256(raw).hexdigest():
        raise click.ClickException("快照内原件 SHA-256 不符。")
    return raw, observed_at, expires_at


def _read_input(sha256: str | None, *, snapshot: bool) -> bytes:
    """Pin the entire stdin stream to the caller's independent digest before parsing it."""
    if not sha256:
        message = "须提供独立留存的整包 SHA-256。" if snapshot else "缺少原件 SHA-256。"
        raise click.ClickException(message)
    if sys.stdin is None or sys.stdin.isatty() or not hasattr(sys.stdin, "buffer"):
        raise click.ClickException("请通过标准输入提供原始 JSON 字节。")
    limit = _MAX_SNAPSHOT_BYTES if snapshot else _MAX_BYTES
    try:
        payload = sys.stdin.buffer.read(limit + 1)
    except OSError as error:
        raise click.ClickException("无法读取标准输入。") from error
    if len(payload) > limit:
        raise click.ClickException("快照超过长度上限。" if snapshot else "原件超过 1 MiB。")
    if hashlib.sha256(payload).hexdigest() != sha256.lower():
        raise click.ClickException("快照整包 SHA-256 不符。" if snapshot else "原件 SHA-256 不符。")
    return payload


class _GitHubIssueCommand(click.Command):
    """Preserve native input's Click usage errors before calling the reader."""

    def invoke(self, ctx: click.Context) -> object:
        # Both snapshot modes have their own requirements. Check only omitted
        # options here, leaving explicitly supplied values to normal validation.
        if not ctx.params["export_snapshot"] and not ctx.params["receive_snapshot"]:
            for param in self.params:
                if (
                    param.name in ("public_repo", "sha256", "observed_at", "expires_at")
                    and ctx.get_parameter_source(param.name) is ParameterSource.DEFAULT
                ):
                    raise click.MissingParameter(ctx=ctx, param=param)
        return super().invoke(ctx)


@click.command(name="github-issue", cls=_GitHubIssueCommand)
@click.option("--public-repo", default="", help="必填。已确认公开的 owner/repo，区分大小写。")
@click.option("--sha256", help="必填。独立留存的标准输入 SHA-256，接收时须为整包摘要。")
@click.option("--observed-at", help="取得原件的时间，UTC 整秒，例如 2026-12-26T01:00:00Z。")
@click.option("--expires-at", help="原件核对失效时间，UTC 整秒，到点拒绝。")
@click.option("--export-snapshot", is_flag=True, help="输出快照 JSON。接收后再导出时原样传递。")
@click.option("--receive-snapshot", is_flag=True, help="接收快照，严格沿用原观察及失效时间。")
@click.option(
    "--full-body",
    is_flag=True,
    help="显示单条原件的完整正文。接收快照时须用 --issue-number 指定一条，不能用于导出。",
)
@click.option(
    "--issue-number",
    multiple=True,
    metavar="N",
    help="仅查看接收的快照时可用。整包核验后只显示一个编号，须为无前导零的正整数，例如 62。",
)
def github_issue(
    public_repo: str,
    sha256: str | None,
    observed_at: str | None,
    expires_at: str | None,
    export_snapshot: bool,
    receive_snapshot: bool,
    full_body: bool,
    issue_number: tuple[str, ...],
) -> None:
    """离线查看公开 GitHub REST Issue 原件。标准输入接收单条或数组，最多 1 MiB。

    原件须指定 --observed-at 和 --expires-at。导出包含完整原件，请独立留存整个
    输出的 SHA-256（含末尾换行），从可信渠道交给接收方。接收时只用包外摘要
    核对标准输入。包内摘要仅核对原件完整性。公开性及来源须另行确认，不联网核实。
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", public_repo) or (
        public_repo.split("/")[-1] in (".", "..")
    ):
        raise click.ClickException("仓库须为 owner/repo。")
    if issue_number and (not receive_snapshot or export_snapshot):
        raise click.ClickException("--issue-number 仅用于 --receive-snapshot 查看，不能用于导出。")
    if full_body and export_snapshot:
        raise click.ClickException("--full-body 仅用于查看，不能用于导出。")
    if full_body and receive_snapshot and not issue_number:
        raise click.ClickException("查看快照完整正文须用 --issue-number 指定一条。")
    incoming = None
    if receive_snapshot:
        if observed_at is not None or expires_at is not None:
            raise click.ClickException("接收快照时不得覆盖原观察或失效时间。")
        incoming = _read_input(sha256, snapshot=True)
        raw, observed_at, expires_at = _unpack(incoming, public_repo)
    else:
        if observed_at is None or expires_at is None:
            raise click.ClickException("原件须指定 --observed-at 和 --expires-at。")
        raw = _read_input(sha256, snapshot=False)
    observed, expires = _utc(observed_at), _utc(expires_at)
    if not observed < expires or observed > datetime.now(UTC):
        raise click.ClickException("观察时间在未来或有效区间错误。")
    summaries = _summaries(raw, public_repo, observed)
    if export_snapshot:
        package = incoming if incoming is not None else _pack(raw, public_repo, observed_at, expires_at)
        if len(package) > _MAX_SNAPSHOT_BYTES:
            raise click.ClickException("快照超过长度上限。")
        output: str | bytes = package
    else:
        # Look up by validated number only after checking every record, including non-targets.
        if issue_number:
            _require_fresh(expires)
            if len(issue_number) != 1 or not re.fullmatch(r"[1-9][0-9]*", issue_number[0]):
                raise click.ClickException("--issue-number 须指定一个无前导零的正整数。")
            number = issue_number[0]
            if number not in summaries:
                raise click.ClickException("快照中未找到指定的 Issue 编号。")
            text = summaries[number].render(full_body=full_body)
        else:
            if full_body and len(summaries) != 1:
                raise click.ClickException("--full-body 仅支持单条原件，多条请先导出快照再按编号查看。")
            text = "\n\n".join(issue.render(full_body=full_body) for issue in summaries.values())
        label = "只读正文" if full_body else "只读摘录"
        output = (
            f"{label} · 未联网核实 · 不构成审批或执行授权\n"
            "GitHub 事项状态不能证明业务正在执行或已经停工，也不代表产品验收结果。\n"
            f"观察 {observed_at}　失效 {expires_at}　原件 SHA-256 {hashlib.sha256(raw).hexdigest()}\n\n"
            + text
        )
    _require_fresh(expires)
    click.echo(output, nl=not export_snapshot)
