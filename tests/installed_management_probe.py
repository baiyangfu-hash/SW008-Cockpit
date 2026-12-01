"""Exercise pause, opt-in Git integrations and uninstall in disposable wheel fixtures."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import traceback
from pathlib import Path

PROJECTS = ("SW-2099-911", "SW-2099-912")
CUSTOM = "SW-2099-913"
GOVERNED = "SW-2026-008"  # Identity required by the workspace gate CLI.
ALL_PROJECTS = (*PROJECTS, CUSTOM, GOVERNED)
USER_CONFIG = b"[user]\n\tfixturePreference = keep-me\n"


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    return result.stdout + result.stderr


def project(root: Path, project_id: str) -> Path:
    return root / (project_id + "_暂停验收")


def manifest(root: Path) -> dict[str, str]:
    rows = {}
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            rows[name] = "LINK:" + str(path.readlink())
        elif path.is_dir():
            rows[name + "/"] = "DIR"
        else:
            rows[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return rows


def prepare(root: Path, evidence: Path) -> None:
    # Exact project hook installed by the public 1.3.3 release, frozen independently of the candidate.
    legacy = Path(__file__).with_name("fixtures") / "pre-commit-v1.3.3.sh"
    for project_id in ALL_PROJECTS:
        repo = project(root, project_id)
        repo.mkdir(parents=True)
        git(repo, "init", "--quiet")
        git(repo, "config", "core.autocrlf", "false")
        git(repo, "config", "user.name", "Synthetic Engineer")
        git(repo, "config", "user.email", "fixture@example.invalid")
        git(repo, "config", "user.fixtureSetting", "保留此设置")
        (repo / ".copier-answers.yml").write_text(
            json.dumps(
                {
                    "project_id": project_id,
                    "project_name": "暂停验收",
                    "stack": "python",
                    "business_line": "SW",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (repo / "notes.txt").write_bytes(b"initial user content\n")
        if project_id == GOVERNED:
            registry = repo / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
            registry.parent.mkdir()
            registry.write_text(
                json.dumps(
                    {
                        "projects": [
                            {
                                "project_id": GOVERNED,
                                "project_root": ".",
                                "development_root": ".",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
        git(repo, "add", ".")
        git(repo, "commit", "--quiet", "-m", "Initial synthetic project")
        # A user-owned Git hook must still run when the product has been removed.
        hooks = repo / ".git" / "hooks"
        if project_id == CUSTOM:
            git(repo, "config", "core.hooksPath", ".git/user hooks")
            hooks = repo / ".git" / "user hooks"
            hooks.mkdir()
            owned = hooks / "pre-commit"
            owned.write_bytes(
                b"#!/bin/sh\n# auto-pm pre-commit is mentioned in this user-owned hook.\nexit 0\n"
            )
            owned.chmod(0o755)
        post_commit = hooks / "post-commit"
        post_commit.write_bytes(b"#!/bin/sh\necho synthetic-user-hook-ran >&2\n")
        post_commit.chmod(0o755)
    old = project(root, PROJECTS[1]) / ".git" / "hooks" / "pre-commit"
    old.write_bytes(legacy.read_bytes().replace(b"\r\n", b"\n"))
    old.chmod(0o755)
    evidence.write_text(json.dumps(manifest(root), indent=2, sort_keys=True), encoding="utf-8")


def assert_project_state(root: Path, evidence: Path, removed_legacy: bool) -> None:
    expected = json.loads(evidence.read_text(encoding="utf-8"))
    if removed_legacy:
        del expected[
            project(root, PROJECTS[1]).relative_to(root).as_posix() + "/.git/hooks/pre-commit"
        ]
    actual = manifest(root)
    changed = [
        key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key)
    ]
    assert not changed, f"Changed synthetic project files/directories: {sorted(changed)}"


def management(console: Path, root: Path, action: str) -> dict:
    result = subprocess.run(
        [str(console), "--workspace", str(root), "management", action, "--json"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
    )
    return json.loads(result.stdout)


def gui(root: Path, action: str) -> None:
    import importlib.metadata as md

    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import qmlContext

    app = QGuiApplication(["installed-management-acceptance"])
    errors = []

    def operate():
        try:
            (window,) = [window for window in app.topLevelWindows() if window.isVisible()]
            context = qmlContext(window)
            watcher = context.contextProperty("fileWatcherBridge")
            bridge = context.contextProperty("workbenchBridge")
            if action == "install":
                assert watcher.isWatcherEnabled(), (
                    "Fresh workspace did not start with its watcher enabled"
                )
                assert bridge.isHooksInstalled(PROJECTS[1]), (
                    "Pre-existing legacy integration missing"
                )
                assert not bridge.isHooksInstalled(PROJECTS[0]), (
                    "Clean project already reports active hooks"
                )
                assert not bridge.installHooks(CUSTOM)["success"], (
                    "Custom hook configuration silently overridden"
                )
                result = bridge.installHooks(PROJECTS[0])
                assert result["success"] and bridge.isHooksInstalled(PROJECTS[0]), result
            elif action == "paused":
                assert not watcher.isWatcherEnabled(), "Watcher restarted despite persisted pause"
                for project_id in PROJECTS:
                    assert bridge.isHooksInstalled(project_id), (
                        "Closing/pausing silently changed Git hooks"
                    )
                    for _ in range(2):
                        result = bridge.uninstallHooks(project_id)
                        assert result["success"], result
                    assert not bridge.isHooksInstalled(project_id), project_id
                bridge.uninstallHooks(CUSTOM)  # The independently captured user files must survive.
            elif action == "resumed":
                assert watcher.isWatcherEnabled(), "Resume did not reactivate the watcher"
                console = Path(sys.executable).with_name(
                    "auto-pm.exe" if os.name == "nt" else "auto-pm"
                )
                assert management(console, root, "pause")["paused"]
                loop = QEventLoop()
                poll = QTimer()
                poll.timeout.connect(
                    lambda: loop.quit() if not watcher.isWatcherEnabled() else None
                )
                poll.start(100)
                QTimer.singleShot(8000, loop.quit)
                loop.exec()
                poll.stop()
                assert not watcher.isWatcherEnabled(), "Open window missed CLI pause"
                watcher.toggleWatcher(True)
                assert watcher.isWatcherEnabled(), "QML resume switch did not start the watcher"
                watcher.toggleWatcher(False)
                assert not watcher.isWatcherEnabled(), "QML pause switch did not stop the watcher"
            else:
                raise AssertionError(action)
            window.close()
        except Exception:
            errors.append(traceback.format_exc())
        finally:
            app.quit()

    QTimer.singleShot(350, operate)
    entry = next(e for e in md.distribution("auto-pm").entry_points if e.name == "auto-pm")
    exit_code = entry.load().main(
        args=["--workspace", str(root), "gui", "--advanced"], standalone_mode=False
    )
    assert not errors and exit_code in (None, 0), "\n".join(errors)


def exercise(root: Path, evidence: Path, console: Path, retained: Path) -> None:
    assert_project_state(root, evidence, False)

    def cli(action: str) -> dict:
        return management(console, root, action)

    assert not cli("status")["paused"]
    call_gui = [sys.executable, "-I", "-B", "-X", "utf8", __file__, "gui", str(root)]
    subprocess.run([*call_gui, "install"], check=True, timeout=60)
    assert not cli("status")["paused"], "Closing the GUI persisted an unsolicited pause"
    for project_id in PROJECTS:
        details = management(console, project(root, project_id), "status")["git_hooks"]
        assert "pre-commit" in details["active_hooks"], details
    for _ in range(2):
        assert cli("pause")["paused"]
    subprocess.run([*call_gui, "paused"], check=True, timeout=60)
    for project_id in PROJECTS:
        details = management(console, project(root, project_id), "status")["git_hooks"]
        assert not details["active_hooks"], details
    # The separately governed workspace also supports an opt-in pair of Git gates.
    repo = project(root, GOVERNED)
    hooks = [str(console), "--workspace", str(repo), "--control-root", str(repo), "git-hook"]
    subprocess.run([*hooks, "install"], check=True, timeout=45)
    subprocess.run([*hooks, "status"], check=True, timeout=45)
    details = management(console, repo, "status")["git_hooks"]
    assert set(details["active_hooks"]) == {"pre-commit", "commit-msg"}, details
    for _ in range(2):
        subprocess.run([*hooks, "uninstall"], check=True, timeout=45)
    assert not management(console, repo, "status")["git_hooks"]["active_hooks"]
    assert not cli("resume")["paused"]
    subprocess.run([*call_gui, "resumed"], check=True, timeout=60)
    status = cli("status")
    assert status["paused"], "Toolbar pause was lost on process exit"
    data = Path(status["data_root"])
    assert data.is_dir() and not data.is_relative_to(root) and not data.is_relative_to(sys.prefix)
    assert_project_state(root, evidence, True)
    retained.write_text(
        json.dumps({"path": str(data), "manifest": manifest(data)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(status, ensure_ascii=False))


def post_uninstall(root: Path, evidence: Path, retained: Path) -> None:
    assert_project_state(root, evidence, True)
    data = json.loads(retained.read_text(encoding="utf-8"))
    assert manifest(Path(data["path"])) == data["manifest"], "User data changed during uninstall"
    for project_id in ALL_PROJECTS:
        repo = project(root, project_id)
        previous = git(repo, "rev-parse", "HEAD").strip()
        (repo / "notes.txt").write_bytes(b"edited after removal\n")
        git(repo, "add", "notes.txt")
        result = git(repo, "commit", "-m", "Edit after removing the cockpit")
        assert "synthetic-user-hook-ran" in result, result
        assert git(repo, "rev-parse", "HEAD^").strip() == previous
        assert git(repo, "show", "HEAD:notes.txt").strip() == "edited after removal"


TASK_NAMESPACE = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
# These RegistrationInfo fields describe a definition. All other fields affect the gate.
TASK_DESCRIPTION_FIELDS = {"Date", "Author", "Description", "Documentation", "Source", "Version"}


def digest(value: object) -> str:
    serialized = json.dumps(value, sort_keys=True, default=lambda data: data.hex())
    return hashlib.sha256(serialized.encode()).hexdigest()


def text_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def task_record(row: dict) -> dict:
    """Fingerprint task definition fields in memory. Preserve action text, argument order and XML attributes."""
    from xml.etree import ElementTree as ET

    root = ET.fromstring(row["xml"])
    if root.tag != TASK_NAMESPACE + "Task":
        raise ValueError("Unexpected task definition namespace or root")

    def value(node: ET.Element) -> list:
        # Discard indentation between elements. Whitespace inside leaf values can affect execution.
        node_text = node.text or ""
        if len(node) and not node_text.strip():
            node_text = ""
        tail = node.tail or ""
        return [
            node.tag,
            node.attrib,
            node_text,
            tail if tail.strip() else "",
            [value(c) for c in node],
        ]

    behaviors = {}
    section_order = []
    metadata = {}
    for group in root:
        if group.tag == TASK_NAMESPACE + "RegistrationInfo":
            for field in list(group):
                name = field.tag.removeprefix(TASK_NAMESPACE)
                if (
                    name in TASK_DESCRIPTION_FIELDS
                    and field.tag == TASK_NAMESPACE + name
                    and not field.attrib
                    and not len(field)
                    and not (field.tail or "").strip()
                ):
                    metadata.setdefault(name, []).append(value(field))
                    group.remove(field)
            # Retain other registration data, notably SecurityDescriptor, URI, and extensions.
            if not len(group) and not group.attrib and not (group.text or "").strip():
                continue
        name = group.tag.removeprefix(TASK_NAMESPACE)
        section_order.append(name)
        behaviors.setdefault(name, []).append(value(group))
    behavior_hashes = {name: digest(values) for name, values in behaviors.items()}
    behavior_hashes["effective_enabled"] = digest(row["enabled"])
    behavior_hashes["root_attributes"] = digest(root.attrib)
    if (root.text or "").strip():
        behavior_hashes["root_text"] = text_digest(root.text)
    # Unknown elements retain their position relative to the other execution groups.
    behavior_hashes["section_order"] = digest(section_order)
    result = {
        "execution": behavior_hashes,
        "registration_metadata": {name: digest(values) for name, values in metadata.items()},
        "xml_sha256": text_digest(row["xml"]),
    }
    if "dacl" in row:  # Only read the live DACL of this trial's sentinel.
        result["dacl_sha256"] = text_digest(row["dacl"])
        result["execution"]["dacl"] = result["dacl_sha256"]
    return result


def scheduled_tasks_snapshot(rows: list[dict]) -> dict:
    tasks = {}
    raw_definitions = []
    for row in rows:
        key = text_digest(row["path"])
        if key in tasks:
            raise ValueError(f"Duplicate scheduled task identifier: {key}")
        task = task_record(row)
        tasks[key] = task
        encoded = base64.b64encode(bytes.fromhex(task["xml_sha256"])).decode("ascii")
        raw_definitions.append(row["path"] + "|" + encoded)
    # Preserve the original full-XML aggregate alongside the individually comparable definitions.
    return {"count": len(tasks), "sha256": digest(sorted(raw_definitions)), "tasks": tasks}


def changed_fields(before: dict, after: dict) -> list[str]:
    return sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))


def scheduled_task_differences(before: dict, after: dict) -> dict:
    execution, metadata, formatting = {}, {}, []
    for key in sorted(before.keys() | after.keys()):
        if key not in before:
            execution[key] = ["added"]
            continue
        if key not in after:
            execution[key] = ["removed"]
            continue
        old, new = before[key], after[key]
        changed = changed_fields(old["execution"], new["execution"])
        descriptions = changed_fields(old["registration_metadata"], new["registration_metadata"])
        if changed:
            execution[key] = changed
        if descriptions:
            metadata[key] = descriptions
        if not changed and not descriptions and old["xml_sha256"] != new["xml_sha256"]:
            formatting.append(key)
    return {
        "execution": execution,
        "registration_metadata": metadata,
        "xml_representation": formatting,
    }


def changed_windows_registrations(before: dict, after: dict) -> list[str]:
    def comparable(section: str, snapshot: dict) -> dict | None:
        record = snapshot.get(section)
        if section == "TaskScheduler" and record and "tasks" in record:
            return {key: task["execution"] for key, task in record["tasks"].items()}
        if record and section.startswith(("HKCU-", "HKLM-")) and record.get("count") == 0:
            # An empty Run/RunOnce key cannot launch a program. Preserve its raw presence in evidence.
            return {field: value for field, value in record.items() if field != "present"}
        return record

    return sorted(
        key
        for key in before.keys() | after.keys()
        if comparable(key, before) != comparable(key, after)
    )


def windows_state(report: Path, baseline: Path | None, sentinel_file: Path | None) -> None:
    """Compare registration definitions only. Never persist task actions or registry contents."""
    import ctypes
    import winreg

    result = {}
    for folder_id, label in ((7, "Startup-user"), (24, "Startup-common")):
        buf = ctypes.create_unicode_buffer(32768)
        code = ctypes.windll.shell32.SHGetFolderPathW(None, folder_id | 0x4000, None, 0, buf)
        if code != 0:
            raise OSError(f"Cannot resolve Windows {label} folder ({code})")
        directory = Path(buf.value)
        entries = manifest(directory)
        result[label] = {
            "present": directory.is_dir(),
            "count": len(entries),
            "sha256": digest(entries),
        }

    for hive, label in ((winreg.HKEY_CURRENT_USER, "HKCU"), (winreg.HKEY_LOCAL_MACHINE, "HKLM")):
        for view, bits in ((winreg.KEY_WOW64_32KEY, "32"), (winreg.KEY_WOW64_64KEY, "64")):
            for name in ("Run", "RunOnce"):
                key_name = rf"Software\Microsoft\Windows\CurrentVersion\{name}"
                entries = {}
                try:
                    with winreg.OpenKey(hive, key_name, access=winreg.KEY_READ | view) as key:
                        for index in range(winreg.QueryInfoKey(key)[1]):
                            item, value, kind = winreg.EnumValue(key, index)
                            entries[item] = (kind, value)
                    present = True
                except FileNotFoundError:
                    present = False
                result[f"{label}-{bits}-{name}"] = {
                    "present": present,
                    "count": len(entries),
                    "sha256": digest(entries),
                }

    # Read display-independent task definitions, excluding volatile run status and last-run time.
    command = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$scheduler = New-Object -ComObject Schedule.Service
$scheduler.Connect()
$folders = [Collections.Generic.Stack[object]]::new()
$folders.Push($scheduler.GetFolder('\'))
$rows = [Collections.Generic.List[object]]::new()
while ($folders.Count) {
    $folder = $folders.Pop()
    foreach ($task in $folder.GetTasks(1)) {
        $row = @{path = [string]$task.Path; xml = [string]$task.Xml; enabled = [bool]$task.Enabled}
        if ($task.Path -ceq $env:SW008_SYNTHETIC_TASK_PATH) {
            $row.dacl = [string]$task.GetSecurityDescriptor(4)
        }
        $rows.Add($row)
    }
    foreach ($child in $folder.GetFolders(0)) { $folders.Push($child) }
}
ConvertTo-Json -InputObject $rows.ToArray() -Depth 3 -Compress
"""
    sentinel = json.loads(sentinel_file.read_text(encoding="utf-8")) if sentinel_file else None
    env = {**os.environ, "SW008_SYNTHETIC_TASK_PATH": sentinel["path"] if sentinel else ""}
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        encoding="utf-8",
        errors="strict",
        env=env,
        timeout=90,
    )
    if proc.returncode:
        raise RuntimeError(f"Cannot enumerate scheduled task registrations: {proc.stderr}")
    result["TaskScheduler"] = scheduled_tasks_snapshot(json.loads(proc.stdout))
    report.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    if baseline is not None:
        before = json.loads(baseline.read_text(encoding="utf-8"))
        differences = scheduled_task_differences(
            before["TaskScheduler"]["tasks"], result["TaskScheduler"]["tasks"]
        )
        report.with_name(report.stem + "-task-changes.json").write_text(
            json.dumps(differences, indent=2, sort_keys=True), encoding="utf-8"
        )
        print(json.dumps(differences, sort_keys=True))
        changed = changed_windows_registrations(before, result)
        assert not changed, f"Windows registrations changed: {changed}"
    if sentinel:
        verify_task_sentinel(result["TaskScheduler"]["tasks"], sentinel)


def verify_task_sentinel(tasks: dict, sentinel: dict) -> None:
    key = text_digest(sentinel["path"])
    actual = tasks.get(key, {})
    for field in ("xml_sha256", "dacl_sha256"):
        assert actual.get(field) == sentinel[field], (
            f"Synthetic task {key}: {field} changed or missing"
        )


if __name__ == "__main__":
    mode, raw_root, *extra = sys.argv[1:]
    root = Path(raw_root)
    if mode != "windows-state":
        config = root.parent / "synthetic-user.gitconfig"
        if mode == "prepare":
            config.write_bytes(USER_CONFIG)
        assert config.read_bytes() == USER_CONFIG, "Synthetic global Git preferences changed"
        os.environ["GIT_CONFIG_GLOBAL"] = str(config)
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    if mode == "windows-state":
        import argparse

        arguments = argparse.ArgumentParser()
        arguments.add_argument("--baseline", type=Path)
        arguments.add_argument("--sentinel", type=Path)
        options = arguments.parse_args(extra)
        windows_state(root, options.baseline, options.sentinel)
    elif mode == "prepare":
        prepare(root, Path(extra[0]))
    elif mode == "gui":
        gui(root, extra[0])
    elif mode == "exercise":
        exercise(root, *map(Path, extra))
    elif mode == "post-uninstall":
        post_uninstall(root, *map(Path, extra))
    else:
        raise ValueError(mode)
