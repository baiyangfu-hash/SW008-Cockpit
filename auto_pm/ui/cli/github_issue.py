"""Read public GitHub REST issue responses from stdin without a workspace or ledger."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import UTC, datetime
from typing import NoReturn

import click

_MAX_BYTES = 1024 * 1024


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


def _summaries(raw: bytes, repo: str, observed: datetime) -> list[str]:
    try:
        data = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_invalid_constant
        )
    except (ValueError, RecursionError) as error:
        raise click.ClickException("输入须为 UTF-8 GitHub REST Issue JSON。") from error
    records = data if isinstance(data, list) else [data]
    if not records:
        raise click.ClickException("缺少 Issue 记录。")
    ids: set[int] = set()
    numbers: set[int] = set()
    summaries = []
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
        if uid in ids or number in numbers:
            raise click.ClickException(prefix + "的 Issue 身份重复。")
        ids.add(uid)
        numbers.add(number)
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
        excerpt = _line(body or "")
        summaries.append(
            f"{repo}#{number} [{state}]　{_line(title)}\n"
            f"更新 {issue['updated_at']}　来源 {web}\n"
            f"正文摘录　{excerpt[:160] or '（空）'}{'…' if len(excerpt) > 160 else ''}"
        )
    return summaries


@click.command(name="github-issue")
@click.option("--public-repo", required=True, help="已确认公开的 owner/repo，大小写与原记录一致。")
@click.option("--sha256", required=True, help="独立留存的标准输入原始字节 SHA-256。")
@click.option(
    "--observed-at", required=True, help="取得记录的时间，UTC 整秒，例如 2026-12-26T01:00:00Z。"
)
@click.option("--expires-at", required=True, help="本次核对的失效时间，UTC 整秒，到点拒绝。")
def github_issue(public_repo: str, sha256: str, observed_at: str, expires_at: str) -> None:
    """离线查看公开 GitHub REST Issue 原件。标准输入接收单条或数组，最多 1 MiB。

    仅核对来源字段和原件摘要。公开性及获取来源须由提供者确认，不联网核实。
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", public_repo) or (
        public_repo.split("/")[-1] in (".", "..")
    ):
        raise click.ClickException("仓库须为 owner/repo。")
    observed, expires = _utc(observed_at), _utc(expires_at)
    if not observed < expires or observed > datetime.now(UTC):
        raise click.ClickException("观察时间在未来或有效区间错误。")
    if sys.stdin is None or sys.stdin.isatty() or not hasattr(sys.stdin, "buffer"):
        raise click.ClickException("请通过标准输入提供原始 JSON 字节。")
    try:
        raw = sys.stdin.buffer.read(_MAX_BYTES + 1)
    except OSError as error:
        raise click.ClickException("无法读取标准输入。") from error
    if len(raw) > _MAX_BYTES:
        raise click.ClickException("原件超过 1 MiB。")
    if hashlib.sha256(raw).hexdigest() != sha256.lower():
        raise click.ClickException("原件 SHA-256 不符。")
    summaries = _summaries(raw, public_repo, observed)
    if datetime.now(UTC) >= expires:
        raise click.ClickException("记录已过期，请重新核对公开来源。")
    click.echo(
        "只读摘录 · 未联网核实 · 不构成审批或执行授权\n"
        f"观察 {observed_at}　失效 {expires_at}　原件 SHA-256 {sha256.lower()}\n\n"
        + "\n\n".join(summaries)
    )
