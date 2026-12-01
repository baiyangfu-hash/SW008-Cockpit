"""Synthetic control checkout and small, executable payloads for the release recovery drill."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

PID = "SW-2026-008"
CONFIRMATION = "user-confirmation:synthetic-release-recovery-2099"
APPROVER = "合成发布验收员"

# Each payload loads its own package initializer. All CLI/services underneath it come from the wheel.
PAYLOAD = """from importlib.metadata import distribution
from pathlib import Path
wheel = Path(distribution("auto-pm").locate_file("auto_pm"))
__path__.append(str(wheel))
for layer in ("domain", "infrastructure", "application", "ui"):
    __path__.append(str(wheel / layer))
from auto_pm import _module_alias
_module_alias.install(str(wheel))
__version__ = distribution("auto-pm").version
__app_name__ = "auto-pm"
RELEASE_ID = {release!r}
"""

BOOTSTRAP = """import hashlib
import json
from pathlib import Path

def _resolve_slot(container, slot, release):
    folder = container / "releases" / release
    if folder.parent != container / "releases" or folder.name != release:
        raise ValueError("invalid release")
    files = json.loads((container / "deployment_manifest.json").read_text(encoding="utf-8"))["releases"][release]["files"]
    actual = {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in folder.rglob("*") if p.is_file()}
    if actual != files:
        raise ValueError("payload files/hashes differ")
    return folder
"""

MAIN = """import json
import sys
from pathlib import Path

def select():
    root = Path(__file__).resolve().parent
    container = root / "00_Infrastructure" / "auto_pm"
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(container / "launcher"))
    from bootstrap import _resolve_slot
    release = json.loads((container / "active_release.json").read_text(encoding="utf-8"))["release_id"]
    sys.path.insert(0, str(_resolve_slot(container, "active", release)))
    import auto_pm
    assert auto_pm.RELEASE_ID == release
    return root

if __name__ == "__main__":
    root = select()
    from auto_pm.cli.__main__ import cli
    cli(args=["--workspace", str(root), "--control-root", str(root), *sys.argv[1:]])
"""

# The private builder is a fixture frozen into the local candidate commit by create_fixture.
BUILDER = """import hashlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
META_NAME = "release_meta.json"

def export_payload(repo, commit, project):
    return ["auto_pm/__init__.py"]

def project_version(repo, commit, project):
    return "9.0.0"

def build(repo, commit, project, folder, release):
    template = subprocess.check_output(["git", "-C", str(repo), "show", commit + ":" + project + "/payload.py"], encoding="utf-8")
    package = folder / "auto_pm"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(template.format(release=release), encoding="utf-8")
    meta = dict(release_id=release, source_commit=commit, version="9.0.0", built_at="2099-01-01T00:00:00Z")
    (folder / "release_meta.json").write_text(json.dumps(meta), encoding="utf-8")
    files = {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.rglob("*") if p.is_file()}
    return SimpleNamespace(built_at=meta["built_at"], manifest_entry=lambda: dict(**meta, files=files))

def verify(folder, listed, meta):
    actual = {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.rglob("*") if p.is_file()}
    return dict(missing=listed.keys()-actual.keys(), orphans=actual.keys()-listed.keys(),
                mismatch=[p for p in listed.keys() & actual.keys() if listed[p] != actual[p]],
                meta=json.loads((folder / "release_meta.json").read_text(encoding="utf-8")) != meta)
"""


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], encoding="utf-8").strip()


def create_fixture(root: Path) -> dict:
    from auto_pm.application.core import release_deploy_check as check
    from auto_pm.application.core import release_ops as ops
    from auto_pm.application.core import release_ship as ship

    root.mkdir(parents=True, exist_ok=True)
    # Windows TEMP can use an 8.3 alias. Pin one on-disk root before Git or a child records any paths.
    root = root.resolve(strict=True)
    git(root, "init", "-q", "-b", "main")
    for key, value in {
        "user.name": "Synthetic Fixture",
        "user.email": "fixture@example.invalid",
        "core.autocrlf": "false",
        "core.longpaths": "true",
    }.items():
        git(root, "config", key, value)
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\ngit ls-files --error-unmatch main.py >/dev/null\n")
    hook.chmod(0o755)
    project = root / check.PROJECT_DIR
    (project / "scripts").mkdir(parents=True)
    tier = project / "tests/tools/tier_classifier.py"
    tier.parent.mkdir(parents=True)
    tier.write_text(
        'from types import SimpleNamespace\nTIERS = ("docs","tests","product","core")\n'
        'def load_rules(): return "00_Infrastructure/auto_pm/"\n'
        "def classify_paths(paths, prefix):\n"
        "    if not all(path.startswith(prefix) for path in paths): raise ValueError(paths)\n"
        "    return SimpleNamespace(tier=TIERS[-1])\n",
        encoding="utf-8",
    )
    (project / "pyproject.toml").write_text(
        '[project]\nname = "synthetic"\nversion = "9.0.0"\n', encoding="utf-8"
    )
    (project / "payload.py").write_text(PAYLOAD, encoding="utf-8")
    (project / "scripts" / "pmf_build.py").write_text(BUILDER, encoding="utf-8")
    write_json(
        project / ".copier-answers.yml",
        {"project_id": PID, "project_name": "合成发布", "stack": "python", "business_line": "SW"},
    )
    write_json(
        root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json",
        {
            "projects": [
                {
                    "project_id": PID,
                    "project_root": check.PROJECT_DIR,
                    "development_root": check.PROJECT_DIR,
                    "runtime_root": check.CONTAINER.as_posix(),
                }
            ]
        },
    )
    container = root / check.CONTAINER
    (container / "launcher").mkdir(parents=True)
    (container / "launcher" / "bootstrap.py").write_text(BOOTSTRAP, encoding="utf-8")
    (root / "main.py").write_text(MAIN, encoding="utf-8")
    drill = root / ship.DRILL_SCRIPT
    drill.write_text(
        "import hashlib, json, sqlite3, sys\nfrom pathlib import Path\nfrom contextlib import closing\n"
        'db = Path(sys.argv[2]) / ".auto-pm" / "continuity.db"\n'
        'prior = ""\nevents = breaks = 0\n'
        'with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:\n'
        '    for prev, agg, kind, payload, stamp, digest in conn.execute("select previous_hash, aggregate_id, event_type, payload_json, created_at, event_hash from events order by rowid"):\n'
        '        expected = hashlib.sha256("|".join([prev, agg, kind, payload, stamp]).encode()).hexdigest()\n'
        "        breaks += int(prior != prev or digest != expected)\n"
        "        events += 1\n        prior = digest\n"
        "print(json.dumps(dict(events_total=events, chain_breaks=breaks if events else 1)))\n",
        encoding="utf-8",
    )
    (root / ".gitignore").write_text(".auto-pm/\n__pycache__/\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Synthetic launcher and payload builder")
    first = git(root, "rev-parse", "HEAD")
    git(root, "commit", "-q", "--allow-empty", "-m", "Synthetic existing release")
    second = git(root, "rev-parse", "HEAD")
    manifest = container / "deployment_manifest.json"
    write_json(manifest, {"schema_version": "deployment_manifest.v1", "releases": {}})
    older, old = [ops.build(root, root, revision)["release_id"] for revision in (first, second)]
    for slot, release in (("active_release.json", old), ("previous_release.json", older)):
        write_json(
            container / slot,
            dict(
                schema_version="release_pointer.v1",
                slot=slot,
                release_id=release,
                release_path=release,
                updated_at="2099-01-01T00:00:00Z",
            ),
        )
    git(root, "add", check.CONTAINER.as_posix())
    git(root, "commit", "-qm", "Track original release evidence")
    git(root, "checkout", "-qb", "candidate")
    git(root, "commit", "-q", "--allow-empty", "-m", "Synthetic candidate")
    git(root, "checkout", "-q", "main")
    git(root, "merge", "-q", "--no-ff", "candidate", "-m", "Merge synthetic candidate")
    sha = git(root, "rev-parse", "HEAD")
    release = check.release_id_for(root, sha)
    gate = root / ".auto-pm" / "synthetic-gate.json"
    write_json(
        gate,
        {
            "commit": sha,
            "commit_end": sha,
            "verdict": "PASS",
            "complete": True,
            "tier": "L3",
            "git_dirty": False,
            "git_dirty_end": False,
            "manifest_sha256": "b" * 64,
            "plugin_result": "success",
            "results": {group.name: {"verdict": "PASS"} for group in check.GROUPS},
            "reasons": [],
        },
    )
    audit = ship.candidate_dir(root, release) / "audit_signoff.md"
    audit.parent.mkdir(parents=True)
    digest = hashlib.sha256(gate.read_bytes()).hexdigest()
    audit.write_text(
        f"audit:AUD-001 independent-audit PASS SYNTHETIC {sha} verdict-sha256={digest[:16]}\n",
        encoding="utf-8",
    )
    return dict(
        root=root,
        commit=sha,
        release=release,
        old=old,
        older=older,
        gate=gate,
        audit=audit,
        drill=drill,
    )


def fresh_identity(root: Path) -> dict:
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(root / "main.py"),
            "pm",
            "resume",
            PID,
            "--json",
        ],
        cwd=root,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)["context"]
