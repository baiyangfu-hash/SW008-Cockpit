"""Copied into the isolated Windows protection suite, never collected in the checkout."""

import hashlib
import json
import os
import re
import subprocess
import sys
import sysconfig
from importlib import metadata
from pathlib import Path
from zipfile import ZipFile

import pytest

import auto_pm
from auto_pm.application.core import spec_candidate

# Import only the synthetic fixture from the copied suite in a separate, isolated home.
SETUP = """
import json, runpy, sys
from pathlib import Path
fixture = runpy.run_path(sys.argv[1])
pin = fixture["_schema_one"](Path.cwd(), "matching", sys.argv[2])
print(json.dumps([fixture["PID"], pin]))
"""


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def state(root: Path) -> dict[str, tuple[int, str]]:
    logs = root / "home" / ".auto-pm" / "logs"
    return {
        path.relative_to(root).as_posix(): (path.stat().st_mtime_ns, sha(path.read_bytes()))
        for path in root.rglob("*")
        if path.is_file() and not path.is_relative_to(logs)
    }


@pytest.mark.parametrize("case", ["matching", "wrong_commit", "missing_identity"])
def test_snapshot_identity(tmp_path: Path, request: pytest.FixtureRequest, case: str) -> None:
    suite = Path(__file__).resolve().parent
    inputs = suite.parent / "protection-input"
    binding = json.loads((inputs / "binding.json").read_bytes())
    head = binding["head"]
    assert re.fullmatch("[0-9a-f]{40}", head)
    (wheel,) = inputs.glob("*.whl")
    assert sha(wheel.read_bytes()) == binding["wheel"]

    # Only the gate's disposable install may be used for the missing-file control.
    prefix = Path(sys.prefix).resolve()
    assert sys.prefix != sys.base_prefix and prefix == suite.parent / "clean-venv"
    site = Path(sysconfig.get_path("purelib")).resolve()
    assert site.is_relative_to(prefix)
    assert Path(auto_pm.__file__).resolve() == site / "auto_pm/__init__.py"
    assert Path(spec_candidate.__file__).resolve() == site / "auto_pm/application/core/spec_candidate.py"
    dist = metadata.distribution("auto-pm")
    assert dist.name == "auto-pm" and dist.version == auto_pm.__version__
    rel = f"auto_pm-{dist.version}.dist-info/extra_metadata/product.json"
    identity = site / rel
    assert identity.resolve() == identity and not identity.is_symlink()
    original = identity.read_bytes()
    with ZipFile(wheel) as archive:
        assert archive.read(rel) == original
    assert json.loads(original) == {
        "product": "SW008-Cockpit", "version": dist.version, "commit": head,
    }

    root = tmp_path.resolve()
    env = os.environ.copy()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(root / "home")
    target = head
    if case == "wrong_commit":
        # Change only the requested target. Never supply a replacement product identity.
        target = ("0" if head[0] != "0" else "1") + head[1:]
    pid, pin = json.loads(subprocess.check_output(
        [sys.executable, "-I", "-X", "utf8", "-c", SETUP, str(suite / "test_spec_candidate.py"), target],
        cwd=root, env=env, timeout=30,
    ))
    manifest = (root / "v1/manifest.json").read_bytes()
    assert sha(manifest) == pin
    assert json.loads(manifest)["target"] == {
        "product": "SW008-Cockpit", "version": "v" + dist.version, "commit": target,
    }
    preference = root / "home/auto-pm/spec-vault.txt"
    assert Path(preference.read_text(encoding="utf-8")) == root / "bound"
    before = state(root)
    console = prefix / ("Scripts/auto-pm.exe" if os.name == "nt" else "bin/auto-pm")
    command = [
        str(console), "-w", str(root / "workspace"), "project", "snapshot", pid,
        "--dry-run", "--json", "--candidate-dir", str(root / "v1"),
        "--expected-manifest-sha256", pin,
    ]
    held = identity.with_suffix(".held")
    if case == "missing_identity":
        assert not held.exists()
        identity.rename(held)
    try:
        result = subprocess.run(command, cwd=root, env=env, capture_output=True, timeout=60)
    finally:
        if case == "missing_identity":
            held.rename(identity)
    after = state(root)
    report = json.loads(result.stdout)
    receipt = {
        "case": case, "binding": binding, "install": str(site), "distribution": dist.name,
        "version": dist.version, "identity": rel, "identity_sha256": sha(original),
        "target": target, "manifest_sha256": pin, "exit": result.returncode,
        "status": report["status"], "target_status": report["target_status"],
        "source_id": report["source_id"], "adoption_allowed": report["adoption_allowed"],
        "stdout_sha256": sha(result.stdout), "stderr_sha256": sha(result.stderr),
        "before": sha(json.dumps(before, sort_keys=True).encode()),
        "after": sha(json.dumps(after, sort_keys=True).encode()),
        "preference_sha256": sha(preference.read_bytes()),
    }
    request.node.user_properties.append(("installed_identity", json.dumps(receipt, sort_keys=True)))
    assert identity.read_bytes() == original and before == after
    assert report["product_version"] == "v" + dist.version
    status = {"matching": "passed", "wrong_commit": "target_mismatch", "missing_identity": "unverified"}[case]
    assert result.returncode == (0 if case == "matching" else 1)
    assert report["status"] == status and report["project_id"] == pid
    assert report["target_status"] == ("verified" if case == "matching" else status)
    assert report["project_status"] == report["content_status"] == "verified"
    assert report["dry_run"] and not report["updated"] and not report["adoption_allowed"]
    assert report["approval_status"] == "not_granted"
    assert report["source_id"] == sha(os.fsencode(os.path.normcase(str(root / "bound"))))[:16]
    # Retain the synthetic stdout in pytest's disposable case directory for local review.
    (root / "snapshot.stdout").write_bytes(result.stdout)
