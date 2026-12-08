"""Unit tests for the stdlib-only CI hygiene, encoding, and release-notes parity gate."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci_hygiene_check.py"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _init_minimal_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Synthetic")
    _git(repo, "config", "user.email", "synthetic@example.invalid")
    (repo / "pyproject.toml").write_bytes(b'[project]\nname = "auto-pm"\nversion = "1.3.5"\n')
    notes = repo / "docs" / "release-notes" / "v1.3.5.md"
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_bytes(
        "## 本版改动\n\n新增项目级只读入门体检。\n\n## 账本格式\n\n沿用 v8 与 v1。\n\n## 回退范围\n\n可退回 1.3.4。\n".encode()
    )
    (repo / "clean.py").write_bytes(b"VALUE = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init minimal repo")


def _run_gate(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT), "--root", str(repo), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_real_repository_passes_isolated_stdlib_gate() -> None:
    proc = _run_gate(ROOT)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["tracked_files"] > 100


def test_gate_catches_new_bom_personal_path_token_root_litter_and_missing_notes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_minimal_repo(repo)
    assert _run_gate(repo).returncode == 0

    # 1. New UTF-8 BOM in tracked Python file must fail.
    (repo / "bom.py").write_bytes(b"\xef\xbb\xbfVALUE = 2\n")
    _git(repo, "add", "bom.py")
    res_bom = _run_gate(repo)
    assert res_bom.returncode == 1
    assert any("BOM forbidden" in msg for msg in json.loads(res_bom.stdout)["encoding_findings"])
    (repo / "bom.py").write_bytes(b"VALUE = 2\n")

    # 2. Real local Windows user path must fail.
    (repo / "clean.py").write_bytes(b'PATH = r"C:\\Users\\realperson\\Desktop\\secret"\n')
    res_path = _run_gate(repo)
    assert res_path.returncode == 1
    assert any("Windows user path" in msg for msg in json.loads(res_path.stdout)["hygiene_findings"])

    # 3. Secret token literal must fail.
    fake_tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1"
    (repo / "clean.py").write_bytes(f'TOKEN = "{fake_tok}"\n'.encode())
    res_tok = _run_gate(repo)
    assert res_tok.returncode == 1
    assert any("secret token" in msg for msg in json.loads(res_tok.stdout)["hygiene_findings"])
    (repo / "clean.py").write_bytes(b"VALUE = 1\n")

    # 4. Tracked root litter must fail.
    (repo / "tmp_debug.txt").write_bytes(b"noise\n")
    _git(repo, "add", "tmp_debug.txt")
    res_lit = _run_gate(repo)
    assert res_lit.returncode == 1
    assert any("root temporary litter" in msg for msg in json.loads(res_lit.stdout)["hygiene_findings"])
    _git(repo, "rm", "-qf", "tmp_debug.txt")

    # 5. Missing mandatory release-notes section must fail.
    (repo / "docs" / "release-notes" / "v1.3.5.md").write_bytes("## 本版改动\n\n仅有改动。\n".encode())
    res_notes = _run_gate(repo)
    assert res_notes.returncode == 1
    findings = json.loads(res_notes.stdout)["release_notes_findings"]
    assert any("账本格式" in msg for msg in findings)
    assert any("回退范围" in msg for msg in findings)
