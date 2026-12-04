"""PLC-HMI 概念映射：HMI 变量表（Delivery 域）

像 HMI 触摸屏的变量表，定义了 QML 画面能访问的所有交付管理相关变量和方法：
- @Slot 方法 = HMI 按钮触发的脚本（文档刷新/报告生成/资产汇总）
- Signal = HMI 变量变化事件（数据变了自动刷新画面）

--- 原始注释 ---
Delivery Bridge (QML)

M4 第 2 批重构：5 个 Slot 改用 dataclasses.asdict() 转换 DTO 为 dict 给 QML。
M5 CHG-116：refreshAssetSummary / getAssetSummary Slot 已接入 WorkspaceView.qml 资产汇总 Card。
"""
import csv
import logging
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import Property, QIODevice, QLockFile, QObject, QSaveFile, Slot

from auto_pm.application.delivery_facade import DeliveryFacade
from auto_pm.domain.vartable.io_points_document import IoPointsDocument
from auto_pm.ui.qml.models.var_table_model import VarTableModel

logger = logging.getLogger(__name__)


class DeliveryBridge(QObject):

    def __init__(self, facade: DeliveryFacade | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._facade = facade

    def set_facade(self, facade: DeliveryFacade | None) -> None:
        self._facade = facade

    @Property(bool, constant=True)
    def hasService(self) -> bool:
        return self._facade is not None

    @Slot(result="QVariant")
    def getProjectReport(self) -> dict[str, Any]:
        if self._facade:
            res = self._facade.get_project_report()
            if res.success and res.payload:
                return asdict(res.payload)
        return {}

    @Slot(result="QVariant")
    def getChangeReport(self) -> dict[str, Any]:
        if self._facade:
            res = self._facade.get_change_report()
            if res.success and res.payload:
                return asdict(res.payload)
        return {}

    @Slot(result="QVariant")
    def getSpecReport(self) -> dict[str, Any]:
        if self._facade:
            res = self._facade.get_spec_report()
            if res.success and res.payload:
                return asdict(res.payload)
            return {"success": False, "message": res.message}
        return {"success": False, "message": "规范报告服务未初始化"}

    @Slot(result="QVariant")
    def getScanReport(self) -> dict[str, Any]:
        if self._facade:
            res = self._facade.get_scan_report()
            if res.success and res.payload:
                return asdict(res.payload)
        return {}

    @Slot(str, bool, result="QVariant")
    def refreshProjectDocs(self, project_id: str, dry_run: bool = False) -> dict[str, Any]:
        if self._facade:
            res = self._facade.refresh_project_docs(project_id, dry_run)
            if res.success and res.payload:
                return asdict(res.payload)
            return {"success": res.success, "message": res.message}
        return {"success": False, "message": "未初始化"}

    @Slot(str, result="QVariant")
    def refreshAssetSummary(self, project_id: str) -> dict[str, Any]:
        # M5 CHG-116: 已接入 WorkspaceView.qml 资产汇总 Card 刷新按钮
        if self._facade:
            res = self._facade.refresh_asset_summary(project_id)
            if res.success and res.payload:
                return asdict(res.payload)
            return {"success": res.success, "message": res.message}
        return {"success": False, "message": "未初始化"}

    @Slot(str, result="QVariant")
    def getAssetSummary(self, project_id: str) -> dict[str, Any]:
        # M5 CHG-116: 已接入 WorkspaceView.qml 资产汇总 Card 展示
        if self._facade:
            res = self._facade.get_asset_summary(project_id)
            if res.success and res.payload:
                return asdict(res.payload)
        return {}

    def _var_table_path(self, project_id: str) -> Path:
        service = self._facade._project_service if self._facade else None
        project = service.get_project(project_id) if service and project_id else None
        if project is None:
            raise ValueError("请选择有效工程")
        root = Path(project.path).resolve(strict=True)
        path = (root / "02_PLC程序" / "工程资产" / "io_points.csv").resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("变量表路径不属于当前工程")
        return path

    @Slot(str, QObject, result=bool)
    def loadVarTable(self, project_id: str, var_model: VarTableModel) -> bool:
        var_model.leave_document()
        try:
            path = self._var_table_path(project_id)
            if var_model.restore_edits(project_id, path):
                return True
            document = IoPointsDocument.parse(project_id, path, path.read_bytes())
            var_model.bind_document(document)
            return True
        except (OSError, ValueError, RuntimeError, csv.Error) as exc:
            var_model.set_file_message(f"未载入工程变量表：{exc}")
            return False

    @Slot(str, QObject, result=bool)
    def saveVarTable(self, project_id: str, var_model: VarTableModel) -> bool:
        document = var_model.document
        lock = None
        try:
            path = self._var_table_path(project_id)
            if not document or (project_id, path) != (document.project_id, document.path):
                raise ValueError("请先载入当前工程的变量表")
            lock = QLockFile(str(path) + ".lock")
            if not lock.tryLock(0):
                raise ValueError("变量表正在由另一窗口保存")
            if path.read_bytes() != document.original:
                raise ValueError("工程文件已被修改，请核对并重新载入")
            content = document.edited_bytes(var_model.getEntries())
            if content != document.original:
                replacement = IoPointsDocument.parse(project_id, path, content)
                target = QSaveFile(str(path))
                target.setDirectWriteFallback(False)
                if not target.open(QIODevice.OpenModeFlag.WriteOnly) or target.write(content) != len(content):
                    raise OSError(target.errorString())
                if self._var_table_path(project_id) != path or path.read_bytes() != document.original:
                    target.cancelWriting()
                    raise ValueError("工程文件已被修改，请核对并重新载入")
                if not target.commit():
                    raise OSError(target.errorString())
                document = replacement
            var_model.saved_document(document)
            return True
        except (OSError, ValueError, RuntimeError, csv.Error) as exc:
            var_model.set_file_message(f"变量表未保存：{exc}")
            return False
        finally:
            if lock is not None and lock.isLocked():
                lock.unlock()

    @Slot(str, result=list)
    def listProjectDocs(self, project_id: str) -> list[dict[str, Any]]:
        if not self._facade or not self._facade.has_project_service or self._facade._project_service is None:
            return []
        proj = self._facade._project_service.get_project(project_id)
        if proj is None:
            return []

        import os
        from datetime import datetime

        docs = []
        # Walk project directory for markdown files
        for root_dir, _, files in os.walk(proj.path):
            for file in files:
                if file.endswith(".md"):
                    abs_path = os.path.join(root_dir, file)
                    rel_path = os.path.relpath(abs_path, proj.path).replace("\\", "/")
                    try:
                        stat = os.stat(abs_path)
                        size_kb = round(stat.st_size / 1024, 1)
                        mtime = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
                    except OSError:
                        size_kb = 0.0
                        mtime = "—"

                    # Determine category: pm, tech, spec, log, other
                    category = "other"
                    name_lower = rel_path.lower()
                    if name_lower.startswith("00_") or "变更管理" in rel_path or "chg-" in name_lower:
                        category = "pm"
                    elif name_lower.startswith("01_") or name_lower.startswith("02_") or "设计" in rel_path or "prd" in name_lower:
                        category = "tech"
                    elif ".trae/specs" in name_lower or "spec" in name_lower or "rules" in name_lower or "guideline" in name_lower:
                        category = "spec"
                    elif "pm_session" in name_lower:
                        category = "log"

                    docs.append({
                        "name": rel_path,
                        "path": abs_path.replace("\\", "/"),
                        "size_kb": size_kb,
                        "last_modified": mtime,
                        "category": category
                    })
        # Sort documents by name
        docs.sort(key=lambda d: str(d["name"]))
        return docs


    @Slot(str, result=str)
    def renderMarkdown(self, file_path: str) -> str:
        import os

        import markdown

        if not os.path.isfile(file_path):
            return "<p style='color: red;'>文件不存在</p>"

        try:
            with open(file_path, encoding="utf-8") as f:
                content = f.read()
            # Convert markdown to html
            html = markdown.markdown(content, extensions=['extra', 'codehilite', 'toc'])
            # Wrap with basic CSS to look nice in QML Text (rich text)
            styled_html = f"""
            <html>
            <head>
            <style>
                body {{ font-family: sans-serif; color: #E0E0E0; line-height: 1.6; font-size: 14px; }}
                h1 {{ color: #ffffff; font-size: 20px; border-bottom: 1px solid #444; padding-bottom: 8px; }}
                h2 {{ color: #ffffff; font-size: 18px; border-bottom: 1px solid #333; padding-bottom: 4px; }}
                h3 {{ color: #ffffff; font-size: 16px; }}
                code {{ background-color: #2D2D2D; padding: 2px 4px; border-radius: 4px; font-family: monospace; color: #FF8A80; }}
                pre {{ background-color: #2D2D2D; padding: 12px; border-radius: 6px; overflow-x: auto; }}
                pre code {{ background-color: transparent; padding: 0; color: #E0E0E0; }}
                a {{ color: #40C4FF; text-decoration: none; }}
                table {{ border-collapse: collapse; width: 100%; margin-bottom: 16px; }}
                th, td {{ border: 1px solid #444; padding: 8px; text-align: left; }}
                th {{ background-color: #333; color: #fff; }}
                blockquote {{ border-left: 4px solid #00E5FF; padding-left: 12px; color: #B0BEC5; margin-left: 0; }}
            </style>
            </head>
            <body>
            {html}
            </body>
            </html>
            """
            return styled_html
        except Exception as e:
            logger.warning("parseMarkdown failed: %s", e, exc_info=True)
            return f"<p style='color: red;'>解析 Markdown 失败: {str(e)}</p>"

    @Slot(str, result="QVariantList")
    def parseMarkdownToBlocks(self, file_path: str) -> list[dict[str, Any]]:
        import os

        from auto_pm.utils.markdown_parser import parse_markdown_to_blocks

        if not os.path.isfile(file_path):
            return [{"type": "paragraph", "html": "<p style='color: red;'>文件不存在</p>"}]

        try:
            with open(file_path, encoding="utf-8") as f:
                content = f.read()
            return cast(list[dict[str, Any]], parse_markdown_to_blocks(content))
        except Exception as e:
            logger.warning("parseMarkdownToBlocks failed: %s", e, exc_info=True)
            return [{"type": "paragraph", "html": f"<p style='color: red;'>解析 Markdown 失败: {str(e)}</p>"}]

    @Slot(str, str, result="QVariantMap")
    def exportDocToPdf(self, file_path: str, save_path: str) -> dict[str, Any]:
        import os

        import markdown
        from PySide6.QtGui import QTextDocument

        if not os.path.isfile(file_path):
            return {"success": False, "message": "源 Markdown 文件不存在"}

        try:
            with open(file_path, encoding="utf-8") as f:
                md_content = f.read()

            html_body = markdown.markdown(
                md_content,
                extensions=["extra", "tables", "fenced_code", "toc", "nl2br"],
            )

            # A4 基础排版与打印优化样式
            styled_html = f"""
            <!DOCTYPE html>
            <html>
            <head>
            <meta charset="utf-8">
            <style>
                @page {{
                    size: A4;
                    margin: 20mm;
                }}
                body {{
                    font-family: 'Segoe UI', 'Microsoft YaHei', sans-serif;
                    color: #1a1a1a;
                    line-height: 1.6;
                    font-size: 11pt;
                }}
                h1 {{ font-size: 18pt; color: #0f172a; border-bottom: 2px solid #00E5FF; padding-bottom: 6px; margin-top: 20px; }}
                h2 {{ font-size: 14pt; color: #1e293b; border-bottom: 1px solid #cbd5e1; padding-bottom: 4px; margin-top: 16px; }}
                h3 {{ font-size: 12pt; color: #334155; margin-top: 12px; }}
                table {{ border-collapse: collapse; width: 100%; margin: 12px 0; }}
                th, td {{ border: 1px solid #cbd5e1; padding: 6px 10px; text-align: left; }}
                th {{ background-color: #f1f5f9; font-weight: bold; }}
                pre, code {{ font-family: 'Consolas', monospace; background-color: #f8fafc; font-size: 9.5pt; }}
                pre {{ padding: 8px; border: 1px solid #e2e8f0; border-radius: 4px; }}
                blockquote {{ border-left: 4px solid #00E5FF; padding-left: 10px; margin-left: 0; color: #64748b; }}
            </style>
            </head>
            <body>
            {html_body}
            </body>
            </html>
            """

            doc = QTextDocument()
            doc.setHtml(styled_html)

            # 确保保存的文件夹目录存在
            dir_name = os.path.dirname(save_path)
            if dir_name and not os.path.exists(dir_name):
                os.makedirs(dir_name, exist_ok=True)

            from PySide6.QtPrintSupport import QPrinter
            printer = QPrinter()
            printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            printer.setOutputFileName(save_path)
            doc.print_(printer)

            return {"success": True, "message": f"成功导出 PDF 至 {save_path}"}
        except Exception as e:
            logger.warning("exportDocToPdf failed: %s", e, exc_info=True)
            return {"success": False, "message": f"导出 PDF 失败: {str(e)}"}
