"""PLC-HMI 概念映射：SFB 库函数（模板引擎（Copier 模板管理/项目模板应用））

像 PLC 的 SFB/SFC 系统函数，被 FB 功能块（application/*_facade.py）调用，
不直接暴露给 HMI 画面。

--- 原始注释 ---

Copier 模板调度 Service

封装 copier 的 copy/update API，提供项目初始化和模板增量更新能力。
模板存放在项目根目录的 templates/ 下。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class TemplateUpdateUnavailableError(RuntimeError):
    """copier 增量更新跑不起来（答案文件没记模板来源和版本，或模板不是独立 Git 仓库）；消息是给人看的中文。"""


class TemplateService:
    """Copier 模板调度 Service"""

    def __init__(
        self,
        templates_dir: str,
        *,
        extra_dirs: Sequence[str | Path] = (),
    ) -> None:
        """初始化

        Args:
            templates_dir: 主模板根目录（含 plc-standard/ 等子目录）
            extra_dirs: 额外回退模板目录（例如内置起步模板目录）
        """
        self.templates_dir = os.path.abspath(templates_dir)
        ordered: list[str] = [self.templates_dir]
        seen: set[str] = {os.path.normcase(os.path.realpath(self.templates_dir))}
        for item in extra_dirs:
            candidate = os.path.abspath(str(item))
            key = os.path.normcase(os.path.realpath(candidate))
            if key not in seen:
                seen.add(key)
                ordered.append(candidate)
        self.search_dirs: tuple[str, ...] = tuple(ordered)

    # ── 模板列表 ──────────────────────────────────────────

    @staticmethod
    def _valid_template_dir(directory: str, name: str) -> str | None:
        """校验模板目录及 copier.yml 均非符号链接且解析后仍位于该模板库目录内。"""
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            return None
        entry_path = os.path.join(directory, name)
        manifest = os.path.join(entry_path, "copier.yml")
        if (
            os.path.islink(entry_path)
            or not os.path.isdir(entry_path)
            or os.path.islink(manifest)
            or not os.path.isfile(manifest)
        ):
            return None
        try:
            root_resolved = Path(directory).resolve()
            entry_resolved = Path(entry_path).resolve()
            manifest_resolved = Path(manifest).resolve()
            entry_resolved.relative_to(root_resolved)
            manifest_resolved.relative_to(entry_resolved)
        except (OSError, RuntimeError, ValueError):
            return None
        return entry_path

    def list_template_entries(self) -> list[tuple[str, str]]:
        """按搜索目录优先级列出可用模板 ``(name, template_path)``。"""
        found: dict[str, str] = {}
        for directory in self.search_dirs:
            if not os.path.isdir(directory):
                continue
            try:
                entries = sorted(os.listdir(directory))
            except OSError as e:
                log.warning("扫描模板目录失败: %s (%s)", directory, e)
                continue
            for entry in entries:
                if entry in found:
                    continue
                entry_path = self._valid_template_dir(directory, entry)
                if entry_path is not None:
                    found[entry] = entry_path
        return sorted(found.items(), key=lambda pair: pair[0])

    def list_templates(self) -> list[str]:
        """列出所有可用模板

        Returns:
            模板名称列表（search_dirs 下的子目录名，含 copier.yml 的）
        """
        return [name for name, _ in self.list_template_entries()]

    def get_template_path(self, template_name: str) -> str:
        """获取模板路径

        Args:
            template_name: 模板名称，如 plc-standard

        Returns:
            模板绝对路径

        Raises:
            FileNotFoundError: 模板不存在
        """
        for directory in self.search_dirs:
            template_path = self._valid_template_dir(directory, template_name)
            if template_path is not None:
                return template_path
        raise FileNotFoundError(
            f"模板不存在: {template_name} (已搜索路径: {', '.join(self.search_dirs)})"
        )

    # ── 项目初始化 ────────────────────────────────────────

    def copy_template(
        self,
        template_name: str,
        dest_path: str,
        data: dict[str, Any],
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """使用 Copier 模板生成项目

        Args:
            template_name: 模板名称，如 plc-standard
            dest_path: 目标路径（项目目录）
            data: 模板变量，如 {"project_id": "DJ-2099-901", "project_name": "示例设备"}
            overwrite: 是否覆盖已存在的目标

        Returns:
            Copier copy 操作结果

        Raises:
            FileNotFoundError: 模板不存在
            FileExistsError: 目标已存在且 overwrite=False
        """
        # 延迟导入 copier，避免未安装时影响其他功能
        import copier

        template_path = self.get_template_path(template_name)

        if os.path.exists(dest_path) and not overwrite:
            raise FileExistsError(f"目标路径已存在: {dest_path}（使用 overwrite=True 覆盖）")

        log.info(
            "Copier copy: template=%s, dest=%s, data=%s",
            template_name,
            dest_path,
            {k: v for k, v in data.items() if k != "description"},
        )

        from auto_pm.infrastructure import native_registry

        root = Path(dest_path).absolute()
        birth = native_registry.reserve_creation(root, Path(template_path), overwrite=overwrite)
        copier.run_copy(
            src_path=template_path,
            dst_path=dest_path,
            data=data,
            defaults=True,
            overwrite=overwrite,
            unsafe=True,
        )

        result: dict[str, Any] = {"dest_path": dest_path, "template": template_name, "data": data}
        if birth is not None:
            native_registry.finish_creation(root, birth)
            result["personal_birth_recorded"] = True
        log.info("项目生成完成: %s", dest_path)
        return result

    # ── 模板更新 ──────────────────────────────────────────

    def update_template(
        self,
        project_path: str,
        overwrite: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """对已有项目执行 Copier 模板增量更新

        Args:
            project_path: 项目目录（需含 .copier-answers.yml）
            overwrite: 是否覆盖冲突文件
            dry_run: 仅预览不实际执行更新，返回模板信息

        Returns:
            Copier update 操作结果；dry_run=True 时返回预览信息

        Raises:
            FileNotFoundError: 项目缺少 .copier-answers.yml
            TemplateUpdateUnavailableError: copier 增量更新跑不起来（D-376），项目文件不动
        """
        answers_path = os.path.join(project_path, ".copier-answers.yml")
        if not os.path.isfile(answers_path):
            raise FileNotFoundError(
                f"项目缺少 .copier-answers.yml，无法更新: {project_path}"
            )

        # 预览模式：仅读取模板信息，不实际执行更新
        if dry_run:
            info = self._read_template_info(project_path)
            log.info("Copier update 预览: project=%s, template=%s", project_path, info.get("template"))
            return {"project_path": project_path, "updated": False, "dry_run": True, "info": info}

        answers = self._read_answers(project_path)
        blocker = self._update_blocker(answers)
        if not blocker and not overwrite:
            blocker = (
                "copier 做增量更新必须允许改已有文件（template update 要带 --overwrite，冲突处会留冲突标记）；"
                "这次没带，项目文件一个没动（D-376）"
            )
        if blocker:
            raise TemplateUpdateUnavailableError(blocker)

        import copier

        log.info("Copier update: project=%s, overwrite=%s", project_path, overwrite)

        # `when: false` 的题（工位清单、业务线、PLC 品牌型号等）copier 更新时不读旧答案、会退回默认值，
        # 所以把答案文件里记着的全部读回来显式传（TD-SW008-525/D-260 只读回了工位清单；TD-SW008-608/D-343 补全）。
        data = self._kept_answers(answers)

        # Copier rereads the project's answers, not the template library preference.
        if self._read_answers(project_path) != answers:
            raise TemplateUpdateUnavailableError("模板更新前原答案已变动，已停止更新。")
        copier.run_update(
            dst_path=project_path,
            data=data,
            defaults=True,
            overwrite=overwrite,
            unsafe=True,
        )

        log.info("模板更新完成: %s", project_path)
        return {"project_path": project_path, "updated": True}

    def _template_dir(self, answers: dict[str, Any]) -> str:
        """更新只认原记录中的本地绝对路径，不使用新建项目的同名模板搜索。"""
        src = answers.get("_src_path")
        if not isinstance(src, str) or not os.path.isabs(src):
            return ""
        path = Path(src)
        if not path.name or ".." in path.parts:
            return ""
        return self._valid_template_dir(str(path.parent), path.name) or ""

    def _update_blocker(self, answers: dict[str, Any]) -> str:
        """copier 增量更新跑不起来的原因（中文）；跑得起来返回空串（D-376，TD-SW008-641）。

        copier 只能对“答案文件记着模板来源和版本、模板本身是独立 Git 仓库”的项目做增量更新。
        这里先查清楚再说真话，不让 copier 抛英文报错；只读，不写任何文件。
        """

        src = answers.get("_src_path")
        revision = answers.get("_commit")
        if not src or not isinstance(revision, str) or not revision.strip():
            return (
                "这个项目的 .copier-answers.yml 没记模板来源和版本（_src_path、_commit），"
                "copier 不知道从哪个版本的模板增量更新，模板更新做不了；项目文件一个没动（D-376）"
            )
        template = self._template_dir(answers)
        if not template:
            return "未能核实答案文件记录的本地原模板，已停止更新，项目文件未改动。"
        if not self._is_git_repo_root(template):
            return (
                f"模板目录 {template} 不是独立的 Git 仓库，copier 只能从 Git 仓库里的模板做增量更新；"
                "驾驶舱自带的模板都放在工作区仓库里面，所以现在模板更新做不了；项目文件一个没动（D-376）"
            )
        if not self._has_revision(template, revision):
            return "原模板仓库无法核实记录的版本，已停止更新，项目文件未改动。"
        return ""

    @staticmethod
    def _has_revision(template: str, revision: str) -> bool:
        import subprocess

        try:
            result = subprocess.run(
                ["git", "-C", template, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"],
                capture_output=True, check=False, timeout=30, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    @staticmethod
    def _is_git_repo_root(path: str) -> bool:
        """``path`` 本身是不是一个 Git 仓库的根（copier 判“模板能不能增量更新”用的同一条标准）；读不出算不是。"""

        import subprocess

        try:
            done = subprocess.run(
                ["git", "-C", path, "rev-parse", "--show-toplevel"],
                capture_output=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if done.returncode != 0:
            return False
        try:
            top = done.stdout.decode("utf-8").strip()
        except UnicodeDecodeError:
            return False
        return os.path.normcase(os.path.realpath(top)) == os.path.normcase(os.path.realpath(path))

    def _kept_answers(self, answers: dict[str, Any]) -> dict[str, Any]:
        """答案文件里记着的、模板里是 `when: false` 的题：原样读回来交给 copier（TD-SW008-608，D-343）。

        记成空（None）、空列表的不传，让模板默认值照旧；`type: str`（或没写 type）的题按字符串传，
        免得型号 1500 这类答案被 YAML 读成数字。原模板读不出时停止更新，避免用默认值替换旧答案。
        """

        import yaml

        template = self._template_dir(answers)
        if not template:
            raise TemplateUpdateUnavailableError("未能核实原模板，已停止更新。")
        try:
            with open(os.path.join(template, "copier.yml"), encoding="utf-8") as f:
                questions = yaml.safe_load(f)
        except (OSError, UnicodeError, yaml.YAMLError) as e:
            raise TemplateUpdateUnavailableError("无法读取原模板配置，已停止更新。") from e
        if not isinstance(questions, dict):
            raise TemplateUpdateUnavailableError("原模板配置无效，已停止更新。")
        data: dict[str, Any] = {}
        for key, spec in questions.items():
            if key.startswith("_") or not isinstance(spec, dict) or spec.get("when") is not False:
                continue
            if key not in answers:
                continue
            value = answers[key]
            if value is None or (isinstance(value, (list, dict)) and not value):
                continue
            kind = spec.get("type", "str")
            data[key] = str(value) if kind == "str" and not isinstance(value, str) else value
        return data

    @staticmethod
    def _read_answers(project_path: str) -> dict[str, Any]:
        """读 .copier-answers.yml；读不了或不是映射时返回空字典。"""
        import yaml

        answers_path = os.path.join(project_path, ".copier-answers.yml")
        try:
            with open(answers_path, encoding="utf-8") as f:
                answers = yaml.safe_load(f)
        except (OSError, UnicodeError, yaml.YAMLError) as e:
            log.warning("读取 .copier-answers.yml 失败: %s: %s", project_path, e)
            return {}
        return answers if isinstance(answers, dict) else {}

    def _read_template_info(self, project_path: str) -> dict[str, Any]:
        """从 .copier-answers.yml 读取模板信息（名称/版本/上次更新时间）"""
        import yaml

        answers_path = os.path.join(project_path, ".copier-answers.yml")
        info: dict[str, Any] = {
            "template": "",
            "commit": "",
            "last_updated": "",
        }
        try:
            with open(answers_path, encoding="utf-8") as f:
                answers = yaml.safe_load(f) or {}
        except (OSError, UnicodeError, yaml.YAMLError) as e:
            log.warning("读取 .copier-answers.yml 失败: %s: %s", project_path, e)
            return info

        src_path = answers.get("_src_path", "")
        # 从 _src_path 提取模板名（如 templates/plc-standard → plc-standard）
        info["template"] = os.path.basename(src_path) if src_path else ""
        info["commit"] = str(answers.get("_commit", ""))
        try:
            mtime = os.path.getmtime(answers_path)
            from datetime import datetime

            info["last_updated"] = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
        except OSError:
            info["last_updated"] = ""
        return info


def resolve_template_service(bundled_dir: str | Path | None = None) -> TemplateService:
    """Build TemplateService prioritizing any configured external template library."""
    from auto_pm.application.core.template_library import resolve_template_dirs

    dirs = resolve_template_dirs(bundled_dir)
    return TemplateService(str(dirs[0]), extra_dirs=dirs[1:])
