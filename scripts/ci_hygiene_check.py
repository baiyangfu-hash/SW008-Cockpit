"""Zero-dependency repository hygiene, encoding, and release-notes parity gate.

Designed to run under ``python -I -S`` (standard library only, no site-packages):
1. Enforces valid UTF-8 and forbids any new UTF-8 BOM outside a frozen legacy allowlist.
2. Enforces public repository hygiene (no real local user paths, no secret token literals,
   no tracked root temporary litter).
3. Verifies ``pyproject.toml`` version matches ``docs/release-notes/v<version>.md`` and its
   three mandatory release-promotion sections (``本版改动``, ``账本格式``, ``回退范围``).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

TEXT_SUFFIXES = frozenset({".py", ".yml", ".yaml", ".json", ".qml", ".md", ".toml", ".ps1"})

# Frozen legacy UTF-8 BOM allowlist present at v1.3.4 (must never grow; shrink as touched).
LEGACY_BOM_ALLOWLIST = frozenset(
    {
        "auto_pm/application/core/dashboard_service.py",
        "auto_pm/ui/qml/components/AppHeader.qml",
        "auto_pm/ui/qml/components/SidebarNavItem.qml",
        "auto_pm/ui/qml/layout/AppSidebar.qml",
        "auto_pm/ui/qml/layout/DialogLayer.qml",
        "auto_pm/ui/qml/main.qml",
        "auto_pm/ui/qml/views/workspace/WsCheckTab.qml",
        "auto_pm/ui/qml/views/workspace/WsDocTab.qml",
        "auto_pm/ui/qml/views/workspace/WsOverviewTab.qml",
        "auto_pm/ui/qml/views/workspace/WsVarTableTab.qml",
    }
)

ROOT_LITTER_NAMES = frozenset({".coverage", "htmlcov", "coverage.xml", ".pytest_cache"})
ROOT_LITTER_PREFIXES = ("tmp_",)
ROOT_LITTER_SUFFIXES = (".tmp", ".log")

TOKEN_PATTERN = re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")
USER_PATH_PATTERN = re.compile(
    r"(?i)\bC:\\Users\\(?!(?:example|user|runner|runneradmin|test|demo|name|you|alice|bob|owner|<|\$))[A-Za-z0-9._-]+\\"
)
REQUIRED_RELEASE_HEADINGS = ("本版改动", "账本格式", "回退范围")
HYGIENE_SCAN_EXEMPT = frozenset({"scripts/ci_hygiene_check.py", "tests/test_ci_hygiene_check.py"})


def tracked_files(root: Path) -> list[str]:
    raw = subprocess.check_output(["git", "-C", str(root), "ls-files", "-z"])
    return [entry for entry in raw.decode("utf-8").split("\0") if entry]


def changed_python_files(root: Path, base_ref: str) -> list[str]:
    raw = subprocess.check_output(
        ["git", "-C", str(root), "diff", "--name-only", "--diff-filter=ACMR", "-z", f"{base_ref}...HEAD"]
    )
    items = [entry for entry in raw.decode("utf-8").split("\0") if entry]
    return sorted(p for p in items if p.endswith(".py") and (root / p).is_file())


def check_encoding_and_bom(root: Path, files: list[str]) -> list[str]:
    findings: list[str] = []
    for rel in files:
        path = root / rel
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        data = path.read_bytes()
        if data.startswith(b"\xef\xbb\xbf") and rel not in LEGACY_BOM_ALLOWLIST:
            findings.append(f"BOM forbidden in tracked file: {rel}")
        try:
            data.decode("utf-8-sig" if rel in LEGACY_BOM_ALLOWLIST else "utf-8")
        except UnicodeDecodeError as exc:
            findings.append(f"Invalid UTF-8 in {rel}: {exc}")
    return findings


def check_public_hygiene(root: Path, files: list[str]) -> list[str]:
    findings: list[str] = []
    for rel in files:
        if "/" not in rel:
            if (
                rel in ROOT_LITTER_NAMES
                or rel.startswith(ROOT_LITTER_PREFIXES)
                or rel.endswith(ROOT_LITTER_SUFFIXES)
            ):
                findings.append(f"Tracked root temporary litter forbidden: {rel}")
        if rel in HYGIENE_SCAN_EXEMPT:
            continue
        path = root / rel
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            text = path.read_bytes().decode("utf-8-sig")
        except UnicodeDecodeError:
            continue
        if TOKEN_PATTERN.search(text):
            findings.append(f"Potential secret token literal detected in {rel}")
        if USER_PATH_PATTERN.search(text):
            findings.append(f"Personal local Windows user path detected in {rel}")
    return findings


def check_release_notes_parity(root: Path) -> list[str]:
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return ["Missing pyproject.toml"]
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    version = str(data.get("project", {}).get("version", "")).strip()
    if not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version):
        return [f"Invalid project.version in pyproject.toml: {version!r}"]
    notes_path = root / "docs" / "release-notes" / f"v{version}.md"
    if not notes_path.is_file():
        return [f"Missing version release notes: docs/release-notes/v{version}.md"]
    notes = notes_path.read_text(encoding="utf-8").strip()
    if not (0 < len(notes) <= 16000):
        return [f"Release notes empty or oversized (>16000 chars): {notes_path.name}"]
    findings: list[str] = []
    for heading in REQUIRED_RELEASE_HEADINGS:
        match = re.search(rf"(?m)^## {heading}\s*\n([\s\S]*?)(?=^## |\Z)", notes)
        if not match or not match.group(1).strip():
            findings.append(f"Release notes missing non-empty section '## {heading}': {notes_path.name}")
    return findings


def run_all_checks(root: Path) -> dict[str, Any]:
    files = tracked_files(root)
    encoding = check_encoding_and_bom(root, files)
    hygiene = check_public_hygiene(root, files)
    release_notes = check_release_notes_parity(root)
    findings = [*encoding, *hygiene, *release_notes]
    return {
        "ok": not findings,
        "tracked_files": len(files),
        "encoding_findings": encoding,
        "hygiene_findings": hygiene,
        "release_notes_findings": release_notes,
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Repository UTF-8/BOM, hygiene, and release-notes parity check.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--json", dest="as_json", action="store_true")
    parser.add_argument("--list-changed-python", default="", help="Print changed .py files relative to BASE_REF")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    if args.list_changed_python:
        for rel in changed_python_files(root, args.list_changed_python):
            print(rel)
        return 0

    report = run_all_checks(root)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif report["ok"]:
        print(f"ci_hygiene_check PASS (tracked_files={report['tracked_files']}, findings=0)")
    else:
        for key in ("encoding_findings", "hygiene_findings", "release_notes_findings"):
            for item in report[key]:
                print(f"FAIL: {item}", file=sys.stderr)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
