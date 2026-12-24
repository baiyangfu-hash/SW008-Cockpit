"""M2 card declarations may equal or exceed the highest risk of the changed paths.

Use only the pinned package data. The separate L1/L2/L3 execution policy is not
a substitute for this four-tier check (TD-SW008-124).
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath
from typing import TypedDict

_DECLARED = re.compile(r"^>\s*档次[：:]\s*[*`\s]*(文档|测试|产品|核心)")
_TIER_OF = {"文档": "docs", "测试": "tests", "产品": "product", "核心": "core"}
# Cards that exist in this frozen main commit are old and need not declare a tier; every other card is new and must (coordinator ruling, user's go-ahead
# 2026-10-29).  Membership in a fixed commit cannot be forged the way a Git date can: a new card cannot be made to appear in a commit that already exists.
# A commit that cannot be read, or a card path that cannot be resolved, counts as new (fail closed).
CARD_TIER_FROZEN_COMMIT = "de7e6085455e159d6bf2d90cb7d9b8809508f1e5"
_LABEL_OF = {"docs": "文档档", "tests": "测试档", "product": "产品档", "core": "核心档"}


def declared_tiers(lines: Sequence[str]) -> list[str]:
    """Tier names declared by ``> 档次：`` lines; a line that names no known tier counts as an empty entry so it is refused rather than ignored."""

    result: list[str] = []
    for line in lines:
        if re.match(r"^>\s*档次[：:]", line):
            match = _DECLARED.match(line)
            result.append(_TIER_OF[match.group(1)] if match else "")
    return result


def card_is_new(card_file: Path) -> bool:
    """False only when the card file is part of ``CARD_TIER_FROZEN_COMMIT``; anything else, including any failure to find out, is new."""

    try:
        done = subprocess.run(
            ["git", "-C", str(card_file.parent), "cat-file", "-e", f"{CARD_TIER_FROZEN_COMMIT}:./{card_file.name}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",  # lenient-decode: only the exit code is used; the output is never read
            stdin=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
        return done.returncode != 0
    except (OSError, subprocess.SubprocessError):
        return True


def frozen_commit_readable(card_file: Path) -> bool:
    """True when ``CARD_TIER_FROZEN_COMMIT`` exists in the repository around ``card_file``; False when it cannot be read (shallow clone, not a repository, git failing)."""

    try:
        done = subprocess.run(
            ["git", "-C", str(card_file.parent), "cat-file", "-e", f"{CARD_TIER_FROZEN_COMMIT}^{{commit}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",  # lenient-decode: only the exit code is used
            stdin=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# M2 V1.1, version 1.0. Pin the reviewed bytes, not a workspace, caller or CI rules path.
# Near-split rules blob 3066ba0562d46a4e27202816a2e280e18d82d910.
_RULES_FILE = Path(__file__).with_name("tier_core_list.json")
_RULES_SHA256 = "6953adc046e58c0d1179ab254514f584eb86d32ed3073838da3221137b9e1c3e"
_TIERS = ("docs", "tests", "product", "core")


class _Rules(TypedDict):
    project_prefix: str
    behavior_suffixes: list[str]
    rules: list[dict[str, str]]


def _load_rules() -> _Rules:
    if _RULES_FILE.is_symlink() or not _RULES_FILE.is_file():
        raise ValueError("missing packaged rules")
    raw = _RULES_FILE.read_bytes()
    if hashlib.sha256(raw).hexdigest() != _RULES_SHA256:
        raise ValueError("unexpected M2 rules digest")
    # The pin covers all rule IDs, patterns, suffixes, reasons and the legacy prefix.
    data = json.loads(raw.decode("utf-8"))
    if (
        data["schema"] != "m2-tier-rules.v1"
        or data["version"] != "1.0"
        or data["rule_document_version"] != "V1.1"
        or data["tiers"] != list(_TIERS)
        or data["unknown_tier"] != "core"
    ):
        raise ValueError("incompatible M2 rules")
    return _Rules(
        project_prefix=data["project_prefix"],
        behavior_suffixes=data["behavior_suffixes"],
        rules=data["rules"],
    )


def normalized_relative(raw: str) -> str | None:
    """Validate a table entry before joining it to any declared root."""
    path = raw.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if not path or path.startswith("/") or ":" in path or not path.isprintable():
        return None
    parts = PurePosixPath(path).parts
    if not parts or ".." in parts or any(p != p.strip() or p.endswith(".") for p in parts):
        return None
    return "/".join(parts)


def _matches(path: str, rule: dict[str, str]) -> bool:
    kind = rule["kind"]
    if kind in ("basename", "basename_prefix"):
        path = path.rsplit("/", 1)[-1]
    pattern = rule["pattern"].casefold()
    if kind in ("exact", "basename"):
        return path == pattern
    if kind in ("prefix", "basename_prefix"):
        return path.startswith(pattern)
    raise ValueError("unknown M2 match kind")


def _path_tier(raw: str, rules: _Rules) -> str:
    normalized = normalized_relative(raw)
    if normalized is None:
        raise ValueError("invalid card path")
    path = normalized.casefold()
    # Match whole segments once. Never change the actual card path or its scope.
    prefix = rules["project_prefix"].casefold()
    if path == prefix.rstrip("/"):
        raise ValueError("project root alone")
    path = path.removeprefix(prefix)
    matched = (rule["tier"] for rule in rules["rules"] if _matches(path, rule))
    level = max(matched, key=_TIERS.index, default="core")
    if level == "docs" and path.endswith(tuple(rules["behavior_suffixes"])):
        return "product"
    return level


def tier_findings(
    lines: Sequence[str], change_paths: Iterable[str], *, workspace_root: Path, card_file: Path | None = None
) -> list[tuple[str, str, str]]:
    """Preserve frozen-card membership and the existing workspace-independent findings API."""

    declared = declared_tiers(lines)
    if not declared:
        if card_file is not None and card_is_new(card_file):
            message = "新卡头部必须写 `> 档次：文档档/测试档/产品档/核心档`（不在冻结提交里的卡不写档次即拒）"
            if not frozen_commit_readable(card_file):
                # 浅克隆里读不到冻结提交，每张卡（包括老卡）都会被当成新卡拒：说清原因和办法，别让人去改卡
                message += (
                    f"。这个克隆里读不到冻结提交 {CARD_TIER_FROZEN_COMMIT[:8]}（多半是浅克隆或历史不全），"
                    "所以老卡也被当成新卡拒了：先取完整历史（git fetch --unshallow）再重试，不要为此改卡"
                )
            return [("tier", "档次", message)]
        return []
    if len(declared) > 1:
        return [("tier", "档次", f"头部字段 `档次：` 出现 {len(declared)} 次，只能写一次")]
    if declared[0] == "":
        return [("tier", "档次", "`档次：` 之后要先写 文档档/测试档/产品档/核心档 之一")]
    paths = list(change_paths)
    if not paths:
        return []
    try:
        rules = _load_rules()
        computed = max((_path_tier(path, rules) for path in paths), key=_TIERS.index)
    except (OSError, ValueError, KeyError, TypeError):
        return [("tier", "档次", "内置分档规则或变更路径无法核验，已停止。请核对安装包与实施卡路径表。")]
    if _TIERS.index(declared[0]) < _TIERS.index(computed):
        return [
            (
                "tier",
                "档次",
                f"卡声明 {_LABEL_OF[declared[0]]}，分档器按真实路径算出 {_LABEL_OF[computed]}；档次取各路径中最高的，执行者不得自选更低档",
            )
        ]
    return []
