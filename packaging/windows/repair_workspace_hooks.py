"""Folder picker for repairing an existing managed workspace's Git hooks."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox


def repair_existing(root: Path) -> tuple[bool, str]:
    bundle = Path(__file__).resolve().parent
    result = subprocess.run(
        [bundle / "runtime/python.exe", "-I", "-B", "-X", "utf8", bundle / "trial_cli.py",
         "-w", root, "git-hook", "install", "--repair-existing"],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
        errors="replace", timeout=90, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.returncode == 0, result.stdout.strip()


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    title = "修复原工程 Git 钩子"
    app.setApplicationName(title)
    selected = QFileDialog.getExistingDirectory(None, title + " · 选择原工作区目录", os.fspath(Path.home()))
    if not selected:
        return 0
    root = Path(selected)
    try:
        passed, message = repair_existing(root)
    except (OSError, subprocess.SubprocessError) as error:
        passed, message = False, f"无法运行本版本的修复工具。请确认已完整解压。\n{error}"
    show = QMessageBox.information if passed else QMessageBox.warning
    show(None, title, f"所选工作区：{root}\n\n{message}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
