"""Create and clean up one disabled user task on a disposable GitHub Windows runner."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from uuid import UUID, uuid4

PREFIX = "SW008-Wheel-Sentinel-"
POWERSHELL = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$utf8 = [Text.UTF8Encoding]::new($false)
$sha256 = [Security.Cryptography.SHA256]::Create()
function Digest([string] $value) {
    if ([string]::IsNullOrWhiteSpace($value)) { throw 'Empty scheduler definition or DACL' }
    return ([BitConverter]::ToString($sha256.ComputeHash($utf8.GetBytes($value)))).Replace('-', '').ToLowerInvariant()
}
function Evidence($task) {
    return [ordered]@{
        path = $task.Path
        xml_sha256 = Digest $task.Xml
        dacl_sha256 = Digest ($task.GetSecurityDescriptor(4))
    }
}

$scheduler = New-Object -ComObject Schedule.Service
$scheduler.Connect()
$folder = $scheduler.GetFolder('\')
$name = $env:SW008_SENTINEL_NAME
$path = '\' + $name
$description = "SW008 synthetic user task $name (GitHub run $env:GITHUB_RUN_ID attempt $env:GITHUB_RUN_ATTEMPT)"
if ($env:SW008_SENTINEL_OPERATION -eq 'create') {
    $definition = $scheduler.NewTask(0)
    $definition.RegistrationInfo.Description = $description
    $definition.Settings.Enabled = $false
    $definition.Settings.AllowDemandStart = $false
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $definition.Principal.UserId = $user
    $definition.Principal.LogonType = 3  # TASK_LOGON_INTERACTIVE_TOKEN
    $definition.Principal.RunLevel = 0
    $action = $definition.Actions.Create(0)
    $action.Path = [IO.Path]::Combine([Environment]::SystemDirectory, 'cmd.exe')
    $action.Arguments = '/d /c exit 0'
    # TASK_CREATE only. A name collision cannot replace an existing user task.
    $null = $folder.RegisterTaskDefinition($name, $definition, 2, $user, $null, 3, $null)
    $task = $folder.GetTask($name)
    if ($task.Path -cne $path -or $task.Enabled -or $task.Definition.Settings.AllowDemandStart -or
        $task.Definition.Triggers.Count -ne 0) { throw "Unexpected synthetic task settings: $path" }
    ConvertTo-Json -Compress -InputObject (Evidence $task)
} else {
    # Unresolved or inaccessible identities fail closed. Do not re-create a missing task.
    $task = $folder.GetTask($name)
    $observed = Evidence $task
    if ($observed.path -cne $path -or $task.Definition.RegistrationInfo.Description -cne $description -or
        $observed.xml_sha256 -cne $env:SW008_SENTINEL_XML -or $observed.dacl_sha256 -cne $env:SW008_SENTINEL_DACL) {
        throw "Synthetic task identity, definition or permissions changed; preserving $path"
    }
    $folder.DeleteTask($name, 0)
}
"""


def require_disposable_runner() -> None:
    if (
        os.name != "nt"
        or os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
    ):
        raise RuntimeError("Task sentinel requires a GitHub-hosted Windows Actions runner")


def verify_evidence(snapshot: dict[str, str]) -> str:
    path = snapshot["path"]
    if not path.startswith("\\" + PREFIX):
        raise ValueError("Unexpected synthetic task path")
    task_id = path.removeprefix("\\" + PREFIX)
    parsed = UUID(task_id)
    if parsed.version != 4 or str(parsed) != task_id:
        raise ValueError("Invalid synthetic task UUID")
    for field in ("xml_sha256", "dacl_sha256"):
        if not re.fullmatch("[0-9a-f]{64}", snapshot[field]):
            raise ValueError("Incomplete synthetic task evidence")
    return PREFIX + task_id


def scheduler(operation: str, name: str, snapshot: dict[str, str]) -> str:
    require_disposable_runner()
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", POWERSHELL],
        env={
            **os.environ,
            "SW008_SENTINEL_OPERATION": operation,
            "SW008_SENTINEL_NAME": name,
            "SW008_SENTINEL_XML": snapshot.get("xml_sha256", ""),
            "SW008_SENTINEL_DACL": snapshot.get("dacl_sha256", ""),
        },
        check=True,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        timeout=90,
    ).stdout


def create(marker: Path) -> None:
    name = PREFIX + str(uuid4())
    # Reserve a unique evidence file before touching the scheduler. A partial file identifies
    # the intended task for diagnostics but cannot authorize cleanup.
    with marker.open("x", encoding="utf-8") as output:
        json.dump({"path": "\\" + name}, output)
        output.flush()
        observed = json.loads(scheduler("create", name, {}))
        if verify_evidence(observed) != name:
            raise ValueError("Scheduler returned evidence for a different synthetic task")
        try:
            output.seek(0)
            json.dump(observed, output, indent=2)
            output.truncate()
            output.flush()
        except OSError:
            scheduler("remove", name, observed)
            raise


def remove(marker: Path) -> None:
    snapshot = json.loads(marker.read_text(encoding="utf-8"))
    scheduler("remove", verify_evidence(snapshot), snapshot)
    # Keep the original evidence file in the CI artifact.


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["create", "remove"])
    parser.add_argument("marker", type=Path)
    args = parser.parse_args()
    require_disposable_runner()
    (create if args.operation == "create" else remove)(args.marker)
