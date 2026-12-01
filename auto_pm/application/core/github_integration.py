"""Optional workspace GitHub integration and read-only connectivity. Local data has no dependency on it."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from auto_pm.application.core.paths import get_config_file_path, write_user_preference

DISABLED = "已手动进入离线模式；本地功能照常。可在默认驾驶舱尝试上线。"
LEGACY = Path(".auto-pm/reports/local_merge/github_mode.json")
REPO_RE = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([\w.-]+/[\w.-]+?)(?:\.git)?/?", re.ASCII | re.IGNORECASE
)


def preference_path(root: str | Path) -> Path:
    key = os.path.normcase(str(Path(root).resolve()))
    digest = hashlib.sha256(os.fsencode(key)).hexdigest()
    return Path(get_config_file_path()).parent / "github" / (digest + ".json")


def github_preference(root: str | Path) -> bool | None:
    try:
        value = preference_path(root).read_text(encoding="utf-8")
    except FileNotFoundError:
        # Respect an explicit setting from the previous product without rewriting its ledger.
        try:
            legacy = json.loads((Path(root) / LEGACY).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return False
        mode = legacy.get("mode") if isinstance(legacy, dict) else None
        return mode == "开" if mode in ("开", "关") else False
    except (OSError, ValueError, RuntimeError):
        return False
    return value == "true"


def save_github_enabled(root: str | Path, enabled: bool) -> None:
    write_user_preference(preference_path(root), "true" if enabled else "false")


def _read(root: str | Path, args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
        "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1", "GIT_TERMINAL_PROMPT": "0",
    }
    # API traffic must target github.com, not a user's default enterprise host.
    for key in ("GH_HOST", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CONFIG"):
        env.pop(key, None)
    return subprocess.run(
        args, cwd=root, env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout, check=False,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def _origin_repository(root: str | Path) -> str | None:
    # Plain folders must not accidentally inherit an enclosing repository.
    if not os.path.lexists(Path(root) / ".git"):
        return None
    try:
        remote = _read(root, ["git", "remote", "get-url", "origin"], 2)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = REPO_RE.fullmatch(remote.stdout.strip()) if remote.returncode == 0 else None
    if not match or any(part in (".", "..") for part in match[1].split("/")):
        return None
    return match[1]


def github_enabled(root: str | Path) -> bool:
    """Honor explicit choices; otherwise require a configured public GitHub host."""
    preference = github_preference(root)
    return preference if preference is not None else _origin_repository(root) is not None


def probe_github(root: str | Path) -> tuple[str, str]:
    """Return a safe status, never raw remote URLs, tokens or process output."""
    if github_preference(root) is False:
        return "disabled", DISABLED
    repo = _origin_repository(root)
    if not repo:
        return "unconfigured", "本地模式：未配置指向 github.com 的 origin。"
    # Recheck after resolving Git configuration in case the user went offline meanwhile.
    if github_preference(root) is False:
        return "disabled", DISABLED
    try:
        info = _read(root, ["gh", "api", "--hostname", "github.com", f"repos/{repo}", "--jq", ".full_name"], 7)
    except FileNotFoundError:
        return "unconfigured", "离线模式：未安装 GitHub CLI（gh）；本地功能照常。"
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable", "已进入离线模式：GitHub 暂不可用或连接超时；本地功能照常。"
    if info.returncode == 0 and info.stdout.strip().casefold() == repo.casefold():
        return "connected", f"在线：{repo}"
    detail = info.stderr.casefold()
    if "gh auth login" in detail or re.search(r"http\s+(401|403|404)", detail):
        if "rate limit" not in detail:
            return "permission", "离线模式：无法访问仓库，请检查 gh 登录、仓库地址和权限。"
    return "unavailable", "已进入离线模式：GitHub 暂不可用或未返回可核验的仓库。"
