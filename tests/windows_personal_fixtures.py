"""Disposable clone fixtures for the Windows desktop acceptance (uses only local Git)."""

import argparse
import subprocess
from pathlib import Path

SHARED = "Shared drawing.md"


def git(root: Path, *arguments: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *arguments], check=True, capture_output=True)
    return result.stdout.decode("utf-8", errors="strict").strip()


def commit(root: Path, message: str) -> None:
    git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", message)


def clone(root: Path, tag: str) -> Path:
    project = root / tag / "同名 工程"
    project.parent.mkdir()
    git(root, "clone", "-q", str(root / "team.git"), str(project))
    return project


def prepare(root: Path) -> None:
    git(root, "init", "--bare", "-q", "-b", "main", str(root / "team.git"))
    author = clone(root, "A")
    (author / "README.md").write_text("Synthetic existing project.", encoding="utf-8")
    git(author, "add", "--", "README.md")
    commit(author, "Seed synthetic project")
    git(author, "push", "-q", "origin", "main")


def share(root: Path) -> None:
    author = root / "A" / "同名 工程"
    (author / SHARED).write_text("Drawing approved for file sharing.", encoding="utf-8")
    git(author, "add", "--", SHARED)
    commit(author, "Share drawing")
    git(author, "push", "-q", "origin", "main")
    reader = clone(root, "B")
    if (reader / SHARED).read_bytes() != (author / SHARED).read_bytes():
        raise ValueError("Colleague did not receive the selected drawing")


def verify(root: Path) -> None:
    remote = root / "team.git"
    if git(remote, "for-each-ref", "--format=%(refname)").splitlines() != ["refs/heads/main"]:
        raise ValueError("Unexpected private branch or tag was published")
    if git(remote, "-c", "core.quotepath=false", "diff", "--name-only", "main~1", "main") != SHARED:
        raise ValueError("A file other than the chosen drawing was published")
    for tag in ("A", "B"):
        checkout = root / tag / "同名 工程"
        if git(checkout, "status", "--porcelain=v1", "--untracked-files=all", "--ignored"):
            raise ValueError(f"Personal cockpit state touched checkout {tag}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "share", "verify"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    {"prepare": prepare, "share": share, "verify": verify}[args.action](args.directory)
