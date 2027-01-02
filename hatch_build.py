"""Attach product provenance only to standard wheels from a clean product checkout."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


def _clean_head(root: Path) -> str:
    if not (root / ".git").exists():
        return ""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")

    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", "-c", "core.safecrlf=false", *args],
            cwd=root,
            env=env,
            capture_output=True,
            check=True,
            timeout=10,
        )
        if result.stderr:
            raise ValueError
        return result.stdout.decode("utf-8").strip()

    try:
        if Path(git("rev-parse", "--show-toplevel")).resolve() != root.resolve():
            return ""
        git(
            "ls-files",
            "--error-unmatch",
            "pyproject.toml",
            "hatch_build.py",
            "auto_pm/__init__.py",
            "auto_pm/application/core/spec_candidate.py",
        )
        head = git("rev-parse", "--verify", "HEAD^{commit}")
        if not re.fullmatch("[a-f0-9]{40}", head) or git("status", "--porcelain", "-uall"):
            return ""
        return head
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


class WheelIdentity(BuildHookInterface[Any]):
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        self._revision = ""
        if version != "standard" or self.metadata.core.name != "auto-pm":
            return
        self._revision = _clean_head(Path(self.root))
        if not self._revision:
            return
        self._temp = tempfile.TemporaryDirectory()
        file = Path(self._temp.name) / "product.json"
        identity = {
            "product": "SW008-Cockpit",
            "version": self.metadata.version,
            "commit": self._revision,
        }
        file.write_bytes(json.dumps(identity, sort_keys=True).encode("ascii"))
        build_data["extra_metadata"][str(file)] = "product.json"

    def finalize(self, version: str, build_data: dict[str, Any], artifact_path: str) -> None:
        if self._revision:
            self._temp.cleanup()
            if _clean_head(Path(self.root)) != self._revision:
                raise RuntimeError("Product checkout changed during wheel build")
