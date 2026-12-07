"""PLC-HMI 概念映射：SFB 库函数（应用上下文（全局状态管理/工作空间信息））

像 PLC 的 SFB/SFC 系统函数，被 FB 功能块（application/*_facade.py）调用，
不直接暴露给 HMI 画面。

--- 原始注释 ---

应用上下文 - 持有 CLI 命令所需的全局对象"""

from __future__ import annotations

from auto_pm import __app_name__
from auto_pm.application.core.paths import WorkspacePaths, installed_templates_dir
from auto_pm.infrastructure.config.app_config import AutoPmConfig
from auto_pm.infrastructure.logging.logging import PACKAGE_LOGGER_NAME, setup_logger


class AppContext:
    """Holds all the objects needed by commands"""

    def __init__(self, workspace_root: str = "", control_root: str = "") -> None:
        self.paths = WorkspacePaths.resolve(workspace_root, control_root)
        self.app_config = AutoPmConfig(app_name=__app_name__)
        # 挂在包日志器 auto_pm 上：各模块 getLogger(__name__) 都是它的子节点，日志才进得了 auto-pm.log。
        # 控制台只打 WARNING 以上、且只在根日志器没有 handler 时打，和修复前 Python 兜底输出的条件完全一致，
        # 命令行输出不多一行也不少一行；文件按配置级别全记。
        self.logger = setup_logger(
            log_level=self.app_config.log_level,
            app_name=PACKAGE_LOGGER_NAME,
            console_level="WARNING",
            console_as_last_resort=True,
        )

    @property
    def workspace_root(self) -> str:
        return str(self.paths.workspace_root)

    @property
    def control_root(self) -> str:
        return str(self.paths.control_root)

    @property
    def templates_dir(self) -> str:
        return str(installed_templates_dir())
