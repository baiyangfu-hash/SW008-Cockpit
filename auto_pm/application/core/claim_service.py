"""auto_pm.application.core.claim_service - cross-machine card claims on GitHub (D-39, steps 1 and 2).

Several computers, cloud sessions and agents work on one repository, yet only GitHub is visible to all of them.  A *claim*
is the remote branch ``claims/<card>`` that points at an orphan commit (empty tree) whose message says who holds the card,
from which computer, which paths it will change and what for.

Creating the branch is atomic on the server (``--force-with-lease=<ref>:`` means "only if it does not exist"), so two
parties racing for one card number cannot both win; the loser is told who did.  Everything here needs only Git and
``origin`` -- no ledger -- so a cloud session in its own clone can use it.  Nothing is ever deleted unasked: ``release`` is an
explicit call by the holder.  Cloud proxies refuse branch deletion, so nothing here depends on it: ``release`` pushes a new
commit on top that marks the claim released, and every claim carries a lease (``expires_at``).  Released and expired
claims count as free -- they block nobody and their card can be taken over -- while deleting the branch stays a tidy-up for a
computer that is allowed to (a person decides; never automatic).
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from auto_pm.contracts.user_evidence import user_evidence_problem
from auto_pm.infrastructure.control_root_guard import authority_path_covered, clean_git_environment
from auto_pm.infrastructure.git_timeout import run_git_bounded
from auto_pm.infrastructure.studio_guard import studio_action

CLAIM_PREFIX = "claims/"
_CLAIM_REF = "refs/heads/claims/"
_LOCAL_REF = "refs/remotes/origin/claims/"
_CARD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_CARD_FILE = re.compile(r"/02_规划/(\d{3})_[^/]+_PM\.md$")
ACTIVE_STATUS = "active"
CORRUPTED_STATUS = "corrupted"
FREE_STATUSES: frozenset[str] = frozenset({"released", "reclaimed"})
KNOWN_STATUSES: frozenset[str] = frozenset({ACTIVE_STATUS, *FREE_STATUSES})
GIT_TIMEOUT_SECONDS = 120.0
LEASE_HOURS = 4  # short on purpose: a holder that is still working renews (``claim renew``); one that went silent frees the card by itself
LEASE_SECONDS_ENV = "AUTO_PM_CLAIM_LEASE_SECONDS"  # a shorter lease for tests and live drills (e.g. 120 = two minutes); never longer than a day
MAX_LEASE_SECONDS = 4 * 3600  # not silently clamped: a longer value is refused
AUTO_RENEW_CAP = timedelta(hours=12)  # keep-alive never carries a claim past 12 h from the last explicit open/renew
AUTO_RENEW_FETCH_SECONDS = 10.0  # the keep-alive may not hold a checkpoint up
STALE_DAYS = 2
AUTO_RETRIES = 8
# A local ref lock held by another command in the same clone (two conversations noting at once): wait and fetch again, this
# many times, before saying so (G 工位止血 1, card 280).  Seconds grow 0.2, 0.4, ... up to 1.6; about five seconds in all.
LOCK_RETRIES = 6
_sleep = time.sleep  # tests replace it


def _parse_aware_utc(raw: str) -> datetime | None:
    """Parse an explicit-timezone ISO-8601/RFC3339 timestamp and normalize it to UTC.

    Naive timestamps (missing ``Z`` or ``±HH:MM`` offset), date-only strings, blanks, and malformed values return ``None``
    so callers fail closed instead of mixing naive/aware datetimes or treating unreadable leases as free.
    """

    text = raw.strip()
    if not text or ("T" not in text and " " not in text):
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _corrupted_claim_message(claim: Claim, action: str) -> str:
    """Standard fail-closed diagnostic when a remote claim commit is corrupted or has unverified state."""

    return (
        f"卡 {claim.card} 的远程占位状态损坏或不可核验（提交 {claim.commit[:12] or 'unknown'}，原因：{claim.state_problem()}）；"
        f"已按 fail-closed 保留现场、拒绝{action}。请核对原提交后由负责人或授权操作者显式恢复"
    )


def _lock_race(text: str) -> bool:
    """True when Git failed only because another command in this clone holds a ref lock (not the network, not origin)."""

    return "cannot lock ref" in text or "unable to update local ref" in text or ".lock': File exists" in text


class ClaimError(RuntimeError):
    """The claim cannot be made or read; the message says why and what to do next."""


class ClaimContentionError(ClaimError):
    """Another command in this clone was updating the local claim refs at the same moment, and still was after the retries.

    Not offline and not origin's fault: someone else just wrote (a note, a renewal).  Said in those words, never "离线" (card 280).
    """


def lease_duration() -> timedelta:
    """How long a claim or a renewal holds: ``LEASE_HOURS``, or ``AUTO_PM_CLAIM_LEASE_SECONDS`` when that is set (1 second to four hours)."""

    raw = os.environ.get(LEASE_SECONDS_ENV, "").strip()
    if not raw:
        return timedelta(hours=LEASE_HOURS)
    try:
        seconds = int(raw)
    except ValueError:
        seconds = 0
    if not 1 <= seconds <= MAX_LEASE_SECONDS:
        raise ClaimError(f"{LEASE_SECONDS_ENV}={raw!r} 不能用：写成 1～{MAX_LEASE_SECONDS} 之间的整数秒")
    return timedelta(seconds=seconds)


def holder_problem(claim: Claim, owner: str, machine: str | None = None) -> str:
    """Why ``owner`` on ``machine`` is not the holder of ``claim`` ("" when they are).

    The owner name is what tells two agents apart; the machine name tells two computers apart when both run an agent of the
    same name (D-73).  Old claims that carry no machine (``?``) compare by owner alone, and so do cloud sessions, whose
    machine names are not unique but whose owner aliases are.
    """

    here = machine if machine is not None else socket.gethostname()
    if claim.owner != owner:
        return f"卡 {claim.card} 是 {claim.owner}@{claim.machine} 领的，不是 {owner}@{here}"
    if claim.machine not in {"", "?"} and claim.machine != here:
        return f"卡 {claim.card} 是 {claim.owner} 在另一台机器 {claim.machine} 上领的，这里是 {here}"
    return ""


@dataclass(frozen=True)
class Claim:
    card: str
    owner: str
    machine: str
    paths: tuple[str, ...]
    goal: str
    claimed_at: str
    commit: str
    status: str = ACTIVE_STATUS
    expires_at: str = ""
    renewed_at: str = ""  # the last *explicit* renewal; the keep-alive never writes it, so it cannot extend its own cap
    paths_added_at: str = ""  # the last time ``add_paths`` widened the claim; ``claimed_at`` and the lease stay as they were (D-125)
    integrity_error: str = ""  # non-empty when the commit JSON or required metadata failed validation (always fail-closed)
    # True only on the value a write (release, reclaim, renew, add-paths) returns after it really pushed a commit; never read
    # from the remote, so a command can say "nothing was written" truthfully (TD-SW008-397, TD-SW008-485).
    written: bool = field(default=False, compare=False)

    def state_problem(self) -> str:
        """Non-empty reason when this claim's status or UTC lease metadata cannot be trusted (fail-closed)."""

        if self.integrity_error:
            return self.integrity_error
        if self.status not in KNOWN_STATUSES:
            return f"未知占位状态 {self.status!r}（仅允许 active/released/reclaimed）"
        if self.status == ACTIVE_STATUS and _parse_aware_utc(self.expires_at) is None:
            return f"到期时间 expires_at={self.expires_at!r} 缺失、缺少时区偏移或格式非法"
        return ""

    @property
    def corrupted(self) -> bool:
        """True when payload JSON, status enum, or UTC lease metadata is invalid; corrupted claims are never free."""

        return bool(self.state_problem())

    def is_expired(self, now: datetime | None = None) -> bool:
        """True only for a structurally valid ``active`` claim whose verified UTC lease satisfies ``now_utc >= expires_at_utc``.

        Clock-skew boundary: expiration compares against the caller's UTC clock; callers with severely skewed system clocks
        cannot be distinguished locally, so leases are intentionally hours-long and remote pushes remain compare-and-swap.
        """

        if self.integrity_error or self.status != ACTIVE_STATUS:
            return False
        expires = _parse_aware_utc(self.expires_at)
        if expires is None:
            return False
        current = (now if now is not None else datetime.now(UTC)).astimezone(UTC)
        return current >= expires

    def is_free(self, now: datetime | None = None) -> bool:
        """Closed-enum occupancy check: only structurally valid ``released``/``reclaimed`` or verified UTC-expired ``active`` claims are free."""

        if self.integrity_error:
            return False
        if self.status in FREE_STATUSES:
            return True
        if self.status != ACTIVE_STATUS:
            return False
        return self.is_expired(now=now)

    @property
    def free(self) -> bool:
        """Released, reclaimed, or past its verified UTC lease; corrupted/unknown/unparseable claims always fail closed (False)."""

        return self.is_free()

    def age_days(self, now: datetime | None = None) -> int | None:
        then = _parse_aware_utc(self.claimed_at)
        if then is None:
            return None
        current = (now if now is not None else datetime.now(UTC)).astimezone(UTC)
        return max(0, (current - then).days)

    @property
    def stale(self) -> bool:
        return (self.age_days() or 0) > STALE_DAYS

    def label(self) -> str:
        return f"卡 {self.card}（{self.owner}@{self.machine}：{self.goal or '无说明'}）"

    def as_json(self) -> dict[str, object]:
        return {
            "card": self.card,
            "owner": self.owner,
            "machine": self.machine,
            "paths": list(self.paths),
            "goal": self.goal,
            "claimed_at": self.claimed_at,
            "age_days": self.age_days(),
            "stale": self.stale,
            "commit": self.commit,
            "status": self.status,
            "expires_at": self.expires_at,
            "free": self.free,
            "corrupted": self.corrupted,
            "state_error": self.state_problem(),
        }


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")  # lenient-decode: Git output only labels hints; one bad byte must not hide the other claims


def claim_overlap(first: Sequence[str], second: Sequence[str]) -> tuple[str, ...]:
    """Paths of ``first`` that sit inside or contain a path of ``second`` (a directory claim covers its files)."""

    hit: list[str] = []
    for path in first:
        if any(authority_path_covered(path, (other,)) or authority_path_covered(other, (path,)) for other in second):
            hit.append(path)
    return tuple(hit)


REQUIRE_CLAIM_ENV = "AUTO_PM_REQUIRE_CLAIM"


def claim_required() -> bool:
    """Whether ``pr open`` insists on a claim.  On by default (user, 2026-11-07); ``AUTO_PM_REQUIRE_CLAIM=0`` (or false/no/off) turns it off."""

    return os.environ.get(REQUIRE_CLAIM_ENV, "").strip().lower() not in {"0", "false", "no", "off"}


def claim_refusal(repo_root: str | Path, card: str, owner: str, machine: str | None = None) -> str:
    """Why ``owner`` may not open a PR for ``card`` (no active claim of theirs); "" when allowed or not required.

    Offline is "not verified", never a pretended pass or a hard stop on the network: the reason says so and refuses, because an
    unverified claim is exactly the collision this guards against.
    """

    if not claim_required():
        return ""
    try:
        claims = ClaimService(repo_root, machine=machine).all_claims()
    except ClaimError as error:
        return f"领卡占位未核实（{error}）；联网后再开 PR，或请用户决定"
    match = next((claim for claim in claims if claim.card == card), None)
    if match is not None and match.corrupted:
        return _corrupted_claim_message(match, "基于损坏占位开 PR")
    mine = match if match is not None and not match.free else None
    if mine is None:
        return f"卡 {card} 没有有效的领卡占位；先 `main.py claim open {card} --paths … --goal …`（占位过期或已放下的也要重领）"
    problem = holder_problem(mine, owner, machine)
    if problem:
        return f"{problem}；不能替别人的卡开 PR"
    return ""


def _claim_service_root(service: ClaimService) -> Path:
    return service._root


class ClaimService:
    def __init__(self, repo_root: str | Path, *, remote: str = "origin", machine: str | None = None) -> None:
        self._root = Path(repo_root).resolve()
        self._remote = remote
        self.keepalive_warnings: list[str] = []
        self._machine = machine or socket.gethostname()  # who "I" am as a computer: opens write it, release/renew compare it (D-73)

    # ── read ──────────────────────────────────────────────────────────

    def all_claims(self, *, fetch: bool = True) -> list[Claim]:
        """Every claim on the remote; with ``fetch`` False, the ones this clone already knows."""

        if fetch:
            self._fetch()
        refs = _decode(self._git(["for-each-ref", "--format=%(refname)%09%(objectname)", _LOCAL_REF]))
        claims: list[Claim] = []
        for line in refs.splitlines():
            ref, _, commit = line.partition("\t")
            card = ref[len(_LOCAL_REF):]
            body = _decode(self._git(["show", "-s", "--format=%B", commit]))
            claims.append(self._parse(card, commit, body))
        return sorted(claims, key=lambda claim: claim.card)

    @staticmethod
    def _parse(card: str, commit: str, body: str) -> Claim:
        def _corrupted(reason: str, *, status: str = CORRUPTED_STATUS, owner: str = "?", machine: str = "?", paths: tuple[str, ...] = (), goal: str = "", claimed_at: str = "", expires_at: str = "", renewed_at: str = "", paths_added_at: str = "") -> Claim:
            return Claim(
                card=card,
                owner=owner,
                machine=machine,
                paths=paths,
                goal=goal,
                claimed_at=claimed_at,
                commit=commit,
                status=status,
                expires_at=expires_at,
                renewed_at=renewed_at,
                paths_added_at=paths_added_at,
                integrity_error=reason,
            )

        if "\n" not in body:
            return _corrupted("占位提交缺少 JSON 载荷段")
        raw_json = body.split("\n", 1)[1].strip()
        if not raw_json:
            return _corrupted("占位提交 JSON 载荷为空")
        try:
            data = json.loads(raw_json)
        except json.JSONDecodeError as error:
            return _corrupted(f"占位提交 JSON 语法损坏：{error.msg}")
        if not isinstance(data, dict):
            return _corrupted(f"占位提交 JSON 顶层必须是对象，实际为 {type(data).__name__}")

        raw_owner = data.get("owner")
        if not isinstance(raw_owner, str) or not raw_owner.strip():
            return _corrupted("缺少有效的 owner 字段")
        raw_status = data.get("status")
        if not isinstance(raw_status, str) or not raw_status.strip():
            return _corrupted("缺少有效的 status 字段", owner=raw_owner.strip())
        raw_paths = data.get("paths")
        if not isinstance(raw_paths, list) or not all(isinstance(item, str) for item in raw_paths):
            return _corrupted("paths 字段必须为字符串列表", status=raw_status, owner=raw_owner.strip())

        optional_str_fields: dict[str, str] = {}
        defaults = {"machine": "?", "goal": "", "claimed_at": "", "expires_at": "", "renewed_at": "", "paths_added_at": ""}
        for key, default in defaults.items():
            value = data.get(key, default)
            if not isinstance(value, str):
                return _corrupted(
                    f"{key} 字段必须为字符串，实际为 {type(value).__name__}",
                    status=raw_status,
                    owner=raw_owner.strip(),
                    paths=tuple(raw_paths),
                )
            optional_str_fields[key] = value

        status = raw_status.strip()
        owner = raw_owner.strip()
        paths = tuple(raw_paths)
        integrity_error = ""
        if status not in KNOWN_STATUSES:
            integrity_error = f"未知占位状态 {status!r}（仅允许 active/released/reclaimed）"
        elif status == ACTIVE_STATUS and _parse_aware_utc(optional_str_fields["expires_at"]) is None:
            integrity_error = f"到期时间 expires_at={optional_str_fields['expires_at']!r} 缺失、缺少时区偏移或格式非法"

        return Claim(
            card=card,
            owner=owner,
            machine=optional_str_fields["machine"],
            paths=paths,
            goal=optional_str_fields["goal"],
            claimed_at=optional_str_fields["claimed_at"],
            commit=commit,
            status=status,
            expires_at=optional_str_fields["expires_at"],
            renewed_at=optional_str_fields["renewed_at"],
            paths_added_at=optional_str_fields["paths_added_at"],
            integrity_error=integrity_error,
        )

    # ── claim ─────────────────────────────────────────────────────────

    def reserve_number(self, *, goal: str, owner: str, machine: str | None = None) -> Claim:
        """Take the next free card number and nothing else (D-34): the claim holds no path, so it blocks no other card.

        The number is the remote branch ``claims/<NNN>``, created by a push the server accepts only once, so two computers can
        never be handed the same number.  Paths follow later with ``add_paths`` when the work starts.  The claim keeps the usual
        lease; once it runs out the number is free for a deliberate ``open <NNN>``, but ``auto`` never hands it out again.
        """

        if not goal.strip():
            raise ClaimError("领号必须写 --goal：一句话说明这个号用来做什么卡，别人看占位表才知道它是谁拿去做什么的")
        return self.open("auto", paths=(), goal=goal, owner=owner, machine=machine, allow_no_paths=True)

    @studio_action(_claim_service_root, ClaimError)
    def open(
        self,
        card: str,
        *,
        paths: Sequence[str],
        goal: str,
        owner: str,
        machine: str | None = None,
        allow_no_paths: bool = False,
    ) -> Claim:
        """Claim ``card`` (a name, or ``auto`` for the next free number); refuses when taken or when paths overlap a claim."""

        if not paths and not allow_no_paths:
            raise ClaimError("领卡必须写明要改的路径（--paths），否则无法判断两边会不会改同一批文件")
        if card != "auto" and not _CARD.match(card):
            raise ClaimError(f"卡号 `{card}` 不能用：只允许字母、数字、点、横线、下划线")
        if not owner.strip():
            raise ClaimError("领卡必须写明是谁（--as）")
        existing = self.all_claims()
        for other in existing:
            if other.free:
                continue
            if other.corrupted:
                if card != "auto" and other.card == card:
                    raise ClaimError(_corrupted_claim_message(other, "自动覆盖或重新领卡"))
                clash = claim_overlap(paths, other.paths)
                if clash:
                    raise ClaimError(
                        f"要改的路径与损坏占位存在重叠：{'、'.join(clash[:5])} ↔ {_corrupted_claim_message(other, '抢占重叠路径')}"
                    )
                continue
            if card != "auto" and other.card == card:
                raise ClaimError(f"卡 {card} 已被领走：{other.label()}，{other.claimed_at}；换一个卡号或找他确认")
            clash = claim_overlap(paths, other.paths)
            if clash:
                raise ClaimError(
                    f"要改的路径和别人的占位重叠：{'、'.join(clash[:5])} ↔ {other.label()}。"
                    "两边不能同时改同一批文件；等对方放下，或请用户决定"
                )
        attempts = AUTO_RETRIES if card == "auto" else 1
        taken = {claim.card for claim in existing}
        for _ in range(attempts):
            name = self._next_number(taken) if card == "auto" else card
            claim = self._create(name, paths, goal, owner, machine or self._machine, previous=self._tip(existing, name))
            if claim is not None:
                return claim
            taken.add(name)
            if card != "auto":
                break
            existing = self.all_claims()
            taken |= {item.card for item in existing}
        raise ClaimError(self._lost_race_message(card))

    def _lost_race_message(self, card: str) -> str:
        """The refusal for a lost same-name race: names the winner when the claim list can be read again, else says to look."""

        if card == "auto":  # there is no card called "auto": the numbers were taken by others every time
            return f"连续 {AUTO_RETRIES} 次领号都被别人抢先了（同时领的人太多）；没有写入任何占位，请稍后再运行一次"
        try:
            refreshed = self.all_claims()
        except ClaimError as error:
            return f"卡 {card} 推送被远端拒绝，且重连核对失败（{error}）；未覆盖远端占位，请恢复联网后执行 `claim list` 核对现场"
        match = next((claim for claim in refreshed if claim.card == card), None)
        if match is not None and match.corrupted:
            return _corrupted_claim_message(match, "自动覆盖远端变更")
        winner = match if match is not None and not match.free else None
        if winner is None:
            return f"卡 {card} 远端状态已变化（服务器拒绝了基于旧父提交的写入，未覆盖远端）；请先执行 `claim list` 核对最新状态"
        return f"卡 {card} 刚被别人领走：{winner.label()}，{winner.claimed_at}；换一个卡号或找他确认"

    @staticmethod
    def _tip(existing: Sequence[Claim], card: str) -> str:
        """The commit a free claim of the same name stands at (taken over on top of it); "" when the name is new."""

        return next((claim.commit for claim in existing if claim.card == card), "")

    def _commit(self, card: str, payload: dict[str, object], parent: str) -> str:
        tree = self._git(["mktree"], stdin=b"").decode().strip()
        message = f"claim {card}\n" + json.dumps(payload, ensure_ascii=False)
        arguments = ["-c", "user.name=claim", "-c", "user.email=claim@example.invalid", "commit-tree", tree, "-m", message]
        if parent:
            arguments += ["-p", parent]
        return self._git(arguments).decode().strip()

    def _create(
        self, card: str, paths: Sequence[str], goal: str, owner: str, machine: str, *, previous: str = ""
    ) -> Claim | None:
        now = datetime.now(UTC)
        payload: dict[str, object] = {
            "owner": owner,
            "machine": machine,
            "paths": list(paths),
            "goal": goal,
            "status": ACTIVE_STATUS,
            "claimed_at": now.isoformat(timespec="seconds"),
            "expires_at": (now + lease_duration()).isoformat(timespec="seconds"),
        }
        commit = self._commit(card, payload, previous)
        message = f"claim {card}\n" + json.dumps(payload, ensure_ascii=False)
        ref = f"{_CLAIM_REF}{card}"
        # Compare-and-swap: create only if absent (previous == ""), or take over only if the branch still stands at the free tip we saw.
        result = self._run(["push", f"--force-with-lease={ref}:{previous}", self._remote, f"{commit}:{ref}"])
        if result.returncode == 0:
            self._refresh_after_push(card)
            return self._parse(card, commit, message)
        text = _decode(result.stderr)
        if "stale info" in text or "rejected" in text or "already exists" in text:
            return None
        raise ClaimError(f"推占位分支失败，未领到卡：{text.strip() or '未知错误'}。离线时不能领卡（未核实就不当作领到）")

    def _next_number(self, taken: set[str]) -> str:
        numbers = [int(card) for card in taken if card.isdigit()]
        self._run(["fetch", self._remote, "main"])  # a stale origin/main would hand out a number main already uses
        listing = self._git(["ls-tree", "-r", "-z", "--name-only", f"refs/remotes/{self._remote}/main"], allow_failure=True)
        for line in _decode(listing or b"").split("\0"):
            found = _CARD_FILE.search(line)
            if found:
                numbers.append(int(found.group(1)))
        return f"{max(numbers, default=0) + 1:03d}"

    # ── release ───────────────────────────────────────────────────────

    @studio_action(_claim_service_root, ClaimError)
    def release(self, card: str, *, owner: str) -> bool:
        """Mark the holder's own claim released by pushing a commit on top of it (works where deleting a branch is refused).

        Returns True when a ``released`` commit was pushed, False when the claim was already released or reclaimed and
        nothing was written.  An ``active`` claim whose lease ran out is still written down as released (TD-SW008-397):
        an expired lease only stops it blocking others, it does not record that the holder let go.
        """

        for claim in self.all_claims():
            if claim.card == card:
                if claim.corrupted:
                    raise ClaimError(_corrupted_claim_message(claim, "自动放下占位"))
                problem = holder_problem(claim, owner, self._machine)
                if problem:
                    raise ClaimError(f"{problem}；别人的占位只由用户决定放不放")
                if claim.status in FREE_STATUSES:
                    return False  # already released or reclaimed: nothing to write
                payload: dict[str, object] = {
                    "owner": claim.owner,
                    "machine": claim.machine,
                    "paths": list(claim.paths),
                    "goal": claim.goal,
                    "status": "released",
                    "claimed_at": claim.claimed_at,
                    "expires_at": claim.expires_at,
                    "released_at": datetime.now(UTC).isoformat(timespec="seconds"),
                }
                commit = self._commit(card, payload, claim.commit)
                ref = f"{_CLAIM_REF}{card}"
                result = self._run(["push", f"--force-with-lease={ref}:{claim.commit}", self._remote, f"{commit}:{ref}"])
                if result.returncode != 0 and not self._landed(card, commit):
                    text = _decode(result.stderr).strip()
                    if "stale info" in text or "rejected" in text or "fetch first" in text:
                        raise ClaimError(
                            f"放下占位冲突：卡 {card} 远端父提交 {claim.commit[:12]} 已变化，已阻断覆盖并保留远端现场；"
                            f"请先执行 `claim list` 核对最新状态。git 原文：{text}"
                        )
                    raise ClaimError("放下占位没推成功：" + text)
                self._refresh_after_push(card)
                return True
        raise ClaimError(f"没有叫 {card} 的占位")

    # ── renew / reclaim ───────────────────────────────────────────────

    @studio_action(_claim_service_root, ClaimError)
    def renew(self, card: str, *, owner: str) -> Claim:
        """The holder says "still working": push a commit that moves ``expires_at`` to now + ``LEASE_HOURS`` (never shortens it)."""

        claim = self._find(card)
        if claim.corrupted:
            raise ClaimError(_corrupted_claim_message(claim, "续租占位"))
        problem = holder_problem(claim, owner, self._machine)
        if problem:
            raise ClaimError(f"{problem}；只有持有者能续租")
        if claim.free:
            raise ClaimError(f"卡 {card} 的占位已放下、被收回或已到期，不能续租；重新 `claim open {card} --paths … --goal …`")
        now = datetime.now(UTC)
        current_expires = _parse_aware_utc(claim.expires_at)
        if current_expires is None:  # pragma: no cover - guarded by claim.corrupted
            raise ClaimError(_corrupted_claim_message(claim, "续租占位"))
        next_expires = max(current_expires, now + lease_duration())
        payload = self._payload(claim, ACTIVE_STATUS)
        payload["expires_at"] = next_expires.isoformat(timespec="seconds")
        payload["renewed_at"] = now.isoformat(timespec="seconds")
        return self._push_on_top(claim, payload, "续租没推成功")

    @studio_action(_claim_service_root, ClaimError)
    def add_paths(self, card: str, *, owner: str, paths: Sequence[str]) -> Claim:
        """The holder widens the claim to more paths (D-125): the same overlap rule as ``open``, ``claimed_at`` and the lease unchanged.

        Without it a card that turns out to need one more file has to be released and opened again; that resets ``claimed_at``,
        so every commit already made falls before the claim and the gate refuses the PR.  Known limit: a path added now was not
        held when an earlier commit touched it, and the gate cannot see that.
        """

        if not paths:
            raise ClaimError("追加路径必须写明路径（--paths）")
        existing = self.all_claims()
        claim = next((item for item in existing if item.card == card), None)
        if claim is None:
            raise ClaimError(f"没有叫 {card} 的占位")
        if claim.corrupted:
            raise ClaimError(_corrupted_claim_message(claim, "追加占位路径"))
        problem = holder_problem(claim, owner, self._machine)
        if problem:
            raise ClaimError(f"{problem}；只有持有者能追加路径")
        if claim.free:
            raise ClaimError(f"卡 {card} 的占位已放下、被收回或已到期，不能追加路径；重新 `claim open {card} --paths … --goal …`")
        new = [path for path in dict.fromkeys(paths) if not authority_path_covered(path, claim.paths)]
        if not new:
            return claim  # everything is already inside the claim
        for other in existing:
            if other.card == card or other.free:
                continue
            clash = claim_overlap(new, other.paths)
            if clash:
                if other.corrupted:
                    raise ClaimError(
                        f"要追加的路径与损坏占位存在重叠：{'、'.join(clash[:5])} ↔ {_corrupted_claim_message(other, '抢占重叠路径')}"
                    )
                raise ClaimError(
                    f"要追加的路径和别人的占位重叠：{'、'.join(clash[:5])} ↔ {other.label()}。"
                    "两边不能同时改同一批文件；等对方放下，或请用户决定"
                )
        payload = self._payload(claim, ACTIVE_STATUS)
        payload["paths"] = [*claim.paths, *new]
        payload["paths_added_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        return self._push_on_top(claim, payload, "追加路径没推成功")

    def renew_held(self, owner: str, *, paths: Sequence[str]) -> list[Claim]:
        """Keep alive the live claims ``owner`` holds **that cover ``paths``** (the checkpointing Run's owned paths), as a side effect
        of work the agent does anyway (D-39 follow-up).

        Scoped on purpose: a checkpoint proves its own Run is alive, not every card the same owner name holds, so an
        empty ``paths`` renews nothing.  Capped: never past 12 h after the last explicit open or ``claim renew``
        (``renewed_at``); after that only an explicit renew keeps the claim.  Bounded: the fetch and the push give up
        after ``AUTO_RENEW_FETCH_SECONDS``.  A claim is only pushed again once less than half of the lease is left.
        Failures are recorded in ``keepalive_warnings`` and never raised -- this must not stop the command it rides on.
        Returns the claims that were actually renewed.
        """

        self.keepalive_warnings = []
        renewed: list[Claim] = []
        if not paths:
            return renewed
        failure: Exception | None = None
        try:
            self._fetch(timeout=AUTO_RENEW_FETCH_SECONDS)
        except Exception as error:  # noqa: BLE001 - keep-alive must never stop the command it rides on
            failure = error
        try:
            now = datetime.now(UTC)
            lease = lease_duration()
            live = [claim for claim in self.all_claims(fetch=False) if not claim.free and claim_overlap(claim.paths, paths)]
            mine = [claim for claim in live if not claim.corrupted and not holder_problem(claim, owner, self._machine)]
            # D-143: the same name on another computer is deliberately left alone, but say so, or the lease just runs out silently
            elsewhere = [
                claim
                for claim in live
                if not claim.corrupted and claim.owner == owner and holder_problem(claim, owner, self._machine)
            ]
            corrupted_overlap = [claim for claim in live if claim.corrupted]
        except Exception as error:  # noqa: BLE001 - same reason
            if failure is None:  # the fetch worked but the claims could not be read; with the fetch also down there is nothing known to warn about
                self.keepalive_warnings.append(f"领卡续租没做（{error}）；占位到期前请手动 `claim renew`")
            return renewed
        if failure is not None:
            # Say so only when there is something this checkpoint would have kept alive: a clone with no origin or no claims stays quiet.
            if mine:
                self.keepalive_warnings.append(f"领卡续租没做（读不到远程占位：{failure}）；占位到期前请手动 `claim renew`")
            return renewed
        for claim in corrupted_overlap:
            self.keepalive_warnings.append(_corrupted_claim_message(claim, "自动续租"))
        for claim in elsewhere:
            self.keepalive_warnings.append(
                f"领卡续租没做：{claim.label()} 是同一个名字在另一台机器 {claim.machine} 上领的，这里是 {self._machine}；请回领卡的那台机器续租，或确认这不是同一个对话"
            )
        for claim in mine:
            try:
                anchors = [parsed for raw in (claim.claimed_at, claim.renewed_at) if (parsed := _parse_aware_utc(raw)) is not None]
                if not anchors:
                    self.keepalive_warnings.append(f"{claim.label()} 缺少带时区的领卡/续租基准时间，已跳过自动续租；请核对原提交")
                    continue
                ceiling = max(anchors) + AUTO_RENEW_CAP
                if now >= ceiling:
                    self.keepalive_warnings.append(f"{claim.label()} 已满 12 小时自动续租上限，需要显式 `claim renew {claim.card}`")
                    continue
                current_expires = _parse_aware_utc(claim.expires_at)
                if current_expires is None:
                    self.keepalive_warnings.append(_corrupted_claim_message(claim, "自动续租"))
                    continue
                if current_expires > now + lease / 2:
                    continue
                next_expires = max(current_expires, min(now + lease, ceiling))
                payload = self._payload(claim, ACTIVE_STATUS)
                payload["expires_at"] = next_expires.isoformat(timespec="seconds")
                payload["auto_renewed_at"] = now.isoformat(timespec="seconds")
                renewed.append(self._push_on_top(claim, payload, "自动续租没推成功", timeout=AUTO_RENEW_FETCH_SECONDS))
            except Exception as error:  # noqa: BLE001 - same reason; the explicit `claim renew` still reports errors
                self.keepalive_warnings.append(f"{claim.label()} 自动续租没成功（{error}）；请手动 `claim renew {claim.card}`")
        return renewed

    @studio_action(_claim_service_root, ClaimError)
    def reclaim(self, card: str, *, by: str, reason: str, approval_ref: str) -> Claim:
        """Take a card back from a holder that went silent (D-39).  Only on the user's word: ``approval_ref`` must be ``user-confirmation:<where>``.

        Nothing is deleted: a commit marked ``reclaimed`` (who, why, when, on whose word) goes on top, so the history stays and the card is free.
        An ``active`` claim whose lease ran out is reclaimed the same way (TD-SW008-485): the user's word must be on record.  Only a
        claim that is already released or reclaimed is returned as it is, with ``written`` False.

        A claim still inside its lease is never reclaimed, with or without the user's word (G 工位止血 2, card 280): its holder
        opened, renewed or noted it within the last lease, so it is not silent, and a well-formed ``user-confirmation:`` written by
        an agent could otherwise take a card someone is working on.  Wait for the lease to run out, or the holder releases it.
        """

        if not reason.strip():
            raise ClaimError("收回占位必须写明原因（--reason）")
        # K6: the one definition of the user's words (8 characters or more, not written by an agent), as every approval uses.
        if problem := user_evidence_problem(approval_ref.strip()):
            raise ClaimError(f"收回别人的占位只听用户的：{problem}（--approval-evidence-ref）")
        claim = self._find(card)
        if claim.corrupted:
            raise ClaimError(_corrupted_claim_message(claim, "自动收回占位"))
        if claim.status in FREE_STATUSES:
            return claim  # already released or reclaimed: nothing to write
        if not claim.free:
            last = _decode(self._git(["show", "-s", "--format=%cI", claim.commit], allow_failure=True)).strip() or claim.claimed_at
            raise ClaimError(
                f"{claim.label()} 没到期（租到 {claim.expires_at}，最后动静 {last}）：没到期、有动静的占位谁都不能收，"
                "带不带用户原话都一样。等租期过了再收，或请持有人自己 `claim release`"
            )
        payload = self._payload(claim, "reclaimed")
        payload.update(
            {
                "reclaimed_by": by,
                "reclaimed_reason": reason.strip(),
                "reclaimed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "reclaimed_on": approval_ref,
            }
        )
        return self._push_on_top(claim, payload, "收回占位没推成功")

    def _find(self, card: str) -> Claim:
        for claim in self.all_claims():
            if claim.card == card:
                return claim
        raise ClaimError(f"没有叫 {card} 的占位")

    @staticmethod
    def _payload(claim: Claim, status: str) -> dict[str, object]:
        return {
            "owner": claim.owner,
            "machine": claim.machine,
            "paths": list(claim.paths),
            "goal": claim.goal,
            "status": status,
            "claimed_at": claim.claimed_at,
            "expires_at": claim.expires_at,
            **({"renewed_at": claim.renewed_at} if claim.renewed_at else {}),
            **({"paths_added_at": claim.paths_added_at} if claim.paths_added_at else {}),
        }

    def _push_on_top(self, claim: Claim, payload: dict[str, object], failure: str, *, timeout: float | None = None) -> Claim:
        commit = self._commit(claim.card, payload, claim.commit)
        ref = f"{_CLAIM_REF}{claim.card}"
        result = self._run(["push", f"--force-with-lease={ref}:{claim.commit}", self._remote, f"{commit}:{ref}"], timeout=timeout)
        if result.returncode != 0 and not self._landed(claim.card, commit):
            text = _decode(result.stderr).strip()
            if "stale info" in text or "rejected" in text or "fetch first" in text:
                raise ClaimError(
                    f"{failure}：卡 {claim.card} 远端父提交 {claim.commit[:12]} 已变化，已阻断覆盖并保留远端现场；"
                    f"请先执行 `claim list` 核对最新状态。git 原文：{text}"
                )
            raise ClaimError(f"{failure}：{text}")
        self._refresh_after_push(claim.card, timeout=timeout)
        return replace(self._parse(claim.card, commit, f"claim {claim.card}\n" + json.dumps(payload, ensure_ascii=False)), written=True)

    # ── git plumbing ──────────────────────────────────────────────────

    def _fetch(self, *, timeout: float | None = None, card: str = "") -> None:
        """Bring the local copies of the remote claims up to date.

        Two commands in one clone (two conversations writing notes at once) race for the same local ref locks; the loser's fetch
        fails with ``cannot lock ref`` although origin answered fine.  That is waited out and retried (``LOCK_RETRIES``).  When a
        lock on *another* card's ref is still held after that, a command about one ``card`` fetches only that card's ref -- the
        other card is none of its business.  Only a failure that is not a lock race is called offline (G 工位止血 1, card 280).
        """

        everything = ["fetch", "--prune", self._remote, f"+{_CLAIM_REF}*:{_LOCAL_REF}*"]
        text = ""
        for attempt in range(LOCK_RETRIES + 1):
            result = self._run(everything, timeout=timeout)
            if result.returncode == 0:
                return
            text = _decode(result.stderr).strip()
            if not _lock_race(text):
                raise ClaimError(f"无法读取远程占位（离线或没有 {self._remote}）：{text}")
            if card:
                one = self._run(["fetch", self._remote, f"+{_CLAIM_REF}{card}:{_LOCAL_REF}{card}"], timeout=timeout)
                if one.returncode == 0:
                    return
                text = _decode(one.stderr).strip() or text
                if not _lock_race(text):
                    raise ClaimError(f"无法读取远程占位（离线或没有 {self._remote}）：{text}")
            if attempt < LOCK_RETRIES:
                _sleep(min(0.2 * 2**attempt, 1.6))
        raise ClaimContentionError(
            f"别人刚记了一笔（本机的占位引用正被同一台电脑上的另一条命令更新），已重试 {LOCK_RETRIES} 次仍没读到；"
            f"不是断网，过一会儿原样再跑一次。git 原文：{text}"
        )

    def _landed(self, card: str, commit: str) -> bool:
        """True when origin's ``claims/<card>`` already points at ``commit`` (the push went through even if git reported a local error)."""

        result = self._run(["ls-remote", self._remote, f"{_CLAIM_REF}{card}"])
        return result.returncode == 0 and _decode(result.stdout).split("\t", 1)[0].strip() == commit

    def _refresh_after_push(self, card: str, *, timeout: float | None = None) -> None:
        """After a push that origin accepted, refresh the local copy; a failure here does not undo what origin already has."""

        try:
            self._fetch(timeout=timeout, card=card)
        except ClaimError as error:
            self.keepalive_warnings.append(f"卡 {card} 已经推上 {self._remote}，只是本机副本没刷新（{error}）；下次读占位时会补上")

    def _run(self, arguments: list[str], *, stdin: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
        return run_git_bounded(
            ["git", "-C", str(self._root), *arguments],
            default_timeout=timeout or GIT_TIMEOUT_SECONDS,
            error_cls=ClaimError,
            where=self._root,
            capture_output=True,
            check=False,
            input=stdin,
            env=clean_git_environment(),
        )

    def _git(self, arguments: list[str], *, allow_failure: bool = False, stdin: bytes | None = None) -> bytes:
        result = self._run(arguments, stdin=stdin)
        if result.returncode != 0:
            if allow_failure:
                return b""
            raise ClaimError("git " + " ".join(arguments[:2]) + " 失败：" + _decode(result.stderr).strip())
        return result.stdout
