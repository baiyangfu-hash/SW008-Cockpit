"""Deliver one synthetic operator answer to the waiting Windows qualification process."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path


def github(path: str) -> dict:
    request = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/{path}",
        headers={
            "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "SW008-synthetic-qualification",
        },
    )
    with urllib.request.urlopen(request, timeout=12) as response:
        return json.load(response)


def deliver() -> None:
    run_id, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    if not run_id.isdecimal() or not attempt.isdecimal():
        raise ValueError("Expected a GitHub run and attempt number")
    ref = f"heads/codex/luna-results/{run_id}-{attempt}"
    deadline = time.monotonic() + 290
    while True:
        try:
            commit = github(f"git/ref/{ref}")["object"]["sha"]
            break
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
        if time.monotonic() >= deadline:
            raise TimeoutError("No answer from the external Luna operator for this run")
        time.sleep(3)
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Invalid response commit")
    entry = github(f"contents/response.json?ref={commit}")
    if entry["type"] != "file" or entry["encoding"] != "base64" or not 0 < entry["size"] <= 8192:
        raise ValueError("Expected a small synthetic response file")
    payload = base64.b64decode("".join(entry["content"].split()), validate=True)
    if len(payload) != entry["size"]:
        raise ValueError("Incomplete response file")
    exchange = Path(os.environ["SW008_LUNA_EXCHANGE"])
    request = json.loads((exchange / "request.json").read_text(encoding="utf-8"))
    reply = json.loads(payload)
    if not all(reply.get(key) == request[key] for key in ("github_run_id", "request_id", "operation_id", "nonce", "model")):
        raise ValueError("Response does not belong to this task")
    tmp = exchange / "received.partial"
    tmp.write_bytes(payload)
    tmp.replace(exchange / "response.json")
    report = {"source_commit": commit, "github_run_id": run_id, "attempt": attempt,
              "response_sha256": hashlib.sha256(payload).hexdigest(), "operation_id": request["operation_id"]}
    evidence_dir = Path(os.environ["FEATURE_EVIDENCE"])
    (evidence_dir / "luna-transport.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    deliver()
