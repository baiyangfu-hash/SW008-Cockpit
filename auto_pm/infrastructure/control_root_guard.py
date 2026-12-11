"""Central fail-closed Git control-root validation for mutable operations."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from auto_pm.infrastructure.git_timeout import enable_windows_git_longpaths, run_git_bounded_text


class ControlRootGuardError(RuntimeError):
    """Raised when a mutable control-plane operation is not at the primary Git root."""


class PathAccessDeniedError(ControlRootGuardError):
    """Path validation was refused by the operating system."""


def clean_git_environment() -> dict[str, str]:
    """Copy the process environment without caller-controlled Git repository overrides.

    The only ``GIT_`` variables that survive are ours: they enable long Windows paths and switch off ``core.safecrlf`` so that Git's advisory
    "LF will be replaced by CRLF" notice cannot masquerade as a diagnostic.  Every caller rejects any stderr output
    as "Git facts contain diagnostics", and without this a repository whose line-ending settings differ from the
    working copy would reject every verification (TD-SW008-050).  Real diagnostics are unaffected.
    """

    environment = {
        key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")
    }
    environment.update(
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.safecrlf",
            "GIT_CONFIG_VALUE_0": "false",
        }
    )
    enable_windows_git_longpaths(environment)
    return environment


def _canonical_key(path: Path) -> str:
    """Return a stable filesystem identity key, including Windows case folding."""

    resolved = path.resolve(strict=True)
    normalized = os.path.normcase(os.path.normpath(str(resolved)))
    return normalized.casefold() if os.name == "nt" else normalized


def authority_path_parts(raw: str, *, windows: bool | None = None) -> tuple[str, ...]:
    """Return component-aware authority identity using host-appropriate casing.

    A trailing ``/**`` (or ``/**/*``) means "everything below" and names the same authority as the directory itself, since a
    root already covers everything under it (F20): ``dir/**`` is ``dir``.  A pattern that is nothing but ``**`` names no
    directory, so it names no authority at all and covers nothing.  Wildcards anywhere else are not supported and stay
    literal text, which never matches a real file.
    """

    parts = PurePosixPath(str(raw).replace("\\", "/")).parts
    if parts[-2:] == ("**", "*"):
        parts = parts[:-2]
    while parts and parts[-1] == "**":
        parts = parts[:-1]
    fold = os.name == "nt" if windows is None else windows
    return tuple(part.casefold() for part in parts) if fold else parts


def authority_path_covered(path: str, roots: Iterable[str], *, windows: bool | None = None) -> bool:
    """Whether ``path`` is authorized by ``roots`` (the one scope rule every caller shares, TD-SW008-207).

    A root covers itself and everything under it; a trailing ``/`` on the root is optional.  Paths are compared by
    whole components after ``\\`` -> ``/``, dropping ``.`` parts and doubled slashes, with the host's casing rule
    (case-insensitive on Windows), so ``a/b`` never authorizes ``a/bc/x``.  An empty root covers nothing.
    """

    path_parts = authority_path_parts(path, windows=windows)
    for root in roots:
        root_parts = authority_path_parts(root, windows=windows)
        if root_parts and path_parts[: len(root_parts)] == root_parts:
            return True
    return False


def authority_paths_covered(
    paths: Iterable[str], roots: Iterable[str], *, windows: bool | None = None
) -> bool:
    """Whether every path is authorized by ``roots`` (see :func:`authority_path_covered`)."""

    root_list = tuple(roots)
    return all(authority_path_covered(path, root_list, windows=windows) for path in paths)


def _git_output(root: Path, *args: str) -> str:
    result = run_git_bounded_text(
        ["git", "-C", str(root), *args],
        default_timeout=60.0,
        error_cls=ControlRootGuardError,
        where=root,
        capture_output=True,
        check=False,
        env=clean_git_environment(),
    )
    if result.returncode != 0:
        details = result.stderr.strip() or result.stdout.strip() or "unknown git error"
        raise ControlRootGuardError(f"Git 控制根事实采集失败: {details}")
    if result.stderr.strip():
        raise ControlRootGuardError(f"Git 控制根事实包含诊断: {result.stderr.strip()}")
    value = result.stdout.strip()
    if not value:
        raise ControlRootGuardError("Git 控制根事实为空")
    return value


def _git_optional_output(root: Path, *args: str) -> str:
    result = run_git_bounded_text(
        ["git", "-C", str(root), *args],
        default_timeout=60.0,
        error_cls=ControlRootGuardError,
        where=root,
        capture_output=True,
        check=False,
        env=clean_git_environment(),
    )
    if result.returncode != 0:
        details = result.stderr.strip() or result.stdout.strip() or "unknown git error"
        raise ControlRootGuardError(f"Git 工作树事实采集失败: {details}")
    if result.stderr.strip():
        raise ControlRootGuardError(f"Git 工作树事实包含诊断: {result.stderr.strip()}")
    if "\ufffd" in result.stdout:
        raise ControlRootGuardError("Git 工作树路径包含无法解码的字节")
    return result.stdout


def require_git_worktree_root(workspace_root: str | Path) -> Path:
    """Require ``workspace_root`` to be the top of its current Git worktree."""

    candidate = Path(workspace_root)
    if not candidate.is_dir():
        raise ControlRootGuardError(f"workspace_root 不存在或不是目录: {candidate}")
    try:
        root = candidate.resolve(strict=True)
        git_root = Path(
            _git_output(root, "rev-parse", "--path-format=absolute", "--show-toplevel")
        ).resolve(strict=True)
        if _canonical_key(git_root) != _canonical_key(root):
            raise ControlRootGuardError("workspace_root 必须是 Git worktree 顶层目录")
    except OSError as error:
        raise ControlRootGuardError("workspace_root 无法规范化为 Git worktree 顶层") from error
    return root


def require_control_root(workspace_root: str | Path) -> Path:
    """Require the primary Git worktree before any control-plane mutation."""

    root = require_git_worktree_root(workspace_root)
    try:
        expected_git_dir = _real_control_directory(root)
        git_dir = Path(
            _git_output(root, "rev-parse", "--path-format=absolute", "--absolute-git-dir")
        ).resolve(strict=True)
        common_dir = Path(
            _git_output(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        ).resolve(strict=True)
        final_git_dir = _real_control_directory(root)
        identities = {
            _canonical_key(expected_git_dir),
            _canonical_key(final_git_dir),
            _canonical_key(git_dir),
            _canonical_key(common_dir),
        }
        if len(identities) != 1:
            raise ControlRootGuardError(
                "控制面写命令要求 workspace/.git、git-dir 与 common-dir 三方精确一致"
            )
    except OSError as error:
        raise ControlRootGuardError("Git 控制目录无法安全规范化") from error
    return root


def managed_worktree_path(workspace_root: str | Path, candidate: Path | None = None) -> Path:
    """Validate the configured station directory (or a child) before each filesystem operation."""
    from auto_pm.infrastructure.personal_workspace import PersonalWorkspaceError, runtime_data_root

    try:
        folder = runtime_data_root(workspace_root) / "worktrees"
    except PersonalWorkspaceError as error:
        raise ControlRootGuardError(str(error)) from error
    target = folder if candidate is None else candidate
    if not target.is_absolute() or not target.is_relative_to(folder):
        raise ControlRootGuardError("Run worktree 必须位于此工程的受管工位目录")
    return require_safe_workspace_path(Path(folder.anchor), target, label="受管工位目录")


def require_governed_worktree(
    workspace_root: str | Path,
    worktree_path: str | Path,
    *,
    expected_head: str | None = None,
    expected_branch: str | None = None,
    allow_external_linked: bool = False,
) -> Path:
    """Require the primary root or one governed linked worktree from the same repository."""

    root = require_control_root(workspace_root)
    raw = Path(worktree_path)
    if not raw.is_absolute() or ".." in raw.parts:
        raise ControlRootGuardError("Run worktree_path 必须是无 traversal 的绝对路径")

    def checked_location() -> Path:
        if raw == root:
            return require_safe_workspace_path(root, raw, label="Run worktree")
        managed = managed_worktree_path(root)
        if raw != managed and raw.is_relative_to(managed):
            return managed_worktree_path(root, raw)
        if not allow_external_linked:
            raise ControlRootGuardError("Run worktree 必须位于此工程的受管工位目录")
        # An explicitly permitted external Git worktree still needs the same Git
        # identity checks below. Do not follow a link or junction on its path.
        return require_safe_workspace_path(Path(raw.anchor), raw, label="外部 linked worktree")

    candidate = checked_location()
    if not candidate.is_dir():
        raise ControlRootGuardError("Run worktree 不存在或不是目录")

    root_key = _canonical_key(root)
    candidate_key = _canonical_key(candidate)
    is_primary = candidate_key == root_key
    marker = candidate / ".git"
    if is_link_like(marker):
        raise ControlRootGuardError("Run worktree .git 标记不得是 symlink/junction/reparse point")
    if is_primary:
        if not marker.is_dir():
            raise ControlRootGuardError("主 Run worktree 必须包含真实 .git 目录")
    elif not marker.is_file():
        raise ControlRootGuardError("受管 linked worktree 必须包含真实 .git 文件")

    try:
        reported_root = Path(
            _git_output(candidate, "rev-parse", "--path-format=absolute", "--show-toplevel")
        ).resolve(strict=True)
        git_dir = Path(
            _git_output(candidate, "rev-parse", "--path-format=absolute", "--absolute-git-dir")
        ).resolve(strict=True)
        common_dir = Path(
            _git_output(candidate, "rev-parse", "--path-format=absolute", "--git-common-dir")
        ).resolve(strict=True)
        head = _git_output(candidate, "rev-parse", "--verify", "HEAD")
    except OSError as error:
        raise ControlRootGuardError("Run worktree Git 身份无法安全规范化") from error

    expected_common = _real_control_directory(root)
    if _canonical_key(reported_root) != candidate_key:
        raise ControlRootGuardError("Run worktree 的 Git top-level 与请求路径不一致")
    if _canonical_key(common_dir) != _canonical_key(expected_common):
        raise ControlRootGuardError("Run worktree 的 git common-dir 不属于控制 workspace")
    safe_git_dir = require_safe_workspace_path(root, git_dir, label="Run worktree git-dir")
    if not safe_git_dir.is_dir():
        raise ControlRootGuardError("Run worktree git-dir 不存在或不是目录")
    if is_primary:
        if _canonical_key(safe_git_dir) != _canonical_key(expected_common):
            raise ControlRootGuardError("主 Run worktree git-dir 与控制根不一致")
    else:
        managed_git_dirs = expected_common / "worktrees"
        try:
            git_relative = safe_git_dir.relative_to(managed_git_dirs)
        except ValueError as error:
            raise ControlRootGuardError(
                "linked Run worktree git-dir 不在受管 common-dir 内"
            ) from error
        if not git_relative.parts:
            raise ControlRootGuardError("linked Run worktree git-dir 身份不完整")
        backlink = require_safe_workspace_path(root, safe_git_dir / "gitdir", label="linked 工位登记")
        try:
            registered = (safe_git_dir / backlink.read_text(encoding="utf-8").rstrip("\r\n")).resolve(strict=True)
            if _canonical_key(registered) != _canonical_key(marker):
                raise ControlRootGuardError("linked 工位登记与实际 Git 工作树不一致")
        except (OSError, UnicodeError, ValueError) as error:
            raise ControlRootGuardError("无法核实 Git 登记的 linked 工位") from error
    if expected_head is not None and head != expected_head:
        raise ControlRootGuardError("Run git_head 与受管 worktree 当前 HEAD 不一致")

    if expected_branch and _git_output(candidate, "symbolic-ref", "HEAD") != "refs/heads/" + expected_branch:
        raise ControlRootGuardError("Run 分支与原工位回执不一致")

    final_candidate = checked_location()
    if _canonical_key(final_candidate) != candidate_key or is_link_like(final_candidate / ".git"):
        raise ControlRootGuardError("Run worktree 在验证期间发生路径或 reparse 漂移")
    return final_candidate


def governed_worktree_snapshot(
    workspace_root: str | Path,
    worktree_path: str | Path,
    *,
    allow_external_linked: bool = False,
) -> tuple[Path, str, tuple[str, ...]]:
    """Collect one stable HEAD/full-dirty snapshot from a governed worktree."""

    candidate = require_governed_worktree(
        workspace_root, worktree_path, allow_external_linked=allow_external_linked
    )
    head_before = _git_output(candidate, "rev-parse", "--verify", "HEAD")

    def dirty_paths() -> tuple[str, ...]:
        dirty: set[str] = set()
        commands = (
            ("diff", "--name-only", "-z"),
            ("diff", "--cached", "--name-only", "-z"),
            ("ls-files", "--others", "--exclude-standard", "-z"),
        )
        for command in commands:
            output = _git_optional_output(candidate, *command)
            dirty.update(path.replace("\\", "/") for path in output.split("\0") if path)
        return tuple(sorted(dirty))

    dirty_before = dirty_paths()
    head_after = _git_output(candidate, "rev-parse", "--verify", "HEAD")
    dirty_after = dirty_paths()
    final_candidate = require_governed_worktree(
        workspace_root,
        candidate,
        expected_head=head_before,
        allow_external_linked=allow_external_linked,
    )
    if head_before != head_after or dirty_before != dirty_after:
        raise ControlRootGuardError("Run worktree Git snapshot 在采集期间发生漂移")
    return final_candidate, head_before, dirty_before


def worktree_head_and_dirty(
    worktree_path: str | Path, scope_paths: Iterable[str]
) -> tuple[str, tuple[str, ...]]:
    """Cheap HEAD and dirty-file facts for one worktree, for re-checking inside a ledger write transaction.

    Two git calls instead of the roughly twenty of ``governed_worktree_snapshot``: ``rev-parse HEAD`` and one
    ``status`` limited to *scope_paths*.  It reports the same files (changed, staged, untracked and not ignored)
    as the full snapshot restricted to that scope, without the path-identity checks, which the caller already did
    before taking the lock.
    """

    candidate = Path(worktree_path)
    scope = [path for path in scope_paths if path]
    head = _git_output(candidate, "rev-parse", "--verify", "HEAD")
    if not scope:
        return head, ()
    output = _git_optional_output(
        candidate,
        "--literal-pathspecs",
        "status",
        "--porcelain=v1",
        "-z",
        "--no-renames",
        "--untracked-files=all",
        "--",
        *scope,
    )
    dirty = {entry[3:].replace("\\", "/") for entry in output.split("\0") if len(entry) > 3}
    return head, tuple(sorted(dirty))


def worktree_path_identity_problem(stored_path: str | Path) -> str:
    """Cheap, git-free re-check that a Run's worktree path is still the canonical path stored at Run start ("" = fine).

    The full snapshot resolved the path to its canonical form before the ledger lock was taken.  If, between that and the
    lock, the directory was swapped for a symlink/junction (or its ``.git`` marker was), the path resolves somewhere else.
    This costs a few filesystem calls and no git process, so it is safe to run while the lock is held.
    """

    stored = Path(stored_path)
    try:
        resolved = stored.resolve(strict=True)
    except OSError:
        return "Run worktree 不存在或无法规范化"
    if os.path.normcase(os.path.normpath(str(resolved))) != os.path.normcase(
        os.path.normpath(str(stored))
    ):
        return "Run worktree canonical identity 发生漂移"
    if is_link_like(stored / ".git"):
        return "Run worktree .git 标记不得是 symlink/junction/reparse point"
    return ""


def _real_control_directory(root: Path) -> Path:
    """Require the in-workspace ``.git`` entry to be a real directory, never an alias."""

    candidate = root / ".git"
    if is_link_like(candidate):
        raise ControlRootGuardError("workspace/.git 不得是 symlink/junction/reparse point")
    if not candidate.is_dir():
        raise ControlRootGuardError(
            "控制面写命令只能在含真实 .git 目录的主 Git 工作树执行；"
            "linked worktree 或 separate git-dir 已拒绝"
        )
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise ControlRootGuardError("workspace/.git 无法安全规范化") from error
    try:
        relative = resolved.relative_to(root)
    except ValueError as error:
        raise ControlRootGuardError("workspace/.git 解析后位于 workspace 外") from error
    if relative.parts != (".git",):
        raise ControlRootGuardError("workspace/.git 必须是 workspace 内的真实控制目录")
    return resolved


def is_link_like(path: str | Path) -> bool:
    """Detect symlinks and Windows reparse points on Python 3.11 and newer."""

    candidate = Path(path)
    try:
        if candidate.is_symlink():
            return True
        junction_check = getattr(candidate, "is_junction", None)
        if junction_check and junction_check():
            return True
        if os.name == "nt":
            attributes = getattr(candidate.lstat(), "st_file_attributes", 0)
            return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except FileNotFoundError:
        return False
    except PermissionError as error:
        raise PathAccessDeniedError("读取路径类型时访问被拒绝。") from error
    except OSError as error:
        raise ControlRootGuardError(f"无法读取路径 reparse-point 事实: {candidate}") from error
    return False


def _transient_drive_spelling(path: PurePath, resolved: PurePath) -> bool:
    """ntpath.realpath may retain an extended drive prefix if its second OS lookup races a writer."""
    return (
        isinstance(path, PureWindowsPath)
        and len(path.drive) == 2
        and path.drive[1] == ":"
        and path.drive[0].isascii() and path.drive[0].isalpha()
        and resolved.drive.lower() == "\\\\?\\" + path.drive.lower()
        and path.parts[1:] == resolved.parts[1:]
    )


def require_safe_workspace_path(
    workspace_root: str | Path,
    candidate: str | Path,
    *,
    label: str,
) -> Path:
    """Resolve a workspace path while rejecting traversal and every reparse component."""

    try:
        root = Path(workspace_root).resolve(strict=True)
    except PermissionError as error:
        raise PathAccessDeniedError("核验路径根时访问被拒绝。") from error
    except OSError as error:
        raise ControlRootGuardError(f"{label} 的 workspace_root 无法规范化") from error
    raw_segments = str(candidate).replace("\\", "/").split("/")
    if any(part in {".", ".."} for part in raw_segments):
        raise ControlRootGuardError(f"{label} 包含非 canonical 点路径段")
    raw = Path(candidate)
    lexical = Path(os.path.abspath(os.path.normpath(str(raw if raw.is_absolute() else root / raw))))
    root_key = os.path.normcase(os.path.normpath(str(root)))
    lexical_key = os.path.normcase(os.path.normpath(str(lexical)))
    try:
        common = os.path.commonpath((root_key, lexical_key))
        relative = Path(os.path.relpath(lexical, root))
    except ValueError as error:
        raise ControlRootGuardError(f"{label} 位于 workspace 外") from error
    if (common.casefold() if os.name == "nt" else common) != (
        root_key.casefold() if os.name == "nt" else root_key
    ):
        raise ControlRootGuardError(f"{label} 位于 workspace 外")
    for attempt in range(2):
        cursor = root
        for part in relative.parts:
            if part in {"", ".", ".."} or "\x00" in part or ":" in part or part != part.rstrip(" ."):
                raise ControlRootGuardError(f"{label} 包含非法路径段")
            cursor /= part
            if is_link_like(cursor):
                raise ControlRootGuardError(f"{label} 不得经过 symlink/junction")
        resolved = cursor.resolve(strict=False)
        # Repeat the complete reparse walk once; never strip a namespace prefix to authorize a path.
        if attempt and resolved != cursor:
            raise ControlRootGuardError(f"{label} 再次核验仍不能确认原路径")
        if attempt or not _transient_drive_spelling(cursor, resolved):
            break
    resolved_key = os.path.normcase(os.path.normpath(str(resolved)))
    try:
        resolved_common = os.path.commonpath((root_key, resolved_key))
    except ValueError as error:
        raise ControlRootGuardError(f"{label} 解析后位于 workspace 外") from error
    if (resolved_common.casefold() if os.name == "nt" else resolved_common) != (
        root_key.casefold() if os.name == "nt" else root_key
    ):
        raise ControlRootGuardError(f"{label} 解析后位于 workspace 外")
    return resolved


__all__ = [
    "ControlRootGuardError",
    "authority_path_covered",
    "authority_path_parts",
    "authority_paths_covered",
    "clean_git_environment",
    "governed_worktree_snapshot",
    "is_link_like",
    "require_control_root",
    "require_governed_worktree",
    "require_git_worktree_root",
    "require_safe_workspace_path",
]
