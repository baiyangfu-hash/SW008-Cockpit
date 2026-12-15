"""Separated external Copier template library preference, validation, and resolution."""

from __future__ import annotations

import os
from pathlib import Path

from auto_pm.application.core.paths import (
    get_config_file_path,
    installed_templates_dir,
    write_user_preference,
)
from auto_pm.application.core.personal_project import REGISTRY

TEMPLATE_LIBRARY_ENV = "AUTO_PM_TEMPLATES_DIR"


class TemplateLibraryError(ValueError):
    """Raised when an external template library preference or directory cannot be used safely."""


def _preference_path() -> Path:
    return Path(get_config_file_path()).with_name("template-library.txt")


def _validate_library_dir(candidate: Path) -> Path:
    raw = str(candidate)
    if not raw.strip() or "\x00" in raw:
        raise TemplateLibraryError("模板库路径不能为空或包含非法空字符。")
    if os.path.lexists(candidate) and candidate.is_symlink():
        raise TemplateLibraryError(f"模板库路径不能是符号链接：{candidate}")
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise TemplateLibraryError(f"无法解析模板库路径 {candidate}：{exc}") from exc
    if not resolved.is_dir():
        raise TemplateLibraryError(f"模板库目录不存在或不是目录：{resolved}")

    # 模板库与真实项目/整座工作空间严格分仓：禁止把含 workspace_registry.json 的整仓直接当模板库。
    if os.path.lexists(resolved / REGISTRY):
        raise TemplateLibraryError(
            "不能把包含真实工程登记表的整座工作空间直接绑定为模板库；请指向单独分仓的 templates 目录。"
        )

    try:
        entries = list(resolved.iterdir())
    except OSError as exc:
        raise TemplateLibraryError(f"无法读取模板库目录 {resolved}：{exc}") from exc

    for entry in entries:
        if entry.is_symlink():
            raise TemplateLibraryError(
                f"模板库目录包含符号链接 {entry.name}，已拒绝绑定：{resolved}"
            )
        manifest = entry / "copier.yml"
        if entry.is_dir() and os.path.lexists(manifest) and manifest.is_symlink():
            raise TemplateLibraryError(
                f"模板 {entry.name} 的 copier.yml 是符号链接，已拒绝绑定：{resolved}"
            )

    has_template = any(
        entry.is_dir()
        and (entry / "copier.yml").is_file()
        for entry in entries
    )
    if not has_template:
        raise TemplateLibraryError(
            f"所选目录 {resolved} 中未发现任何含 copier.yml 的模板子目录。"
        )
    return resolved


def bind_template_library(directory: str | Path) -> Path:
    """Validate and persist an external read-only template library directory in user config."""
    resolved = _validate_library_dir(Path(directory))
    write_user_preference(_preference_path(), str(resolved))
    return resolved


def clear_template_library() -> None:
    """Remove any configured external template library preference."""
    _preference_path().unlink(missing_ok=True)


def configured_template_library() -> Path | None:
    """Return the validated external template library path from env or user preference, or None."""
    env_val = os.environ.get(TEMPLATE_LIBRARY_ENV, "").strip()
    if env_val:
        return _validate_library_dir(Path(env_val))

    pref = _preference_path()
    try:
        raw = pref.read_bytes().decode("utf-8").strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise TemplateLibraryError(f"模板库偏好文件无法读取 {pref}：{exc}") from exc
    if not raw:
        return None
    return _validate_library_dir(Path(raw))


def resolve_template_dirs(bundled_dir: str | Path | None = None) -> tuple[Path, ...]:
    """Return template search roots in priority order: external library first, bundled second."""
    bundled = (
        Path(bundled_dir).resolve()
        if bundled_dir is not None
        else installed_templates_dir().resolve()
    )
    external = configured_template_library()
    if external is not None and external != bundled:
        return (external, bundled)
    return (bundled,)


__all__ = [
    "TEMPLATE_LIBRARY_ENV",
    "TemplateLibraryError",
    "bind_template_library",
    "clear_template_library",
    "configured_template_library",
    "resolve_template_dirs",
]
