from __future__ import annotations

import json
from pathlib import Path
from subprocess import run

import pytest
from click.testing import CliRunner

from auto_pm.app_context import AppContext
from auto_pm.application.core.plc_baseline import SPEC_REGISTRY, export_plc_baseline
from auto_pm.domain.plc.spec_snapshot import check_project_snapshot
from auto_pm.domain.spec.core.vault import LEGACY_VAULT_DIR, bind_spec_vault
from auto_pm.ui.cli.project import project_group

SPEC = "LSP-906"
PROJECT = "SW-2099-901"


def write_registry(root, versions):
    root.mkdir(parents=True, exist_ok=True)
    specs = {
        spec_id: {"version": version, "canonical_path": f"{LEGACY_VAULT_DIR}/{spec_id}.md"}
        for spec_id, version in versions.items()
    }
    (root / "spec_registry.json").write_text(json.dumps({"specs": specs}), encoding="utf-8")


def write_document(root, spec_id=SPEC, version="V2.0.0"):
    (root / f"{spec_id}.md").write_text(
        f"---\nspec_id: {spec_id}\nversion: {version}\n---\n# 合成规范正文\n", encoding="utf-8"
    )


def write_session(root, versions):
    project = root / f"{PROJECT}_示例"
    project.mkdir(parents=True)
    (project / ".copier-answers.yml").write_text(
        json.dumps({"project_id": PROJECT, "project_name": "合成工程", "stack": "plc"}),
        encoding="utf-8",
    )
    session = project / f"PM_SESSION_{PROJECT}.md"
    session.write_text(
        "# 合成工程\n\n## 9. Spec Snapshot\n\n| 当前版本号（锁定） | 说明 | 规范编号 ID |\n|---|---|---|\n"
        + "".join(f"| {version} | 锁定 | {spec_id} |\n" for spec_id, version in versions.items())
        + f"\n## 参考表\n| {SPEC} | V1.0.0 |\n",
        encoding="utf-8",
    )
    return session


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    config = tmp_path / "隔离用户"
    monkeypatch.setattr(Path, "home", lambda: config)
    for env in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(env, str(config))
    return tmp_path


def test_cli_separates_unconfigured_broken_missing_unknown_mismatch_and_matching(isolated):
    workspace = isolated / "甲"
    session = write_session(workspace, {SPEC: "V1.0.0"})
    original = session.read_bytes()
    vault = isolated / "共用库"
    runner, context = CliRunner(), AppContext(str(workspace))

    def inspect(expected, code=1):
        result = runner.invoke(project_group, ["snapshot", PROJECT, "--json"], obj=context)
        assert result.exit_code == code, (result.output, result.exception)
        data = json.loads(result.output)
        (check,) = data["checks"]
        assert (check["status"], check["spec_id"], check["snapshot_version"]) == (
            expected,
            SPEC,
            "V1.0.0",
        )
        assert data["updated"] is False
        assert session.read_bytes() == original
        return check

    inspect("unconfigured")
    write_registry(vault, {})
    bind_spec_vault(vault)
    inspect("missing_spec")
    write_registry(vault, {SPEC: "V2.0.0"})
    inspect("missing_document")
    write_document(vault, version="V3.0.0")
    assert inspect("version_mismatch")["document_version"] == "V3.0.0"
    write_registry(vault, {SPEC: "未知"})
    inspect("unknown_version")
    write_registry(vault, {SPEC: "V2.0.0"})
    write_document(vault)
    assert inspect("version_mismatch")["registry_version"] == "V2.0.0"
    write_registry(vault, {SPEC: "V1.0.0"})
    write_document(vault, version="V1.0.0")
    assert inspect("passed", code=0)["document_version"] == "V1.0.0"
    write_registry(workspace / LEGACY_VAULT_DIR, {SPEC: "V1.0.0"})
    write_document(workspace / LEGACY_VAULT_DIR, version="V1.0.0")
    (vault / "spec_registry.json").unlink()
    inspect("unreadable")


def test_guarded_adoption_is_atomic_and_records_versions_in_project(isolated):
    workspace, vault = isolated / "乙", isolated / "只读库"
    session = write_session(workspace, {SPEC: "V1.0.0", "PM-042": ""})
    original = session.read_bytes()
    write_registry(vault, {SPEC: "V2.0.0", "PM-042": "V1.0.0"})
    write_document(vault)
    write_document(vault, "PM-042", "V1.0.0")
    bind_spec_vault(vault)
    command = ["snapshot", PROJECT, "--apply", "--json"]
    ctx = AppContext(str(workspace))
    denied = CliRunner().invoke(project_group, command, obj=ctx)
    assert denied.exit_code != 0
    assert session.read_bytes() == original

    result = check_project_snapshot(workspace, session, apply=True)
    assert [c.status for c in result.checks] == ["version_mismatch", "unknown_version"]
    assert not result.updated and session.read_bytes() == original
    session.write_text(
        session.read_text(encoding="utf-8").replace("|  | 锁定", "| V1.0.0 | 锁定"),
        encoding="utf-8",
    )
    contents = {p: p.read_bytes() for p in vault.iterdir()}
    assert check_project_snapshot(workspace, session, apply=True).updated
    text = session.read_text(encoding="utf-8")
    assert f"| V2.0.0 | 锁定 | {SPEC} |" in text
    assert f"{SPEC}：V1.0.0 → V2.0.0" in text
    assert str(vault / "spec_registry.json") in text
    assert f"## 参考表\n| {SPEC} | V1.0.0 |" in text
    assert check_project_snapshot(workspace, session, apply=True).status == "passed"
    assert session.read_text(encoding="utf-8") == text
    assert {p: p.read_bytes() for p in vault.iterdir()} == contents


def test_invalid_or_duplicate_snapshot_does_not_read_an_unrelated_table(isolated):
    workspace = isolated / "工程"
    session = write_session(workspace, {SPEC: "V1.0.0"})
    for contents in (
        "## Spec Snapshot\n| 规范编号 | 当前版本号 | 参考版本 |\n|---|---|---|\n| A | V1.0.0 | V2.0.0 |",
        "## Spec Snapshot\n\n## 无关\n| spec_id | version |\n|---|---|\n| LSP-906 | V1.0.0 |",
        "## Spec Snapshot\n| spec_id | version |\n|---|---|\n| A | V1.0.0 |\n| A | V2.0.0 |",
    ):
        session.write_text(contents, encoding="utf-8")
        assert check_project_snapshot(workspace, session, apply=True).status == "unverified"
        assert session.read_text(encoding="utf-8") == contents


def test_unreadable_session_returns_reason_and_json(isolated):
    workspace = isolated / "工程"
    session = write_session(workspace, {SPEC: "V1.0.0"})
    session.write_bytes(b"\xff\xfe")
    report = CliRunner().invoke(
        project_group, ["snapshot", PROJECT, "--json"], obj=AppContext(str(workspace))
    )
    assert report.exit_code == 1
    data = json.loads(report.output)
    assert data["status"] == "unverified" and not data["updated"]
    assert session.name in data["detail"]
    assert session.read_bytes() == b"\xff\xfe"


def test_git_baseline_exports_only_the_committed_registry(isolated):
    workspace, vault = isolated / "基线树", isolated / "已选库"
    project = workspace / "合成工程"
    project.mkdir(parents=True)
    (project / ".plc.json").write_text("{}", encoding="utf-8")
    write_registry(workspace / LEGACY_VAULT_DIR, {SPEC: "V1.0.0"})
    committed = (workspace / SPEC_REGISTRY).read_bytes()
    run(["git", "init", "--quiet", str(workspace)], check=True)
    run(["git", "-C", str(workspace), "add", "."], check=True)
    run(
        [
            "git",
            "-C",
            str(workspace),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--quiet",
            "-m",
            "Synthetic baseline",
        ],
        check=True,
    )
    write_registry(workspace / LEGACY_VAULT_DIR, {SPEC: "V2.0.0"})
    write_registry(vault, {SPEC: "V3.0.0"})
    bind_spec_vault(vault)
    destination = isolated / "导出"
    assert (
        export_plc_baseline(workspace, "HEAD", project.name, destination)
        == destination / project.name
    )
    assert (destination / SPEC_REGISTRY).read_bytes() == committed
