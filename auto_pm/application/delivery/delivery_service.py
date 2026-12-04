"""交付物核心服务

编排交付物的构建、打包、状态查询流程。
协调 ArchiveManager 和 Verifier，提供统一的业务接口。
"""

from __future__ import annotations

import filecmp
import re
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from auto_pm.application.delivery.archive_manager import ArchiveManager
from auto_pm.application.delivery.constants import (
    DEFAULT_PRODUCT_NAME,
    DIR_DELIVERY,
    DIR_EXECUTABLE,
    DIR_PACKAGE,
    DIR_RELEASE_NOTES,
    MB,
    PACKAGE_NAME_TEMPLATE,
)
from auto_pm.application.delivery.payload import (
    BUILD_OUTPUTS,
    ROOT_DOCUMENTS,
    check_component,
    check_local,
    package_files,
    staged_tree,
)
from auto_pm.application.delivery.verifier import DeliveryVerifier


class DeliveryService:
    """交付物服务 — 编排 build/package/status 流程"""

    def __init__(self, project_root: str | Path) -> None:
        self._project_root = Path(project_root)
        self._delivery_dir = self._project_root / DIR_DELIVERY
        self._package_dir = self._project_root / DIR_PACKAGE
        self._archive = ArchiveManager(project_root)
        self._verifier = DeliveryVerifier()

    # ── 构建交付物 ──────────────────────────────────────

    def build(
        self,
        version: str,
        skip_pyinstaller: bool = False,
        auto_package: bool = False,
        dist_dir: str | Path | None = None,
        product_name: str = DEFAULT_PRODUCT_NAME,
        summary: str = "",
    ) -> dict[str, Any]:
        """构建交付物。

        流程:
          1. [可选] 执行 PyInstaller 编译
          2. 归档旧版到 archive/
          3. 复制新 exe + _internal → 06_交付物/01_可执行文件/
          4. 复制发布文档
          5. 执行 D-checks 校验
          6. [可选] 自动调用 package

        Args:
            version: 目标版本号（如 V1.0.1）
            skip_pyinstaller: 跳过 PyInstaller 编译
            auto_package: 构建后自动打包
            dist_dir: PyInstaller 输出目录（默认 dist/{product_name}）
            product_name: 产品名称
            summary: 变更摘要

        Returns:
            dict: {"success": bool, "message": str, "archive_path": str|None, "package_result": dict|None}
        """
        result: dict[str, Any] = {
            "success": False,
            "message": "",
            "archive_path": None,
            "package_result": None,
        }

        # Step 1: 编译检查
        if not skip_pyinstaller:
            result["message"] = "PyInstaller 编译需在外部执行（使用 --skip-pyinstaller 跳过）"
            result["success"] = False
            return result

        try:
            check_component(product_name)
            check_component(version)
            dist_path = Path(dist_dir) if dist_dir is not None else self._project_root / "dist" / product_name
            if not check_local(dist_path).is_dir():
                raise ValueError(f"编译输出目录不存在: {dist_path}")
            if self._delivery_dir.resolve().is_relative_to(dist_path.resolve()):
                raise ValueError("编译输入不能包含交付输出目录")
            with self._archive.mutation_lock(), TemporaryDirectory(dir=self._delivery_dir) as temp:
                staging = Path(temp)
                executable = staging / DIR_EXECUTABLE
                for source in staged_tree(dist_path):
                    target = executable / source.relative_to(dist_path)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                if not any(executable.rglob("*.exe")):
                    raise ValueError(f"未找到 exe 文件: {dist_path}")
                check_local(self._project_root / DIR_RELEASE_NOTES)
                (staging / DIR_RELEASE_NOTES).mkdir()
                for relative in [*(Path(name) for name in ROOT_DOCUMENTS),
                                 Path(DIR_RELEASE_NOTES) / f"{version}_更新说明.md",
                                 Path(DIR_RELEASE_NOTES) / f"01_交付清单_DEL-{version}.md"]:
                    source = check_local(self._project_root / relative)
                    if source.is_file():
                        shutil.copy2(source, staging / relative)
                report = self._verifier.verify_delivery_dir(staging)
                if not report.is_approved:
                    raise ValueError(f"交付物校验失败:\n{report.summary()}")

                # Archive only after validating the new payload. Unknown user files keep their place.
                previous = self._archive.archive_delivery(
                    self._archive.get_current_version() or "unknown", version, summary,
                )
                installed = []
                try:
                    for name in BUILD_OUTPUTS:
                        if (staging / name).exists():
                            (staging / name).replace(self._delivery_dir / name)
                            installed.append(name)
                except OSError:
                    for name in installed:
                        (self._delivery_dir / name).replace(staging / name)
                    if previous:
                        for name in BUILD_OUTPUTS:
                            if (previous / name).exists():
                                (previous / name).replace(self._delivery_dir / name)
                    raise
                result["archive_path"] = str(previous) if previous else None
                if auto_package:
                    pkg = self._package_locked(version, product_name, summary, ())
                    result["package_result"] = pkg
                    if not pkg["success"]:
                        result["message"] = pkg["message"]
                        return result
        except (OSError, ValueError) as error:
            result["message"] = str(error)
            return result
        result["success"] = True
        result["message"] = f"交付物构建完成: {version}"
        return result

    # ── 打包 ZIP ────────────────────────────────────────

    def package(
        self, version: str, product_name: str = DEFAULT_PRODUCT_NAME,
        verify_only: bool = False, summary: str = "", include_files: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Verify or package the selected staged payload. Input and output share a parent only."""
        result = {"success": False, "zip_path": None, "file_count": 0, "size_mb": 0.0, "report": ""}
        try:
            check_component(version)
            check_component(product_name)
            if not check_local(self._delivery_dir).is_dir():
                raise ValueError("06_交付物/ 目录不存在，请先执行 delivery build")
            if verify_only:
                name = re.compile(
                    rf"{re.escape(product_name)}_V{re.escape(version)}_[0-9]{{8}}\.zip", re.IGNORECASE,
                )
                matching = [p for p in self._archive.package_paths() if name.fullmatch(p.name)]
                if not matching:
                    raise ValueError(f"ZIP 不存在: {product_name} V{version}")
                path = matching[-1]  # YYYYMMDD in the filename
                report = self._verifier.verify_zip(path)
                result.update(success=report.is_approved, zip_path=str(path), report=report.summary(),
                              size_mb=round(path.stat().st_size / MB, 2))
                return result
            with self._archive.mutation_lock():
                return self._package_locked(version, product_name, summary, include_files)
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            result["message"] = f"打包失败: {error}"
            return result

    def _package_locked(
        self, version: str, product_name: str, summary: str, include_files: tuple[str, ...],
    ) -> dict[str, Any]:
        name = PACKAGE_NAME_TEMPLATE.format(
            product_name=product_name, version=version, date=datetime.now().strftime("%Y%m%d"),
        )
        destination = check_local(self._package_dir / name)
        files = package_files(self._delivery_dir, version, include_files)
        with TemporaryDirectory(dir=self._package_dir) as temp:
            prepared = Path(temp) / name
            with zipfile.ZipFile(prepared, "w", zipfile.ZIP_DEFLATED) as output:
                for path in files:
                    output.write(path, path.relative_to(self._delivery_dir).as_posix())
            report = self._verifier.verify_zip(prepared)
            result = dict(success=report.is_approved, zip_path=None, file_count=len(files),
                          size_mb=round(prepared.stat().st_size / MB, 2), report=report.summary())
            if not report.is_approved:
                result["message"] = "交付包验证未通过，未发布 ZIP"
                return result

            previous = [p for p in self._archive.package_paths()
                        if p != destination and p.name.rsplit("_V", 1)[0] == product_name]
            if destination.exists() and not filecmp.cmp(prepared, destination, shallow=False):
                self._archive.archive_package(version, version, summary, package_path=destination, retain_source=True)
            prepared.replace(destination)
            for old in previous:
                old_version = old.stem.rsplit("_V", 1)[1].rsplit("_", 1)[0]
                self._archive.archive_package(old_version, version, summary, package_path=old)

        result.update(zip_path=str(destination), message="打包完成")
        return result

    # ── 状态查询 ────────────────────────────────────────

    def status(self) -> dict[str, Any]:
        """获取当前交付物状态。

        Returns:
            dict: 包含 delivery_info, package_info, archive_info
        """
        delivery_info = self._archive.get_delivery_info()
        package_info = self._archive.get_package_info()
        archives = self._archive.list_archives("delivery")
        package_archives = self._archive.list_archives("package")

        return {
            "delivery": delivery_info,
            "package": package_info,
            "delivery_archives": archives,
            "package_archives": package_archives,
            "archive_count": len(archives),
            "package_archive_count": len(package_archives),
        }
