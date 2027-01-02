"""Read-only official Release update check using Python stdlib HTTPS (zero gh dependency).

Security & product boundaries:
- Strictly click-triggered (never called automatically during GUI startup).
- Respects manual offline mode (``github_preference(root) is False``): makes zero network requests.
- Never downloads release binaries, never writes files, never overwrites the installed runtime.
- Accepts only official ``baiyangfu-hash/SW008-Cockpit`` non-draft, non-prerelease tags and URLs.
"""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from auto_pm import __version__
from auto_pm.application.core.github_integration import github_preference

SCHEMA_VERSION = "update-check.v1"
OFFICIAL_REPO = "baiyangfu-hash/SW008-Cockpit"
OFFICIAL_LATEST_API_URL = f"https://api.github.com/repos/{OFFICIAL_REPO}/releases/latest"
OFFICIAL_RELEASES_INDEX_URL = f"https://github.com/{OFFICIAL_REPO}/releases"
OFFICIAL_RELEASE_TAG_PREFIX = f"https://github.com/{OFFICIAL_REPO}/releases/tag/"
PORTABLE_ZIP_NAME = "SW008-Cockpit-Windows-x64.zip"
DEFAULT_TIMEOUT_SECONDS = 6.0
MAX_RESPONSE_BYTES = 512 * 1024
_MAX_403_BODY_BYTES = 4096

UpdateStatus = Literal["up_to_date", "update_available", "offline", "unavailable"]

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_TAG_SEGMENT_RE = re.compile(r"^v?\d+\.\d+\.\d+$")
_SHA256_RE = re.compile(r"^(?:sha256:)?([0-9a-fA-F]{64})$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def parse_semver(raw: str) -> tuple[int, int, int] | None:
    """Parse ``vX.Y.Z`` or ``X.Y.Z`` into a 3-tuple of non-negative integers."""
    match = _SEMVER_RE.fullmatch(raw.strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def is_trusted_release_url(url: str) -> bool:
    """Allow only the canonical official Releases index or tag Release URL (no query/fragment/traversal)."""
    candidate = url.strip()
    if candidate == OFFICIAL_RELEASES_INDEX_URL:
        return True
    if not candidate.startswith(OFFICIAL_RELEASE_TAG_PREFIX):
        return False
    tag = candidate[len(OFFICIAL_RELEASE_TAG_PREFIX) :]
    if not _TAG_SEGMENT_RE.fullmatch(tag):
        return False
    parsed = urllib.parse.urlsplit(candidate)
    return (
        parsed.scheme == "https"
        and parsed.netloc == "github.com"
        and parsed.query == ""
        and parsed.fragment == ""
        and candidate == f"{OFFICIAL_RELEASE_TAG_PREFIX}{tag}"
    )


def extract_zip_sha256(assets: object) -> str:
    """Extract lowercase 64-hex SHA-256 digest for the official Windows portable ZIP if published."""
    if not isinstance(assets, list):
        return ""
    for item in assets:
        if not isinstance(item, dict):
            continue
        if item.get("name") != PORTABLE_ZIP_NAME:
            continue
        digest = item.get("digest")
        if not isinstance(digest, str):
            continue
        match = _SHA256_RE.fullmatch(digest.strip())
        if match is not None:
            return match.group(1).lower()
    return ""


def summarize_release_notes(body: str, limit: int = 400) -> str:
    """Normalize release notes into bounded plain text suitable for read-only UI display."""
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    normalized = _CONTROL_CHARS_RE.sub("", normalized)
    normalized = _BLANK_LINES_RE.sub("\n\n", normalized).strip()
    if not normalized:
        return ""
    if len(normalized) <= limit:
        return normalized
    return normalized[: max(1, limit - 1)].rstrip() + "…"


def _is_allowed_api_url(url: str, *, allow_test_endpoint: bool) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if parsed.username is not None or parsed.password is not None:
        return False
    if allow_test_endpoint:
        return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost")
    return (
        parsed.scheme == "https"
        and parsed.netloc.lower() == "api.github.com"
        and parsed.path.startswith(f"/repos/{OFFICIAL_REPO}/")
    )


class _TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects that leave the trusted Release API host or downgrade HTTPS."""

    def __init__(self, *, allow_test_endpoint: bool) -> None:
        super().__init__()
        self._allow_test_endpoint = allow_test_endpoint

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if not _is_allowed_api_url(newurl, allow_test_endpoint=self._allow_test_endpoint):
            raise urllib.error.URLError("untrusted redirect target")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass(frozen=True)
class ReleaseAsset:
    repository: str
    tag: str
    release_id: int
    asset_id: int
    name: str
    size: int
    digest: str

    @property
    def url(self) -> str:
        return f"{OFFICIAL_RELEASES_INDEX_URL}/download/{self.tag}/{self.name}"


def verified_asset(data: Any, tag: str, digest: str) -> ReleaseAsset | None:
    """Bind the exact asset from the check. Never retain redirect URLs or credentials."""
    if (
        not isinstance(data, dict)
        or data.get("draft") is not False
        or data.get("prerelease") is not False
        or not tag.isascii()
        or not _TAG_SEGMENT_RE.fullmatch(tag)
        or data.get("tag_name") != tag
        or data.get("html_url") != OFFICIAL_RELEASE_TAG_PREFIX + tag
        or not re.fullmatch("[a-f0-9]{64}", digest)
    ):
        return None
    assets = data.get("assets")
    if not isinstance(assets, list) or not all(isinstance(a, dict) for a in assets):
        return None
    matches = [a for a in assets if a.get("name") == PORTABLE_ZIP_NAME]
    if len(matches) != 1:
        return None
    item = matches[0]
    if (
        item.get("state") != "uploaded"
        or item.get("digest") != "sha256:" + digest
        or not all(
            type(i) is int and i > 0 for i in (data.get("id"), item.get("id"), item.get("size"))
        )
        or item["size"] >= 2**31
    ):
        return None
    return ReleaseAsset(
        OFFICIAL_REPO, tag, data["id"], item["id"], PORTABLE_ZIP_NAME, item["size"], digest
    )


@dataclass(frozen=True)
class UpdateCheckResult:
    status: UpdateStatus
    current_version: str
    latest_version: str
    has_update: bool
    message: str
    release_url: str
    zip_sha256: str
    notes_summary: str
    checked_at: str
    # GUI-only evidence. The public CLI wire schema remains update-check.v1.
    asset: ReleaseAsset | None = None
    direct_link_verified: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": self.status,
            "current_version": self.current_version,
            "latest_version": self.latest_version,
            "has_update": self.has_update,
            "message": self.message,
            "release_url": self.release_url,
            "official_releases_url": OFFICIAL_RELEASES_INDEX_URL,
            "zip_sha256": self.zip_sha256,
            "notes_summary": self.notes_summary,
            "checked_at": self.checked_at,
        }


def _now_utc() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _offline_result(current_display: str, checked_at: str) -> UpdateCheckResult:
    return UpdateCheckResult(
        status="offline",
        current_version=current_display,
        latest_version="",
        has_update=False,
        message="已手动进入离线模式：未发起检查更新请求；本地功能照常。",
        release_url="",
        zip_sha256="",
        notes_summary="",
        checked_at=checked_at,
    )


def _unavailable_result(current_display: str, message: str, checked_at: str) -> UpdateCheckResult:
    return UpdateCheckResult(
        status="unavailable",
        current_version=current_display,
        latest_version="",
        has_update=False,
        message=message,
        release_url="",
        zip_sha256="",
        notes_summary="",
        checked_at=checked_at,
    )


def _has_rate_limit_evidence(error: urllib.error.HTTPError) -> bool:
    # Preserve duplicate fields. Retry-After and reset times alone don't establish a limit.
    remaining = [
        value for name, value in (error.headers or {}).items()
        if name.lower() == "x-ratelimit-remaining"
    ]
    if len(remaining) == 1 and isinstance(remaining[0], str) and remaining[0].strip(" \t") == "0":
        return True

    # A secondary limit can apply with quota left. Only accept a single top-level
    # JSON message, never surface the body, URL, headers or exception text.
    try:
        raw = error.read(_MAX_403_BODY_BYTES + 1)
        if not isinstance(raw, bytes) or len(raw) > _MAX_403_BODY_BYTES:
            return False
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=tuple)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return False
    if not isinstance(payload, tuple):
        return False
    messages = [value for key, value in payload if key == "message"]
    if len(messages) != 1 or not isinstance(messages[0], str):
        return False
    return re.match(
        r"(?:you have (?:exceeded|triggered) (?:a|the) secondary rate limit"
        r"|secondary rate limit exceeded)(?:[.!](?:\s|$)|$)",
        messages[0].strip(),
        re.IGNORECASE | re.ASCII,
    ) is not None


def check_for_updates(
    control_root: str | Path,
    *,
    current_version: str = "",
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    endpoint_url: str = "",
    allow_test_endpoint: bool = False,
) -> UpdateCheckResult:
    """Query the official GitHub Release API (read-only) and compare semantic versions."""
    checked_at = _now_utc()
    raw_current = (current_version or __version__).strip()
    parsed_current = parse_semver(raw_current)
    current_display = (
        f"{parsed_current[0]}.{parsed_current[1]}.{parsed_current[2]}"
        if parsed_current is not None
        else raw_current
    )

    if github_preference(Path(control_root)) is False:
        return _offline_result(current_display, checked_at)

    if parsed_current is None:
        return _unavailable_result(
            current_display,
            "无法识别当前程序版本号，已跳过远端更新比对；本地功能照常。",
            checked_at,
        )

    explicit_url = endpoint_url.strip()
    if explicit_url and not allow_test_endpoint:
        return _unavailable_result(
            current_display,
            "已拒绝非官方更新检查地址；本地功能照常。",
            checked_at,
        )
    target_url = explicit_url if explicit_url else OFFICIAL_LATEST_API_URL
    if not _is_allowed_api_url(target_url, allow_test_endpoint=allow_test_endpoint):
        return _unavailable_result(
            current_display,
            "已拒绝不受信任的更新检查地址；本地功能照常。",
            checked_at,
        )

    bounded_timeout = max(0.2, min(float(timeout_seconds), 15.0))
    request = urllib.request.Request(
        target_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"SW008-Cockpit/{current_display}",
        },
        method="GET",
    )
    handlers: list[urllib.request.BaseHandler] = [
        _TrustedRedirectHandler(allow_test_endpoint=allow_test_endpoint),
    ]
    if allow_test_endpoint:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)

    try:
        with opener.open(request, timeout=bounded_timeout) as response:
            final_url = str(response.geturl() or "")
            if not _is_allowed_api_url(final_url, allow_test_endpoint=allow_test_endpoint):
                return _unavailable_result(
                    current_display,
                    "远端响应来源不在官方允许范围内，已忽略本次结果；本地功能照常。",
                    checked_at,
                )
            raw_bytes = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        if error.code == 403:
            message = (
                "暂时无法检查更新（GitHub 接口频率受限）；本地功能照常。"
                if _has_rate_limit_evidence(error)
                else "暂时无法检查更新（HTTP 403，访问被拒绝）；本地功能照常。"
            )
            return _unavailable_result(current_display, message, checked_at)
        if error.code == 404:
            return _unavailable_result(
                current_display,
                "暂未找到官方正式发布记录；本地功能照常。",
                checked_at,
            )
        return _unavailable_result(
            current_display,
            f"GitHub 发布服务暂不可用（HTTP {error.code}）；本地功能照常。",
            checked_at,
        )
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            return _unavailable_result(
                current_display,
                "检查更新超时（暂时无法连接 GitHub 发布服务）；本地功能照常。",
                checked_at,
            )
        return _unavailable_result(
            current_display,
            "暂时无法连接 GitHub 发布服务以检查更新；本地功能照常。",
            checked_at,
        )
    except (OSError, http.client.HTTPException) as error:
        if isinstance(error, TimeoutError):
            return _unavailable_result(
                current_display,
                "检查更新超时（暂时无法连接 GitHub 发布服务）；本地功能照常。",
                checked_at,
            )
        return _unavailable_result(
            current_display,
            "暂时无法从 GitHub 发布服务完整读取更新信息；本地功能照常。可复制或打开下方官方 Releases 页手动核对。",
            checked_at,
        )

    # Recheck manual offline mode in case the user switched offline while the request was in flight.
    if github_preference(Path(control_root)) is False:
        return _offline_result(current_display, checked_at)

    if len(raw_bytes) > MAX_RESPONSE_BYTES:
        return _unavailable_result(
            current_display,
            "官方发布响应体超出安全上限，已忽略；本地功能照常。",
            checked_at,
        )

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return _unavailable_result(
            current_display,
            "无法解析官方发布信息；本地功能照常。",
            checked_at,
        )

    if not isinstance(payload, dict):
        return _unavailable_result(
            current_display,
            "官方发布信息格式无效；本地功能照常。",
            checked_at,
        )

    if payload.get("draft") is True or payload.get("prerelease") is True:
        return _unavailable_result(
            current_display,
            "当前响应不是官方正式发布版本，已忽略；本地功能照常。",
            checked_at,
        )

    tag_name = str(payload.get("tag_name") or "").strip()
    parsed_latest = parse_semver(tag_name)
    html_url = str(payload.get("html_url") or "").strip()
    if (
        parsed_latest is None
        or not is_trusted_release_url(html_url)
        or html_url != f"{OFFICIAL_RELEASE_TAG_PREFIX}{tag_name}"
    ):
        return _unavailable_result(
            current_display,
            "官方发布版本号或发布页链接未通过安全核验，已拒绝展示；本地功能照常。",
            checked_at,
        )

    latest_display = f"{parsed_latest[0]}.{parsed_latest[1]}.{parsed_latest[2]}"
    zip_sha256 = extract_zip_sha256(payload.get("assets"))
    raw_body = payload.get("body")
    notes_summary = summarize_release_notes(raw_body if isinstance(raw_body, str) else "")

    asset = verified_asset(payload, tag_name, zip_sha256)
    direct = asset is not None and any(
        item.get("id") == asset.asset_id
        and item.get("name") == asset.name
        and item.get("browser_download_url") == asset.url
        for item in payload["assets"]
    )
    if parsed_latest > parsed_current:
        return UpdateCheckResult(
            status="update_available",
            asset=asset,
            direct_link_verified=direct,
            current_version=current_display,
            latest_version=latest_display,
            has_update=True,
            message=(
                f"发现官方新版本 v{latest_display}（当前 v{current_display}）。"
                f"请点击「打开官方发布页」下载 {PORTABLE_ZIP_NAME}，核对 SHA-256 后解压到新目录并保留旧包（请勿原地覆盖当前目录）。"
            ),
            release_url=html_url,
            zip_sha256=zip_sha256,
            notes_summary=notes_summary,
            checked_at=checked_at,
        )

    return UpdateCheckResult(
        status="up_to_date",
        asset=asset,
        direct_link_verified=direct,
        current_version=current_display,
        latest_version=latest_display,
        has_update=False,
        message=f"当前已是最新版本 v{current_display}（官方最新正式版 v{latest_display}）。",
        release_url=html_url,
        zip_sha256=zip_sha256,
        notes_summary=notes_summary,
        checked_at=checked_at,
    )
