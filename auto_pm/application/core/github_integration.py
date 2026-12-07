"""Optional workspace GitHub integration and read-only connectivity. Local data has no dependency on it."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from threading import Lock
from typing import Any

from auto_pm.application.core.paths import get_config_file_path, write_user_preference

DISABLED = "已手动进入离线模式；本地功能照常（未核验远端门禁）。可在默认驾驶舱尝试上线。"
UNCONFIGURED = "本地模式：未配置指向 github.com 的 origin；本地功能照常。"
LEGACY = Path(".auto-pm/reports/local_merge/github_mode.json")
REPO_RE = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([\w.-]+/[\w.-]+?)(?:\.git)?/?",
    re.ASCII | re.IGNORECASE,
)


def preference_path(root: str | Path) -> Path:
    key = os.path.normcase(str(Path(root).resolve()))
    digest = hashlib.sha256(os.fsencode(key)).hexdigest()
    return Path(get_config_file_path()).parent / "github" / f"{digest}.json"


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


class ProbeProcess:
    """Own the probe's one direct child at a time, including the spawn/cancel race."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._child: subprocess.Popen[str] | None = None
        self._cancelled = False

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            child = self._child
        if child is not None:
            try:
                child.kill()
            except OSError:
                pass

    def run(self, args: list[str], *, timeout: int, **options: Any) -> subprocess.CompletedProcess[str]:
        with self._lock:
            if self._cancelled:
                raise OSError("Probe cancelled")
            child: subprocess.Popen[str] = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **options,
            )
            self._child = child
        try:
            stdout, stderr = child.communicate(timeout=timeout)
            return subprocess.CompletedProcess(args, child.returncode, stdout, stderr)
        except BaseException:
            # Reap the direct child even when communicate times out or is interrupted.
            try:
                child.kill()
            except OSError:
                pass
            child.communicate()
            raise
        finally:
            with self._lock:
                self._child = None
            if child.stdout is not None:
                child.stdout.close()
            if child.stderr is not None:
                child.stderr.close()


def _read(
    root: str | Path,
    args: list[str],
    timeout: int,
    process: ProbeProcess | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GH_PROMPT_DISABLED": "1",
        "GH_NO_UPDATE_NOTIFIER": "1",
        "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    # API traffic must target github.com, not a user's default enterprise host.
    for key in ("GH_HOST", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CONFIG"):
        env.pop(key, None)
    options: dict[str, Any] = {
        "cwd": root,
        "env": env,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    }
    if process is not None:
        return process.run(args, timeout=timeout, **options)
    return subprocess.run(args, capture_output=True, timeout=timeout, check=False, **options)


def _origin_repository(root: str | Path, process: ProbeProcess | None = None) -> str | None:
    # Plain folders must not accidentally inherit an enclosing repository.
    if not os.path.lexists(Path(root) / ".git"):
        return None
    try:
        remote = _read(root, ["git", "remote", "get-url", "origin"], 2, process)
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


def probe_github(root: str | Path, process: ProbeProcess | None = None) -> tuple[str, str]:
    """Return a safe status, never raw remote URLs, tokens or process output."""
    if github_preference(root) is False:
        return "disabled", DISABLED
    repo = _origin_repository(root, process)
    if not repo:
        return "unconfigured", UNCONFIGURED
    # Recheck after resolving Git configuration in case the user went offline meanwhile.
    if github_preference(root) is False:
        return "disabled", DISABLED
    try:
        info = _read(
            root,
            ["gh", "api", "--hostname", "github.com", f"repos/{repo}", "--jq", ".full_name"],
            7,
            process,
        )
    except FileNotFoundError:
        return "unconfigured", "离线模式：未安装 GitHub CLI（gh）；本地功能照常（未核验远端门禁）。"
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable", "离线模式：GitHub 连接超时或暂不可达；本地功能照常（未核验远端门禁）。"
    if info.returncode == 0 and info.stdout.strip().casefold() == repo.casefold():
        return "connected", f"在线：{repo}（仅确认仓库可读，未核验远端门禁）"
    detail = info.stderr.casefold()
    if "gh auth login" in detail or re.search(r"http\s+(401|403|404)", detail):
        if "rate limit" not in detail:
            return (
                "permission",
                "离线模式：无法访问 GitHub 仓库，请检查 gh 登录、仓库地址和权限；本地功能照常（未核验远端门禁）。",
            )
    return "unavailable", "离线模式：GitHub 暂不可达或未返回可核验仓库；本地功能照常（未核验远端门禁）。"
