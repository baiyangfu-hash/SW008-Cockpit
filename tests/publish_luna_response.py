"""Publish only a validated synthetic answer to a live cockpit qualification run."""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
from pathlib import Path


def api(repo: str, path: str, body: dict | None = None) -> dict:
    args = ["gh", "api", f"repos/{repo}/{path}"]
    if body is not None:
        args += ["-X", "POST", "--input", "-"]
    result = subprocess.run(args, input=json.dumps(body) if body is not None else None,
                            text=True, encoding="utf-8", capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr[:500])
    return json.loads(result.stdout)


def publish(repo: str, attempt: int, request: dict, response: dict) -> str:
    identity = {"github_run_id", "request_id", "operation_id", "nonce", "model"}
    if set(response) != identity | {"schema", "files"} or not all(response[k] == request[k] for k in identity):
        raise ValueError("Answer does not match the original task")
    if request["schema"] != "sw008-luna-request.v1" or response["schema"] != "sw008-luna-response.v1":
        raise ValueError("Unknown exchange format")
    run_id = request["github_run_id"]
    target = request["target"]
    if not run_id.isdecimal() or attempt < 1 or request["model"] != "gpt-6-luna" or not 43 <= target <= 98:
        raise ValueError("Invalid synthetic task identity")
    files = response["files"]
    if not isinstance(files, dict) or len(files) != 2 or set(files) != set(request["files"]):
        raise ValueError("Expected two scoped synthetic files")
    for path, content in files.items():
        if not re.fullmatch(r"SW-2099-901_Rehearsal/(?:test_)?sample\.py", path):
            raise ValueError("Only the two synthetic fixture paths can be published")
        original = request["files"][path]
        if len(original) > 512 or original.count("42") != 1 or content != original.replace("42", str(target)):
            raise ValueError("Answer is outside the requested bounded edit")
    run = api(repo, f"actions/runs/{run_id}")
    if run["run_attempt"] != attempt or run["conclusion"] is not None:
        raise ValueError("The original workflow is no longer waiting on this attempt")
    ref = f"heads/codex/luna-results/{run_id}-{attempt}"
    try:
        existing = api(repo, f"git/ref/{ref}")
    except RuntimeError as error:
        if "HTTP 404" not in str(error):
            raise
    else:
        commit = existing["object"]["sha"]
        stored = api(repo, f"contents/response.json?ref={commit}")
        if json.loads(base64.b64decode(stored["content"])) != response:
            raise ValueError("A different answer already exists for this run")
        return commit

    # One file on a separate evidence branch, with no workflow or product source.
    tree = api(repo, "git/trees", {"tree": [{"path": "response.json", "type": "blob", "mode": "100644",
                                              "content": json.dumps(response, ensure_ascii=False, indent=2) + "\n"}]})
    commit = api(repo, "git/commits", {"message": f"Record Luna's synthetic reply for run {run_id}, attempt {attempt}",
                                       "tree": tree["sha"], "parents": []})["sha"]
    api(repo, "git/refs", {"ref": f"refs/{ref}", "sha": commit})
    return commit


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--response", required=True, type=Path)
    args = parser.parse_args()
    sha = publish(args.repo, args.attempt, json.loads(args.request.read_text(encoding="utf-8")),
                  json.loads(args.response.read_text(encoding="utf-8")))
    print(f"https://github.com/{args.repo}/commit/{sha}")
