"""Inspect the current studio repair and its recorded files without invoking Git or a writer."""
from __future__ import annotations

import hashlib
import os
import shlex
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from auto_pm.application.core.project_service import _project_hook_script, _scoped_project_hook_script
from auto_pm.application.core.studio_state_service import studio_registered
from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
from auto_pm.infrastructure.git_hook_install import earlier_portable_hook, hook_launcher_argv, workspace_hook_scripts
from auto_pm.infrastructure.personal_workspace import personal_data_directory, runtime_data_root
from auto_pm.infrastructure.sqlite_compat import STUDIO_FORMAT
from auto_pm.infrastructure.studio_journal import StudioStateError, records

HOOKS = ("pre-commit", "commit-msg")


def _regular(path: Path) -> os.stat_result:
    require_safe_workspace_path(path.anchor, path, label="预检文件")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise StudioStateError("文件类型或归属无法核实，保留原件。")
    return info


def _journal_stamp(slot: Path) -> list[tuple[int, ...]]:
    db = slot / "studio-state.sqlite"
    if any(os.path.lexists(str(db) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise StudioStateError("维修日志有旁文件，当前快照无法独立核实。")
    stamp = []
    for item in (slot / "studio-state-established", db):
        if not os.path.lexists(item):
            raise StudioStateError("缺少当前维修记录或工作室身份标记。")
        info = _regular(item)
        stamp.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return stamp


def _current_repair(slot: Path) -> tuple[dict, int, list[tuple[int, ...]]]:
    # Immutable reads never recover a hot journal or create a WAL shared-memory file.
    # Accept only a stationary rollback-format journal; discard a racing observation.
    stamp = _journal_stamp(slot)
    db = slot / "studio-state.sqlite"
    with db.open("rb") as stream:
        header = stream.read(20)
    if header[18:20] != b"\x01\x01":
        raise StudioStateError("维修日志格式或写入状态无法核实。")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        if (conn.execute("PRAGMA application_id").fetchone() != (STUDIO_FORMAT,)
                or conn.execute("SELECT workspace FROM identity").fetchall() != [(os.path.normcase(str(slot)),)]):
            raise StudioStateError("维修日志与原控制根不匹配。")
        history = records(conn)
    if not history or not history[-1]["state"]["maintenance"]:
        raise StudioStateError("缺少当前维修记录。")
    # A resumed repair may have several enter events, all retaining the first baseline.
    start = len(history) - 1
    while start and history[start - 1]["state"]["maintenance"]:
        start -= 1
    entry = history[start]
    repair = history[-1]["state"]["maintenance"]
    original = entry["state"]["maintenance"]
    if (entry.get("action") != "enter-maintenance" or not entry.get("evidence")
            or any(not repair.get(k) or repair[k] != original.get(k)
                   for k in ("project", "project_path", "target", "owner_key", "before"))
            or repair.get("hook_launcher") != original.get("hook_launcher")):
        raise StudioStateError("缺少可核对的原维修记录。")
    return repair, start + 1, stamp


def _read(path: Path) -> bytes:
    if _regular(path).st_size > 1024 * 1024:
        raise StudioStateError("文件超出钩子预检范围，保留原件。")
    return path.read_bytes()


def _observe(root: Path, project: Path, repair: dict, result: dict) -> tuple[str, str]:
    baseline = repair["before"].get("hooks", {})
    if baseline.get("policy") == "external":
        return "preserve", "维修记录显示团队显式配置了钩子目录。"
    if baseline.get("policy") != "local" or not all(baseline.get(n) for n in HOOKS):
        return "incomplete", "缺少原工程本地双钩的初始快照。"
    config = _read(project / ".git/config")
    # Never follow config includes or custom hook paths. Only report local recorded scope.
    if any(key in config.lower() for key in (b"hookspath", b"include", b"worktreeconfig", b"\\\n", b"\\\r\n")):
        return "preserve", "工程配置另有钩子目录或配置来源，保留团队配置。"
    files = {}
    for name in HOOKS:
        path = project / ".git/hooks" / name
        try:
            data = _read(path)
        except FileNotFoundError:
            data = None
        digest = "missing" if data is None else hashlib.sha256(data).hexdigest()
        result["hooks"][name] = digest
        files[name] = data
    if any(result["hooks"][name] != baseline[name] for name in HOOKS):
        return "preserve", "钩子与原维修快照不同，保留现场。"
    pre = files["pre-commit"]
    if pre and files["commit-msg"] is None and baseline.get("professional") is True:
        script = _scoped_project_hook_script(str(root))
        launcher = shlex.join(hook_launcher_argv()).encode()
        if (pre in (_project_hook_script(), script) or earlier_portable_hook(pre, script, launcher)) and os.access(
                project / ".git/hooks/pre-commit", os.X_OK):
            result["limited_scope"] = ["pre-commit"]
            return "professional", "专业单钩存在受限本人维修入口，实际操作仍须独立核验本人及当前配置。"
    receipt = repair.get("hook_launcher")
    if not receipt:
        current_scripts = workspace_hook_scripts(shlex.join(hook_launcher_argv()))
        if all(files[name] == script for name, script in current_scripts.items()):
            return "incomplete", "外观吻合双钩，但旧记录缺少同源启动器证据。"
        return "preserve", "缺少同源双钩记录，未知或混合钩子须保全。"
    argv = receipt.get("argv")
    if (not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv)
            or receipt.get("project") != str(project)
            or receipt.get("config") != hashlib.sha256(config).hexdigest()):
        return "incomplete", "原启动器记录或当前工程配置无法核对。"
    expected_files = {argv[0], *([argv[-1]] if argv[-1].endswith(".py") else [])}
    fingerprints = receipt.get("files", {})
    if set(fingerprints) != expected_files or not all(
        isinstance(v, str) and len(v) == 64 and all(c in "0123456789abcdef" for c in v)
        for v in fingerprints.values()
    ):
        return "incomplete", "旧记录缺少可信启动器的指纹。"
    for name, script in workspace_hook_scripts(shlex.join(argv)).items():
        path = project / ".git/hooks" / name
        if (files[name] != script or not os.access(path, os.X_OK)
                or path.stat().st_mode != receipt.get("modes", {}).get(name)):
            return "preserve", "双钩与同一启动器记录不符，保留原件。"
    return "workspace_pair", "已识别原记录的工作区双钩，当前本人维修入口不能修改此双钩。"


def preview_hooks(workspace: Path, control: Path, project_id: str) -> dict:
    root = require_safe_workspace_path(control.anchor, control, label="控制根")
    if (workspace != root or root.is_relative_to(personal_data_directory()) or not root.is_dir()
            or any((p / ".git").is_file() for p in (root, *root.parents))
            or any(studio_registered(p) for p in root.parents)):
        raise StudioStateError("请从原工作室控制根查看同一工程的维修记录。")
    slot = runtime_data_root(root)
    repair, reference, stamp = _current_repair(slot)
    if repair["project"] != project_id or repair["target"] != "hooks":
        raise StudioStateError("工程或目标与当前钩子维修记录不符。")
    project = require_safe_workspace_path(root, repair["project_path"], label="维修工程")
    if str(project) != repair["project_path"]:
        raise StudioStateError("原维修工程路径无法核实。")
    result = dict(project=project_id, project_path=str(project), record=reference, hooks=dict.fromkeys(HOOKS),
                  limited_scope=[], writes=[], recovery_pending=bool(repair.get("awaiting_recovery")))
    result["basis"] = "原维修记录和工程内可见原件；当前有效 Git 配置须在实际维修时重新核验。"
    result["classification"], result["reason"] = _observe(root, project, repair, result)
    if stamp != _journal_stamp(slot):
        raise StudioStateError("读取期间维修记录已改变，请重新预检。")
    return result
