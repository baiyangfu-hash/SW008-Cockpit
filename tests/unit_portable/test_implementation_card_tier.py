"""M2 four-tier checks on synthetic cards. No owner, approval or execution grant."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from auto_pm.application.core import implementation_card_tier as tier
from auto_pm.application.core.implementation_card_precheck import precheck_markdown_card
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.ui.cli.__main__ import cli

PID = "SW-2099-001"
PREFIX = (
    "01_Project自动化项目管理/Python自动化项目总库/02_在研项目/"
    "SW-2026-008_auto-pm_自动化项目管理工具/"
)
NOTICE = "packaging/windows/本机使用说明.md"


def _card(root: Path, *paths: str, level: str = "文档", folder: str = ".") -> Path:
    path = root / "sample.md"
    path.write_text(
        f"> 隔离基线：WORKTREE\n> 路径根：`{folder}`\n> 档次：{level}档\n\n"
        "| 路径 | 基线状态 |\n| --- | --- |\n" + "".join(f"| `{p}` | 计划新增 |\n" for p in paths),
        encoding="utf-8",
    )
    return path


def _issues(root: Path, *paths: str, level: str = "文档", folder: str = ".") -> list[str]:
    report = precheck_markdown_card(
        _card(root, *paths, level=level, folder=folder), workspace_root=root, command_tree={}
    )
    return [finding.rule for finding in report.findings]


@pytest.mark.parametrize(
    ("path", "level", "lower"),
    [
        ("README.md", "文档", ""),
        ("tests/test_sample.py", "测试", "文档"),
        ("tests/conftest.py", "产品", "测试"),
        ("auto_pm/contracts/sample.py", "核心", "产品"),
        ("02_规划/run.PS1", "产品", "测试"),
        (NOTICE, "核心", "产品"),
        ("docs/new.md", "核心", "文档"),
    ],
)
def test_highest_tier(tmp_path: Path, path: str, level: str, lower: str) -> None:
    for prefix in ("", PREFIX):
        assert _issues(tmp_path, prefix + path, level=level) == []
        if lower:
            assert _issues(tmp_path, prefix + path, level=lower) == ["tier"]


def test_exact_prefix_and_mixed_paths(tmp_path: Path) -> None:
    assert _issues(tmp_path, "./README.md", level="核心") == []
    assert _issues(tmp_path, "README.md", "tests/conftest.py", level="测试") == ["tier"]
    assert _issues(tmp_path, "README.md", "tests/conftest.py", level="产品") == []
    assert _issues(tmp_path, "tests\\CONFTesT.py", level="测试") == ["tier"]
    for prefix in (PREFIX * 2, PREFIX.rstrip("/") + "-other/", "elsewhere/"):
        assert _issues(tmp_path, prefix + "README.md") == ["tier"]


@pytest.mark.parametrize(
    "path",
    [
        "/source.md",
        "\\\\host\\file",
        "C:\\source.md",
        "./C:/source.md",
        "..\\source.md",
        "../source.md",
        ".",
        "./",
        " ",
        "file\x00name",
        "file\tname",
    ],
)
def test_validate_before_join(tmp_path: Path, path: str) -> None:
    assert "path_table" in _issues(tmp_path, path, folder="02_规划", level="核心")


def test_declaration_and_unavailable_history(tmp_path: Path) -> None:
    card = _card(tmp_path, "README.md")
    assert tier.CARD_TIER_FROZEN_COMMIT == "de7e6085455e159d6bf2d90cb7d9b8809508f1e5"
    for lines in ([], ["> 档次：待定"], ["> 档次：文档档", "> 档次：核心档"]):
        issues = tier.tier_findings(lines, ["README.md"], workspace_root=tmp_path, card_file=card)
        assert len(issues) == 1 and issues[0][0] == "tier"
    assert tier.tier_findings(["> 档次：文档档"], [], workspace_root=tmp_path, card_file=card) == []


@pytest.mark.production_guards
def test_public_card_and_planned_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "HOME",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.setenv(var, str(tmp_path / "profile"))
    root = tmp_path / "studio"
    project = root / (PID + "_Sample")
    project.mkdir(parents=True)
    (project / ".copier-answers.yml").write_text(
        json.dumps(dict(project_id=PID, project_name="Sample", stack="python")), encoding="utf-8"
    )
    registry = root / REGISTRY
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [
                    dict(project_id=PID, project_root=project.name, development_root=project.name)
                ],
            }
        ),
        encoding="utf-8",
    )
    for args in (
        ["init", "-q", "--template=", "-b", "main"],
        ["add", "."],
        ["commit", "-qm", "fixture"],
    ):
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                *args,
            ],
            check=True,
            timeout=15,
        )
    runner = CliRunner()
    base = ["-w", str(root), "--control-root", str(root)]
    card = _card(root, "README.md")
    common = ["--pid", PID, "--card-file", str(card)]
    pre = [*base, "implementation-card", "precheck", *common]
    work = [
        *base,
        "continuity",
        "work",
        "create",
        *common,
        "--work-id",
        "WORK-M2",
        "--kind",
        "WBS",
        "--title",
        "Synthetic card",
        "--owner",
        "fixture",
        "--idempotency-key",
        "synthetic-tier",
        "--scope",
        "README.md",
    ]
    result = runner.invoke(cli, pre)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["passed"]
    _card(root, "README.md", "auto_pm/contracts/sample.py")
    for args in (pre, work):
        result = runner.invoke(cli, args)
        assert result.exit_code == 1 and "核心档" in result.output
        assert not (root / ".auto-pm" / "continuity.db").exists()
    _card(root, "README.md")
    result = runner.invoke(cli, work)
    assert result.exit_code == 0, result.output
    item = json.loads(result.stdout)
    assert item["state"] == "PLANNED" and not item["authorization_ref"]
    assert item["source_fingerprint"] == "card:" + hashlib.sha256(card.read_bytes()).hexdigest()


def test_packaged_rules_are_pinned() -> None:
    raw = tier._RULES_FILE.read_bytes()
    assert (
        hashlib.sha256(raw).hexdigest()
        == "6953adc046e58c0d1179ab254514f584eb86d32ed3073838da3221137b9e1c3e"
    )
    rules = tier._load_rules()
    assert rules["project_prefix"] == PREFIX
    assert len({rule["id"] for rule in rules["rules"]}) == 58
    assert len(rules["behavior_suffixes"]) == 17


@pytest.mark.parametrize("fault", ["missing", "truncated", "version", "altered"])
def test_unavailable_rules_refuse_even_core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    raw = tier._RULES_FILE.read_bytes()
    path = tmp_path / "rules.json"
    if fault != "missing":
        modified = {
            "truncated": raw[:-3],
            "version": raw.replace(b'"1.0"', b'"2.0"'),
            "altered": raw.replace(b"README.md", b"NOTICE.md"),
        }[fault]
        assert raw != modified
        path.write_bytes(modified)
    monkeypatch.setattr(tier, "_RULES_FILE", path)
    assert _issues(tmp_path, "README.md", level="核心") == ["tier"]


def test_workspace_tools_are_not_loaded(tmp_path: Path) -> None:
    tools = tmp_path / PREFIX / "tests/tools"
    tools.mkdir(parents=True)
    (tools / "tier_classifier.py").write_text("# unrelated workspace file\n", encoding="utf-8")
    (tools / "tier_core_list.json").write_text("{}", encoding="utf-8")
    assert _issues(tmp_path, "README.md") == []
    assert _issues(tmp_path, NOTICE) == ["tier"]
