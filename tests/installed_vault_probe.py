"""Exercise shared specifications through the installed product using only synthetic documents."""

from __future__ import annotations

import importlib.metadata as md
import json
import subprocess
import sys
import traceback
from pathlib import Path

SHARED = "第三处 中文资料"
LEGACY = "00_Obsidian_Base全局规范文件仓库"
OLD_WORKSPACE = r"Z:\停用的合成工作空间"
PROJECT_A = "SW-2099-941"
PROJECT_B = "SW-2099-942"
BOTH_VALID = {"LSP-901": "V1.0.0", "LSP-907": "V1.0.0"}
MIXED = {
    **BOTH_VALID,
    "LSP-902": "V1.0.0",
    "LSP-903": "V1.0.0",
    "LSP-904": "V1.0.0",
    "LSP-905": "V1.0.0",
    "LSP-906": "V1.0.0",
}
EXPECTED = {
    "LSP-901": "passed",
    "LSP-902": "version_mismatch",
    "LSP-903": "unknown_version",
    "LSP-904": "missing_document",
    "LSP-905": "missing_spec",
    "LSP-906": "version_mismatch",
    "LSP-907": "passed",
}


def create_project(workspace: Path, project_id: str, baseline: dict[str, str]) -> None:
    folder = workspace / (project_id + "_合成项目")
    folder.mkdir(parents=True)
    (folder / ".copier-answers.yml").write_text(
        json.dumps(
            {
                "project_id": project_id,
                "project_name": "合成项目",
                "stack": "python",
                "business_line": "SW",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    table = "## Spec Snapshot\n\n| 规范编号 | 版本号 |\n|---|---|\n"
    table += "".join(f"| {key} | {version} |\n" for key, version in baseline.items())
    (folder / f"PM_SESSION_{project_id}.md").write_text(table, encoding="utf-8")


def create_vault(vault: Path, legacy: bool = False) -> None:
    notes = vault / "合成规范"
    notes.mkdir(parents=True)
    specs = {}
    ids = BOTH_VALID if legacy else MIXED
    for key in ids:
        if key == "LSP-905":
            continue  # The project's baseline refers to an absent registry item.
        relative = f"合成规范/{key}.md"
        canonical = f"{LEGACY}/{relative}" if legacy or key == "LSP-901" else relative
        if key == "LSP-907" and not legacy:
            canonical = "\\".join((OLD_WORKSPACE, LEGACY, "合成规范", key + ".md"))
        version = "V2.0.0" if key == "LSP-902" else "V1.0.0"
        specs[key] = {
            "title": "合成说明 " + key,
            "version": version,
            "canonical_path": canonical,
            "domain": "PLC",
            "lifecycle": "active",
        }
        if key == "LSP-904":
            continue  # Registered, with no corresponding document.
        doc_version = {"LSP-903": "未核实", "LSP-906": "V2.1.0"}.get(key, version)
        line = f"version: {doc_version}\n" if doc_version is not None else ""
        (vault / relative).write_text(
            f"---\nspec_id: {key}\n{line}---\n# Synthetic {key}\n", encoding="utf-8"
        )
    (vault / "spec_registry.json").write_text(
        json.dumps(
            {
                "version": "synthetic-1",
                "workspace_root": OLD_WORKSPACE,
                "specs": specs,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    # Cover files unknown to the product, including links and an independent Obsidian configuration.
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian/app.json").write_text('{"userSetting":true}', encoding="utf-8")
    (vault / "用户笔记.md").write_text("[[合成规范/LSP-901]]\n", encoding="utf-8")
    (vault / "用户附件.bin").write_bytes(bytes(range(128)))


def prepare(fixture: Path) -> None:
    create_project(fixture / "工程 A", PROJECT_A, MIXED)
    create_project(fixture / "工程 B", PROJECT_B, BOTH_VALID)
    create_project(fixture / "旧布局", PROJECT_B, BOTH_VALID)
    create_vault(fixture / SHARED)
    create_vault(fixture / "旧布局" / LEGACY, legacy=True)


def verify_read_only(fixture: Path) -> None:
    for root in (fixture / SHARED, fixture / "旧布局" / LEGACY):
        for file in (root / "spec_registry.json", root / "合成规范/LSP-901.md"):
            try:
                with file.open("r+b"):
                    pass
            except PermissionError:
                continue
            raise AssertionError(f"Could open a protected file for writing: {file}")
        for folder in (root, root / "合成规范"):
            path = folder / ".synthetic-write-probe"
            try:
                with path.open("xb"):
                    pass
            except PermissionError:
                continue
            path.unlink()
            raise AssertionError(f"Could create a file in protected vault: {folder}")


def gui(fixture: Path, action: str, workspace: Path) -> None:
    from PySide6.QtCore import QTimer, QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import qmlContext

    app = QGuiApplication(["installed-spec-vault"])
    errors = []

    def operate():
        try:
            (window,) = [w for w in app.topLevelWindows() if w.isVisible()]
            context = qmlContext(window)
            model = context.contextProperty("projectModel")
            project_id = PROJECT_A if workspace.name == "工程 A" else PROJECT_B
            assert [
                model.data(model.index(i, 0), model.ProjectIdRole) for i in range(model.rowCount())
            ] == [project_id]
            window.navigateToPage("specCenter")
            view = context.objectForName("specCenterView")
            assert view is not None and view.property("visible"), (
                "Specification center did not open"
            )
            bridge = context.contextProperty("specBridge")
            if action == "select":
                view.selectVault(QUrl.fromLocalFile(str(fixture / SHARED)))
            status = bridge.getVaultStatus()
            if action in {"unconfigured", "unreadable"}:
                assert status["status"] == action, status
                return
            assert (
                status["status"] == "ready"
                and status["bound"]
                and Path(status["root"]) == fixture / SHARED
            ), status
            entries = {item["spec_id"]: item for item in bridge.listSpecEntries("all")}
            for key in BOTH_VALID:
                assert entries[key]["file_exists"] and entries[key]["version"] == BOTH_VALID[key], (
                    entries
                )
            assert not entries["LSP-904"]["file_exists"], entries
            if action == "ready":
                report = fixture.parent / "工作台导出.json"
                saved = bridge.generateSpecReport("json", QUrl.fromLocalFile(str(report)))
                assert Path(saved["output_path"]) == report, saved
                assert (
                    json.loads(report.read_text(encoding="utf-8"))["specs"]["LSP-907"]["version"]
                    == "V1.0.0"
                )
                denied = bridge.generateSpecReport(
                    "json", QUrl.fromLocalFile(str(fixture / SHARED / "不得生成.json"))
                )
                assert denied["success"] is False and "库外" in denied["message"], denied
        except Exception:
            errors.append(traceback.format_exc())
        finally:
            app.quit()

    QTimer.singleShot(350, operate)
    entry = next(e for e in md.distribution("auto-pm").entry_points if e.name == "auto-pm")
    code = entry.load().main(
        args=["--workspace", str(workspace), "gui", "--advanced"], standalone_mode=False
    )
    assert not errors and code in (None, 0), "\n".join(errors)


def exercise(fixture: Path, console: Path, reports: Path) -> None:
    verify_read_only(fixture)
    first, second, old = (fixture / name for name in ("工程 A", "工程 B", "旧布局"))
    shared = fixture / SHARED

    def cli(ws: Path, *args: str, code: int = 0) -> str:
        result = subprocess.run(
            [str(console), "--workspace", str(ws), *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=40,
        )
        assert result.returncode == code, (args, result.returncode, result.stdout, result.stderr)
        return result.stdout

    def status(ws: Path, expected: str, bound: bool) -> dict:
        value = json.loads(cli(ws, "spec", "vault", "show", "--json"))
        assert value["status"] == expected and value["bound"] is bound, value
        return value

    def check(ws: Path, project_id: str, code: int) -> dict:
        return json.loads(
            cli(ws, "project", "snapshot", project_id, "--dry-run", "--json", code=code)
        )

    def open_gui(ws: Path, action: str) -> None:
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-X",
                "utf8",
                __file__,
                "gui",
                str(fixture),
                action,
                str(ws),
            ],
            check=True,
            timeout=60,
        )

    status(first, "unconfigured", False)
    no_vault = check(first, PROJECT_A, 1)
    assert no_vault["status"] == "unconfigured", no_vault
    open_gui(first, "unconfigured")
    open_gui(first, "select")
    assert Path(status(second, "ready", True)["root"]) == shared
    open_gui(second, "ready")
    mixed = check(first, PROJECT_A, 1)
    rows = {row["spec_id"]: row for row in mixed["checks"]}
    assert {key: row["status"] for key, row in rows.items()} == EXPECTED, rows
    assert (
        rows["LSP-902"]["snapshot_version"] == "V1.0.0"
        and rows["LSP-902"]["registry_version"] == "V2.0.0"
    ), rows
    assert rows["LSP-906"]["document_version"] == "V2.1.0", rows
    valid = check(second, PROJECT_B, 0)
    assert (
        valid["status"] == "passed" and {r["spec_id"] for r in valid["checks"]} == BOTH_VALID.keys()
    ), valid
    assert all(r["status"] == "passed" for r in valid["checks"]), valid
    (reports / "vault-baseline-checks.json").write_text(
        json.dumps([mixed, valid], ensure_ascii=False, indent=2), encoding="utf-8"
    )

    out = reports / "vault-external-report.json"
    cli(second, "spec", "report", "--format", "json", "--output", str(out))
    assert json.loads(out.read_text(encoding="utf-8"))["specs"]["LSP-901"]["version"] == "V1.0.0"
    rebound = fixture.parent / "断开的合成库"
    create_vault(rebound)
    cli(first, "spec", "vault", "set", str(rebound))
    assert Path(status(second, "ready", True)["root"]) == rebound
    rebound.rename(rebound.with_name("已移动的合成库"))
    status(
        old, "unreadable", True
    )  # Explicit selection takes priority over an intact legacy vault.
    invalid = check(old, PROJECT_B, 1)
    assert invalid["status"] == "unreadable", invalid
    open_gui(second, "unreadable")
    cli(first, "spec", "vault", "clear")
    assert not status(second, "unconfigured", False)["bound"]
    assert Path(status(old, "ready", False)["root"]) == old / LEGACY
    compatible = check(old, PROJECT_B, 0)
    assert compatible["status"] == "passed" and len(compatible["checks"]) == 2, compatible
    # Leave an actual external binding in force while pip uninstalls the product.
    cli(second, "spec", "vault", "set", str(shared))
    assert Path(status(first, "ready", True)["root"]) == shared


if __name__ == "__main__":
    action, raw_fixture, *args = sys.argv[1:]
    fixture = Path(raw_fixture)
    if action == "prepare":
        prepare(fixture)
    elif action == "verify-read-only":
        verify_read_only(fixture)
    elif action == "gui":
        gui(fixture, args[0], Path(args[1]))
    elif action == "exercise":
        exercise(fixture, Path(args[0]), Path(args[1]))
    else:
        raise ValueError(action)
