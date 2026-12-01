"""Release operations in Python: build, verify, switch and rollback (D-146 card 2).

A line-by-line port of ``pmf_release_ops.sh`` (D06/D07/69b7ed6), so the cockpit can drive a release on any platform and a cloud session can
test it on a throw-away control root.  The behaviours that the script has, and that the tests here pin one by one:

* **build** writes the manifest entry *before* anything is switched (``deployment_manifest.json`` is replaced atomically); the release id is
  ``<pyproject version>-<first 7 hex of the commit>``; an existing slot or manifest entry is refused.  *New in this port:* when a build
  fails half way, the half-built release folder is removed **and the manifest is restored**, the script left both behind.
* **switch** verifies the candidate and both original release trees, publishes an immutable pointer/manifest backup, then replaces
  previous and active individually. A retry recognizes the original or intended bytes and finishes only the pending replacement.
* **rollback** restores only the two pointers from the backup, after its SHA-256 check.  The manifest is not restored (a release that was
  installed stays installed) and the database is never touched.
* After a switch or a rollback the runtime identity must name the expected release, with no fallback; the identity reader is injected
  (the real one asks the cockpit, which needs a ledger).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Any

from auto_pm.application.core.release_deploy_check import (
    CONTAINER,
    EVIDENCE_PREFIX,
    PROJECT_DIR,
    exact_tree_ok,
    release_id_for,
)

POINTERS = ("previous_release.json", "active_release.json")  # the order they are written in
BACKUP_FILES = ("active_release.json", "previous_release.json", "deployment_manifest.json")
ACTIVE = "active_release.json"
PREVIOUS = "previous_release.json"
MANIFEST = "deployment_manifest.json"
INTENT = "switch-intent.json"
GIT_TIMEOUT_SECONDS = 60

Identity = Callable[[Path], dict[str, Any]]


class ReleaseOpsError(RuntimeError):
    """A release operation was refused or failed; nothing is left half done unless the message says so."""


def container_of(root: Path) -> Path:
    return Path(root) / CONTAINER


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise ReleaseOpsError(f"读不出 {path.name}：{error}") from error
    if not isinstance(data, dict):
        raise ReleaseOpsError(f"{path.name} 的顶层不是对象")
    return data


def _atomic_bytes(path: Path, data: bytes) -> None:
    # Close the named file before replacing it: Windows denies replacement through an open temporary handle.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as target:
            temporary = Path(target.name)
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
    except OSError as error:
        raise ReleaseOpsError(f"无法替换 {path}：{error}") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _atomic_write(path: Path, text: str) -> None:
    _atomic_bytes(path, text.encode("utf-8"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pointer_release(container: Path, name: str) -> str:
    return str(_read_json(container / name).get("release_id", ""))


def verify(root: Path, release_id: str) -> str:
    """The launcher's exact-tree check of one installed release; raises when it fails."""

    good, detail = exact_tree_ok(container_of(root), release_id)
    if not good:
        raise ReleaseOpsError(f"发布 {release_id} 逐文件校验没过：{detail}")
    return detail


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace",  # lenient-decode: git 输出只用来取提交号和展示错误
        timeout=GIT_TIMEOUT_SECONDS, check=False,
    )
    if done.returncode != 0:
        raise ReleaseOpsError(f"git {' '.join(args)} 失败：{done.stderr.strip()}")
    return done.stdout.strip()


def _load_builder(repo: Path, commit: str, workdir: Path) -> Any:
    """The frozen commit's **own** ``scripts/pmf_build.py`` (D02/D04): the release is built by the code it ships with."""

    source = _git(repo, "show", f"{commit}:{PROJECT_DIR}/scripts/pmf_build.py")
    path = workdir / "pmf_build.py"
    path.write_text(source + "\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("pmf_build", path)
    if spec is None or spec.loader is None:
        raise ReleaseOpsError("加载不了冻结提交里的 pmf_build.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["pmf_build"] = module
    spec.loader.exec_module(module)
    return module


def build(root: Path, repo: Path, commit_spec: str) -> dict[str, Any]:
    """Install ``releases/<id>`` and its manifest entry from ``commit_spec``; on any failure leave no folder and the old manifest."""

    container = container_of(root)
    manifest_path = container / "deployment_manifest.json"
    commit = _git(repo, "rev-parse", f"{commit_spec}^{{commit}}")
    manifest = _read_json(manifest_path)
    if manifest.get("schema_version") != "deployment_manifest.v1":
        raise ReleaseOpsError(f"部署清单的 schema_version 不是 deployment_manifest.v1：{manifest.get('schema_version')}")
    release_id = release_id_for(Path(repo), commit)
    if not release_id:
        raise ReleaseOpsError(f"读不出提交 {commit[:12]} 的 pyproject 版本，算不出发布号")
    folder = container / "releases" / release_id
    if release_id in manifest.get("releases", {}) or folder.exists():
        raise ReleaseOpsError(f"发布槽位或清单条目已存在：{release_id}")
    original_manifest = manifest_path.read_bytes()
    with tempfile.TemporaryDirectory(prefix="pmf-build-") as scratch:
        try:
            builder = _load_builder(Path(repo), commit, Path(scratch))
            result = builder.build(Path(repo), commit, PROJECT_DIR, folder, release_id)
            manifest.setdefault("releases", {})[release_id] = result.manifest_entry()
            _atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
            listed = _read_json(manifest_path)["releases"][release_id]["files"]
            report = builder.verify(
                folder, listed,
                {"release_id": release_id, "source_commit": commit, "version": builder.project_version(Path(repo), commit, PROJECT_DIR),
                 "built_at": result.built_at},
            )
            if any(report[key] for key in ("missing", "orphans", "mismatch", "meta")):
                raise ReleaseOpsError(f"新发布 {release_id} 的逐文件校验没过：{report}")
            verify(root, release_id)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            if manifest_path.read_bytes() != original_manifest:
                _atomic_bytes(manifest_path, original_manifest)
            raise
        finally:
            sys.modules.pop("pmf_build", None)
    entry = json.dumps(_read_json(manifest_path)["releases"][release_id], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"release_id": release_id, "commit": commit, "files": len(listed), "entry_sha256": hashlib.sha256(entry.encode("utf-8")).hexdigest()}


def _pointer_bytes(slot: str, release_id: str, stamp: str) -> bytes:
    payload = {
        "schema_version": "release_pointer.v1", "slot": slot, "release_id": release_id, "release_path": release_id,
        "updated_at": stamp,
    }
    return (json.dumps(payload, indent=1) + "\n").encode("utf-8")


def pointer_fingerprints(root: Path) -> dict[str, str]:
    """Record both original pointer files before a candidate is installed."""
    try:
        return {slot: _sha256(container_of(root) / slot) for slot in POINTERS}
    except OSError as error:
        raise ReleaseOpsError(f"读不出原指针摘要：{error}") from error


def _installed_entry(manifest: dict[str, Any], release_id: str) -> dict[str, Any]:
    if (not release_id or release_id in (".", "..") or PureWindowsPath(release_id).name != release_id
            or ":" in release_id or "\x00" in release_id):
        raise ReleaseOpsError(f"无效发布号：{release_id!r}")
    releases = manifest.get("releases")
    entry = releases.get(release_id) if isinstance(releases, dict) else None
    if not isinstance(entry, dict):
        raise ReleaseOpsError(f"部署清单缺少发布 {release_id}")
    return entry


def _snapshot_target(folder: Path, slot: str) -> str:
    pointer = _read_json(folder / slot)
    release_id = pointer.get("release_id")
    if not isinstance(release_id, str) or not release_id or pointer.get("release_path", release_id) != release_id:
        raise ReleaseOpsError(f"指针 {folder / slot} 的发布号或发布路径无效")
    return release_id


def _intent_digest(intent: dict[str, Any]) -> str:
    encoded = json.dumps(intent, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _read_intent(root: Path, backup: Path) -> dict[str, Any] | None:
    path = backup / INTENT
    if not os.path.lexists(path):
        return None  # Existing three-file backups predate the switch intent.
    if path.is_symlink() or not path.is_file():
        raise ReleaseOpsError(f"切换意图文件无效：{path}")
    intent = _read_json(path)
    digest = intent.pop("sha256", None)
    if (digest != _intent_digest(intent) or intent.get("schema_version") != "switch-intent.v1" or intent.get("control_root") != str(Path(root).resolve())
            or intent.get("backup_path") != str(backup.resolve())
            or intent.get("backup_sha256") != _sha256(backup / "SHA256SUMS")
            or not isinstance(intent.get("candidate"), str) or not isinstance(intent.get("updated_at"), str)):
        raise ReleaseOpsError(f"原切换意图与控制根或备份不符：{backup}")
    return intent


def _disposition(root: Path, backup: Path, new: str, old: str, intent: dict[str, Any] | None) -> str:
    container = container_of(root)
    current = {slot: (container / slot).read_bytes() for slot in POINTERS}
    original = {slot: (backup / slot).read_bytes() for slot in POINTERS}
    if current == original:
        return "before_switch"
    if intent is None:
        if _snapshot_target(container, ACTIVE) == new and _snapshot_target(container, PREVIOUS) == old:
            return "switched"
    else:
        stamp = intent["updated_at"]
        previous = _pointer_bytes(PREVIOUS, old, stamp)
        active = _pointer_bytes(ACTIVE, new, stamp)
        if current[PREVIOUS] == previous and current[ACTIVE] == original[ACTIVE]:
            return "partial_switch"
        if current[PREVIOUS] == previous and current[ACTIVE] == active:
            return "switched"
        if current[PREVIOUS] == original[PREVIOUS] and current[ACTIVE] == active:
            return "partial_rollback"
    raise ReleaseOpsError(f"当前指针与原备份、候选或切换意图不符，拒绝覆盖：{backup}")


def switch_phase(
    root: Path, new: str, old: str, backup: Path, *,
    original_pointers: dict[str, str] | None = None, commit: str | None = None,
) -> str:
    """Recognize a saved switch without loading the launcher or writing to the control root."""
    base = container_of(root)
    backup = Path(backup)
    _check_backup_inside_reports(root, backup)
    live = _read_json(base / MANIFEST)
    candidate = _installed_entry(live, new)
    if old == new or (commit is not None and candidate.get("source_commit") != commit):
        raise ReleaseOpsError("候选发布的版本或提交与原计划不符")
    if not os.path.lexists(backup):
        if (original_pointers is None or pointer_fingerprints(root) != original_pointers
                or _snapshot_target(base, ACTIVE) != old):
            raise ReleaseOpsError("缺少备份且无法核实最初的两个指针，拒绝续办")
        _installed_entry(live, old)
        _installed_entry(live, _snapshot_target(base, PREVIOUS))
        return "before_switch"

    _check_backup_sums(backup)
    original = {slot: _sha256(backup / slot) for slot in POINTERS}
    if _snapshot_target(backup, ACTIVE) != old or (original_pointers is not None and original_pointers != original):
        raise ReleaseOpsError("备份与原活动版本或原指针摘要不符")
    saved = _read_json(backup / MANIFEST)
    for release in (new, old, _snapshot_target(backup, PREVIOUS)):
        if _installed_entry(saved, release) != _installed_entry(live, release):
            raise ReleaseOpsError(f"发布 {release} 的清单条目与原备份不符")
    intent = _read_intent(root, backup)
    if intent is not None and intent["candidate"] != new:
        raise ReleaseOpsError("该备份属于另一候选发布")
    phase = _disposition(root, backup, new, old, intent)
    if phase == "partial_rollback":
        raise ReleaseOpsError(f"上次回退尚未还原活动指针，请用原备份继续回退：{backup}")
    if intent is None and phase != "switched":
        raise ReleaseOpsError("旧备份没有本次切换意图，请核对并使用原备份回退")
    return phase


def _publish_backup(root: Path, new: str, backup: Path) -> None:
    """Publish a complete first backup in one directory rename under the deployment lock."""
    base = container_of(root)
    backup.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=backup.parent, prefix=".switch-backup-") as scratch:
        stage = Path(scratch) / "backup"
        stage.mkdir()
        for name in BACKUP_FILES:
            shutil.copyfile(base / name, stage / name)
        sums = "".join(f"{_sha256(stage / name)}  {name}\n" for name in BACKUP_FILES)
        (stage / "SHA256SUMS").write_bytes(sums.encode())
        intent = {
            "schema_version": "switch-intent.v1", "control_root": str(Path(root).resolve()),
            "backup_path": str(backup.resolve()), "candidate": new, "updated_at": datetime.now(UTC).isoformat(),
            "backup_sha256": _sha256(stage / "SHA256SUMS"),
        }
        intent["sha256"] = _intent_digest(intent)
        (stage / INTENT).write_text(json.dumps(intent), encoding="utf-8")
        if os.path.lexists(backup):
            raise ReleaseOpsError(f"备份目录已存在，拒绝替换：{backup}")
        stage.rename(backup)


def _identity_matches(identity: dict[str, Any], release_id: str) -> bool:
    return (
        identity.get("configured_release_id") == release_id == identity.get("effective_release_id")
        and not identity.get("runtime_fallback_reason")
    )


def switch(root: Path, new: str, old: str, backup: Path, identity: Identity, *,
           original_pointers: dict[str, str] | None = None, commit: str | None = None) -> dict[str, Any]:
    """Finish only the pointer writes still pending for the original verified candidate."""
    container = container_of(root)
    backup = Path(backup)
    if not os.path.lexists(backup) and original_pointers is None:
        original_pointers = pointer_fingerprints(root)
    phase = switch_phase(root, new, old, backup, original_pointers=original_pointers, commit=commit)
    source = backup if backup.exists() else container
    for release in dict.fromkeys((new, old, _snapshot_target(source, PREVIOUS))):
        verify(root, release)
    if not backup.exists():
        _publish_backup(root, new, backup)
        phase = switch_phase(root, new, old, backup, original_pointers=original_pointers, commit=commit)
    if phase != "switched":
        intent = _read_intent(root, backup)
        if intent is None:
            raise ReleaseOpsError("缺少原切换意图")
        if phase == "before_switch":
            _atomic_bytes(container / PREVIOUS, _pointer_bytes(PREVIOUS, old, intent["updated_at"]))
        _atomic_bytes(container / ACTIVE, _pointer_bytes(ACTIVE, new, intent["updated_at"]))
    if switch_phase(root, new, old, backup, original_pointers=original_pointers, commit=commit) != "switched":
        raise ReleaseOpsError("切换后的两个指针与原意图不符")
    seen = identity(Path(root))
    if not _identity_matches(seen, new):
        raise ReleaseOpsError(f"切换后运行身份不是 {new}：{seen}")
    return {"active": new, "previous": old, "backup": str(backup), "identity": seen}


def _check_backup_inside_reports(root: Path, backup: Path) -> None:
    """A rollback only trusts a backup that a deploy left under ``<control root>/.auto-pm/reports/`` (symlinks resolved), never an arbitrary folder (D-172)."""

    reports = (Path(root) / ".auto-pm" / "reports").resolve()
    try:
        inside = reports.is_relative_to(Path(root).resolve()) and backup.resolve().relative_to(reports) != Path()
    except ValueError:
        inside = False
    if not inside:
        raise ReleaseOpsError(f"备份目录必须在 {reports} 之下（解析符号链接后），拒绝回退：{backup}")


def _check_backup_sums(backup: Path) -> None:
    """The backup's ``SHA256SUMS`` must list exactly the three backup files, once each, and every hash must match.

    An empty or short file used to pass (nothing to check), which let a doctored pointer through; the old script's
    ``sha256sum -c`` failed on a file with no checksum lines.
    """

    sums = backup / "SHA256SUMS"
    if sums.is_symlink() or not sums.is_file():
        raise ReleaseOpsError(f"备份里没有 SHA256SUMS：{backup}")
    try:
        lines = sums.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as error:
        raise ReleaseOpsError(f"读不出备份的 SHA256SUMS：{error}") from error
    listed: dict[str, str] = {}
    for line in lines:
        digest, _, name = line.partition("  ")
        if not digest or not name or name in listed:
            raise ReleaseOpsError(f"备份的 SHA256SUMS 有坏行或重复行：{line!r}")
        listed[name] = digest
    if set(listed) != set(BACKUP_FILES):
        raise ReleaseOpsError(f"备份的 SHA256SUMS 必须正好列出 {', '.join(BACKUP_FILES)}，实际是：{', '.join(sorted(listed)) or '空'}")
    for name, digest in listed.items():
        path = backup / name
        if path.is_symlink() or not path.is_file() or _sha256(path) != digest:
            raise ReleaseOpsError(f"备份文件被改过或缺失：{name}")


def _check_legacy_rollback(base: Path, backup: Path, saved: dict[str, Any], target: str) -> None:
    """Old backups lack intended pointer bytes; restrict recovery to their original releases and pointer layout."""
    active_is_original = (base / ACTIVE).read_bytes() == (backup / ACTIVE).read_bytes()
    previous_is_original = (base / PREVIOUS).read_bytes() == (backup / PREVIOUS).read_bytes()
    if not previous_is_original and _snapshot_target(base, PREVIOUS) != target:
        raise ReleaseOpsError("当前前一版本不属于这次切换，拒绝用旧备份覆盖")
    if active_is_original:
        return
    active = _snapshot_target(base, ACTIVE)
    _installed_entry(saved, active)  # A release installed after the backup cannot be this switch's candidate.
    if active == target or (backup.parent.name.startswith(EVIDENCE_PREFIX)
                            and active != backup.parent.name.removeprefix(EVIDENCE_PREFIX)):
        raise ReleaseOpsError("当前活动版本与旧备份所属的发布不符，拒绝覆盖")


def rollback(root: Path, backup: Path, identity: Identity, *,
             original_pointers: dict[str, str] | None = None) -> dict[str, Any]:
    """Restore both pointers from ``backup`` (after its checksum check).  The manifest and the database stay as they are."""

    container = container_of(root)
    backup = Path(backup)
    _check_backup_inside_reports(root, backup)
    _check_backup_sums(backup)
    if original_pointers is not None and original_pointers != {slot: _sha256(backup / slot) for slot in POINTERS}:
        raise ReleaseOpsError("回退备份与原发布记录的指针摘要不符")
    target = _snapshot_target(backup, ACTIVE)
    live = _read_json(container / MANIFEST)
    saved = _read_json(backup / MANIFEST)
    for release in dict.fromkeys(_snapshot_target(backup, slot) for slot in POINTERS):
        if _installed_entry(saved, release) != _installed_entry(live, release):
            raise ReleaseOpsError(f"回退目标 {release} 的清单条目与备份不符")
        if not (container / "releases" / release).is_dir():
            raise ReleaseOpsError(f"回退目标未安装：{release}")
        verify(root, release)
    intent = _read_intent(root, backup)
    if intent is not None:
        _disposition(root, backup, intent["candidate"], target, intent)
    else:
        _check_legacy_rollback(container, backup, saved, target)
    for slot in POINTERS:
        original = (backup / slot).read_bytes()
        if (container / slot).read_bytes() != original:
            _atomic_bytes(container / slot, original)
    if any((container / slot).read_bytes() != (backup / slot).read_bytes() for slot in POINTERS):
        raise ReleaseOpsError("回退后的指针字节与最初备份不一致")
    seen = identity(Path(root))
    if not _identity_matches(seen, target):
        raise ReleaseOpsError(f"回退后运行身份不是 {target}：{seen}")
    return {"active": target, "identity": seen}
