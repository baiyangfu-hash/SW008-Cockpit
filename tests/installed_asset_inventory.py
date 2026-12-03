"""Discover public operations in an installed cockpit and join actual acceptance evidence."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

import click
from click.testing import CliRunner

import auto_pm
from auto_pm.ui.cli.__main__ import cli

# Only name operations that the corresponding case actually calls and examines.
# A case result describes the criteria in that report, not every flag of the command.
FEATURE_COMMANDS = {
    "discover-catalog": ["pm catalog"],
    "project-context": ["context resolve"],
    "explicit-change": ["change create", "change list", "change show", "change transition"],
    "spec-registry": ["spec lint"],
    "agent-guard": ["agent list", "agent register"],
    "inbox-replay": ["pm inbox note", "pm inbox list"],
    "ledger-backup": ["continuity backup", "continuity verify-backup"],
    "file-workflow": ["workflow list", "workflow run", "workflow history", "workflow status"],
    "file-guard": ["constraint guard", "constraint verify"],
    "document-links": ["doc check"],
    "vartable-io": ["vartable detect-format", "vartable parse", "vartable convert"],
    "role-pack": ["role list", "role check"],
}
HIDDEN_COMPATIBILITY = {"constraint guard", "constraint verify"}
REPORT_NAMES = ("feature-checks.json", "project-journey.json", "luna-mission.json")
REPORT_TITLES = ("独立功能检查", "创建工程与重开", "Luna 任务全流程")
CASE_TITLES = {
    "discover-catalog": "发现可用操作和准备范围所需的参数",
    "project-context": "从目录与工程号确认同一工程，核对依据文件",
    "explicit-change": "创建变更草稿，列出并读取详情，提交后重新查看状态",
    "spec-registry": "找出登记路径上的缺失文件，补齐后复查",
    "agent-guard": "识别内置 Agent 并阻止自行登记",
    "inbox-replay": "重复接收笔记后只生成一条记录",
    "ledger-backup": "备份个人账本并校验内容一致",
    "file-workflow": "运行文件工作流，核对私人记录及团队工程兼容性",
    "file-guard": "保存文件快照并发现文件被改动",
    "document-links": "找到坏链接，补齐文件后重新检查",
    "vartable-io": "识别、解析并导出合成变量表",
    "role-pack": "拒绝缺失的角色文件并识别有效角色",
    "template-discovery": "在安装包中找到 Python 工程模板",
    "create-preview": "预览创建工程的结果",
    "create-project": "创建工程，读回详情，运行初始程序",
    "existing-project-protected": "遇到重名工程时保留已有文件",
    "missing-plc-standard": "缺少 PLC 规范时阻止创建",
    "gui-create-open": "从桌面新建工程并打开",
    "gui-reopen": "退出后重新打开原工程",
    "project.create": "新建任务所用工程",
    "project.open": "打开已选工程",
    "request.save": "保存需求",
    "scope.submit": "从同一需求提交变更范围",
    "scope.approve": "测试审批人确认范围",
    "mission.create": "生成并关联 Mission",
    "execution.start": "启动本次执行",
    "quality.verify": "运行批准的验收检查",
    "acceptance.close": "测试审批人确认成果并收口",
}
LABELS = {
    "PASS": "通过", "FAIL": "失败", "NOT_TESTED": "未测",
    "TESTED_SCOPE_PASSED": "所列案例通过", "CASE_INCOMPLETE_OR_FAILED": "案例失败或未完成",
}


def collect_evidence(directory: Path):
    by_cli = defaultdict(list)
    other = []
    sources = {}
    for filename in REPORT_NAMES:
        path = directory / filename
        if not path.exists():
            sources[filename] = {"present": False}
            continue
        raw = path.read_bytes()
        report = json.loads(raw.decode("utf-8-sig"))
        overall = report.get("result", report.get("status"))
        sources[filename] = {"present": True, "sha256": hashlib.sha256(raw).hexdigest(), "status": overall}

        if filename == "feature-checks.json":
            if report.get("schema") != "installed-feature-checks.v1":
                raise ValueError(f"{filename} has an unsupported schema")
            for case in report["checks"]:
                evidence = {"file": filename, "case": case["id"], "status": case["status"],
                            "criterion": case["criterion"], "limit": case["limit"]}
                sources[filename].setdefault("cases", []).append({"id": case["id"], "status": case["status"]})
                targets = FEATURE_COMMANDS.get(case["id"], [])
                for name in targets:
                    by_cli[name].append(evidence)
                if not targets:
                    other.append(evidence)
        elif filename == "project-journey.json":
            if report.get("schema_version") != "project-journey.v1":
                raise ValueError(f"{filename} has an unsupported schema")
            for step in report["steps"]:
                evidence = {"file": filename, "case": step["id"], "status": step["status"],
                            "channel": step["channel"]}
                sources[filename].setdefault("cases", []).append({"id": step["id"], "status": step["status"]})
                for parts in step.get("cli_paths", []):
                    by_cli[" ".join(parts)].append(evidence)
                if step.get("gui_paths") or not step.get("cli_paths"):
                    other.append({**evidence, "gui_paths": step.get("gui_paths", [])})
        else:
            # Most of this journey uses the GUI and its native services. Only the explicitly
            # recorded agent CLI invocations belong to the CLI behavior column.
            for parts in report["cli_paths"]:
                name = " ".join(parts)
                by_cli[name].append({"file": filename, "case": report["scenario"], "status": overall,
                                     "criterion": "Installed CLI invocation in the same recorded project and mission journey."})
            for step in report.get("individual", []):
                other.append({"file": filename, **step})
                for parts in step.get("cli_paths", []):
                    by_cli[" ".join(parts)].append({"file": filename, "case": step["feature"],
                        "status": step["result"], "criterion": step["evidence"]})
                sources[filename].setdefault("cases", []).append({"id": step["feature"], "status": step["result"]})
            sources[filename]["model"] = report.get("model")
            sources[filename]["inference_location"] = report.get("inference_location")
    return by_cli, other, sources


def measure_help(name: str, command: click.Command, runner: CliRunner, env: dict[str, str]):
    # Eager --help on the real bound leaf never runs the parent group's mutating callbacks.
    # This tests the installed leaf's own help renderer; business execution is scored separately.
    prog = "auto-pm " + name
    result = runner.invoke(command, ["--help"], prog_name=prog, env=env, terminal_width=160)
    text = result.output
    if result.exit_code == 0 and f"Usage: {prog}" in text and "--help" in text:
        usage = next(line.strip() for line in text.splitlines() if line.startswith("Usage: "))
        return {"status": "PASS", "usage": usage, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
    return {"status": "FAIL", "exit_code": result.exit_code, "detail": text[-800:]}


def untested_reason(path: tuple[str, ...]) -> str:
    if path[0] == "plc":
        return "No direct offline PLC engineering case for this command appears in the supplied reports."
    if path[0] in {"pr", "release"}:
        return "The trial covers a local synthetic task. It has no direct case for this collaboration or release command."
    if path[0] == "gui":
        return "Look up the desktop and GUI evidence for specific actions. No direct CLI behavioral case is linked here."
    return "No directly asserted case for this CLI operation appears in the supplied evidence reports."


def compile_inventory(directory: Path, workspace: Path, profile: Path) -> dict:
    by_cli, other, sources = collect_evidence(directory)
    runner = CliRunner()
    env = {
        "HOME": str(profile), "USERPROFILE": str(profile), "APPDATA": str(profile), "LOCALAPPDATA": str(profile),
        "XDG_CONFIG_HOME": str(profile), "XDG_DATA_HOME": str(profile), "XDG_CACHE_HOME": str(profile),
        "XDG_STATE_HOME": str(profile), "LANGUAGE": "en", "NO_COLOR": "1",
    }
    result = runner.invoke(cli, ["-w", str(workspace), "--control-root", str(workspace), "pm", "catalog"], env=env)
    if result.exit_code:
        raise ValueError(f"pm catalog failed with exit {result.exit_code}: {result.output[-800:]}")
    catalog = json.loads(result.stdout)
    if catalog["schema_version"] != "cli-syntax-catalog.v1":
        raise ValueError("Unsupported installed command catalog")
    rows = catalog["commands"]
    paths = {tuple(row["path"]) for row in rows}
    parents = {path[:-1] for path in paths}
    if len(paths) != len(rows) or not paths:
        raise ValueError("Command catalog is empty or contains duplicates")

    assets = []
    for row in rows:
        path = tuple(row["path"])
        if path in parents:
            continue
        name = " ".join(path)
        context = click.Context(cli, info_name="auto-pm")
        for part in path:
            if not isinstance(context.command, click.Group):
                raise ValueError(f"Unreachable command group: {name}")
            child = context.command.get_command(context, part)
            if child is None or child.hidden:
                raise ValueError(f"Unreachable public command: {name}")
            context = click.Context(child, info_name=part, parent=context)
        evidence = by_cli.pop(name, [])
        if not evidence:
            behavior = "NOT_TESTED"
        elif all(item["status"] == "PASS" for item in evidence):
            behavior = "TESTED_SCOPE_PASSED"
        else:
            # A failed multi-action case does not establish that every individual callback failed.
            behavior = "CASE_INCOMPLETE_OR_FAILED"
        description = row["description"] or f"{name}（本版命令目录未提供用途说明）"
        assets.append({**row, "description": description, "help": measure_help(name, context.command, runner, env),
                       "behavior_status": behavior, "behavior_evidence": evidence,
                       "behavior_note": "See the linked case and its assertions." if evidence else untested_reason(path)})
    extra = set(by_cli) - HIDDEN_COMPATIBILITY
    if extra:
        raise ValueError(f"Behavior report references unknown public commands: {sorted(extra)}")
    help_totals = Counter(asset["help"]["status"] for asset in assets)
    behavior_totals = Counter(asset["behavior_status"] for asset in assets)
    return {
        "schema_version": "installed-feature-assets.v1",
        "result": "PASS" if help_totals["PASS"] == len(assets) else "FAIL",
        "package_version": auto_pm.__version__,
        "scope": {
            "result": "Public CLI inventory completeness and leaf help rendering",
            "behavior_status": "Only the named cases and criteria. NOT_TESTED means no direct CLI behavior proof in the supplied reports.",
            "non_cli": "GUI and service assertions have their own channel. Mixed-channel project cases include explicitly recorded CLI reads.",
            "model": "See luna-mission.json for generator and execution provider provenance.",
        },
        "summary": {"top_level": len({p[0] for p in paths}), "public_nodes": len(paths), "public_leaves": len(assets),
                    "help": dict(sorted(help_totals.items())), "behavior": dict(sorted(behavior_totals.items()))},
        "evidence_reports": sources, "commands": assets, "non_cli_or_unmapped_cases": other,
        "compatibility_commands_tested_outside_public_catalog": dict(by_cli),
    }


def write_readable_reports(directory: Path, report: dict) -> None:
    totals = report["summary"]
    behavior = totals["behavior"]
    lines = [
        "# 驾驶舱功能实测结果", "",
        f"本次安装版有 **{totals['top_level']} 个功能入口，{totals['public_leaves']} 个公开命令动作**。"
        f"其中 {totals['help'].get('PASS', 0)} 个成功显示自己的用法。", "",
        f"按本轮原始报告，**{behavior.get('TESTED_SCOPE_PASSED', 0)} 个动作**有直接业务断言且所列案例通过，"
        f"**{behavior.get('NOT_TESTED', 0)} 个动作**尚无直接业务测试，"
        f"**{behavior.get('CASE_INCOMPLETE_OR_FAILED', 0)} 个动作**关联失败或未完成的案例。", "",
        "桌面操作和产品自动执行的步骤单独列在下面。用户可以从工程或任务进入，"
        "维护者可在同目录的 `逐项功能.csv` 中按用途、命令或验收状态筛选。", "",
    ]
    for name, title in zip(REPORT_NAMES, REPORT_TITLES, strict=True):
        source = report["evidence_reports"][name]
        lines.extend([f"## {title}", ""])
        if not source["present"]:
            lines.extend([f"尚无 `{name}` 原始报告。", ""])
            continue
        status = source["status"]
        lines.extend([f"整体结果为**{LABELS.get(status, status)}**。原始报告为 `{name}`。", ""])
        if source.get("model"):
            lines.extend([f"参与模型为 `{source['model']}`，推理执行位置记录为 `{source['inference_location']}`。"
                          "本次使用合成工程与测试审批身份。", ""])
        lines.extend(["| 实际检查 | 结果 | 原始记录编号 |", "| --- | --- | --- |"])
        for case in source.get("cases", []):
            key = case["id"]
            lines.append(f"| {CASE_TITLES.get(key, key)} | {LABELS.get(case['status'], case['status'])} | `{key}` |")
        lines.append("")
    lines.extend(["## 验收范围", "", "上述行为结论适用于报告注明的合成工程、数据及操作。"
                  "团队真实审批、正式发布、设备运行和各厂商工程格式需按实际启用范围另验。", ""])
    (directory / "实测结果.md").write_text("\n".join(lines), encoding="utf-8")
    with (directory / "逐项功能.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(["功能组", "公开命令", "用途", "安装版用法", "帮助检查", "业务验收", "直接证据"])
        for asset in report["commands"]:
            help_result = asset["help"]
            proofs = [f"{e['file']}#{e['case']}" for e in asset["behavior_evidence"]]
            writer.writerow([asset["path"][0], " ".join(asset["path"]), asset["description"],
                             help_result.get("usage", ""), LABELS[help_result["status"]],
                             LABELS[asset["behavior_status"]], "、".join(proofs)])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-dir", required=True, type=Path)
    directory = parser.parse_args().evidence_dir.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    if not Path(auto_pm.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise SystemExit("Expected the installed product under this interpreter prefix")
    with tempfile.TemporaryDirectory(prefix="sw008-inventory-") as temporary:
        workspace = Path(temporary) / "synthetic"
        profile = Path(temporary) / "profile"
        workspace.mkdir()
        profile.mkdir()
        original_cwd = Path.cwd()
        try:
            os.chdir(workspace)
            report = compile_inventory(directory, workspace, profile)
        finally:
            os.chdir(original_cwd)
        if any(workspace.iterdir()):
            raise RuntimeError("CLI discovery or help rendering wrote into the fixture project")
    (directory / "asset-inventory.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_readable_reports(directory, report)
    print(json.dumps(report["summary"], ensure_ascii=False))
    return int(report["result"] != "PASS")


if __name__ == "__main__":
    sys.exit(main())
