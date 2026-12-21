"""The user's approval PIN: evidence of a human approval that an agent cannot produce (gap 9).

Before this, every command-line approval only checked the *format* of its evidence (``user-confirmation:`` plus 8
characters) and that the approver name had no "agent"/"model" in it; an agent typing the user's name and an invented
reference was accepted.  A terminal check (``pm sign-risk``) does not close that either: an agent can open a pseudo
terminal and clear its own environment markers.  What an agent does not have is a secret only the user knows.

- The user sets an approval PIN once (``pm approver-pin init``, in their own terminal).  Only a salted scrypt verifier is
  written to the one registry selected for the original control root.
- The verifier counts only once it is **committed**: it is always read from Git ``HEAD`` of the control root, never from
  the working tree.  An agent that edits or replaces the file changes nothing until a commit, and that commit is a visible
  change of the approver key (audit item).
- With a committed verifier, a scope approval and a final acceptance need the PIN, on every entrance (``pm approve``,
  ``pm accept``, the cockpit buttons, the thin SDK).  The approver name and the evidence reference then come from the
  verified key, not from the caller.  A wrong PIN writes nothing; five wrong PINs in a row lock approvals for 15 minutes.
- Without a committed verifier the old format check still applies (rollout: the user's first commit switches it on),
  but only when that is provably so; anything unreadable refuses (see ``committed_state``).

The PIN is read from an interactive terminal only (hidden input).  It is never an option, an environment variable or a
file, so an agent has no channel to pass one it was told; it must never ask the user for it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from auto_pm.contracts.planning_workflow import HumanProofReadiness
from auto_pm.infrastructure import native_registry
from auto_pm.infrastructure.git_timeout import run_git_bounded

REGISTRY_RELATIVE_PATH = native_registry.OLD
SCHEMA_VERSION = "approvers.v1"
NATIVE_UNENROLLED = "个人工程当前没有已提交登记，审批暂停。请本人先核对原控制根及登记历史。"
UNVERIFIED_SOURCE = (
    "登记来源待核。若来源冲突、当前构建不支持该布局、历史不完整或无法核验，请本人核对原控制根及原登记，勿覆盖。"
)
MIN_PIN_LENGTH = 10
MAX_FAILURES = 5
LOCKOUT = timedelta(minutes=15)
# scrypt cost for a new verifier: about 64 MiB and a fraction of a second, so a guessed PIN costs the same for anyone.
SCRYPT_N = 2**16
SCRYPT_R = 8
SCRYPT_P = 1
_MIN_SCRYPT_N = 2**10
_FAILURES_RELATIVE_PATH = ".auto-pm/cache/approval-pin-failures.json"  # ignored by Git, like every runtime cache


class ApprovalProofError(RuntimeError):
    """The approval carries no valid user PIN; nothing was written."""


@dataclass(frozen=True)
class ApproverKey:
    approver: str
    salt: str
    verifier: str
    n: int
    r: int
    p: int
    created_at: str

    @property
    def key_id(self) -> str:
        return hashlib.sha256(f"{self.salt}:{self.verifier}".encode()).hexdigest()[:12]

    def to_json(self) -> dict[str, object]:
        return {
            "approver": self.approver,
            "key_id": self.key_id,
            "salt": self.salt,
            "verifier": self.verifier,
            "n": self.n,
            "r": self.r,
            "p": self.p,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ApprovalProof:
    """What a verified PIN yields: the approver it belongs to and a reference that names the key and the subject."""

    approver: str
    key_id: str
    evidence_ref: str


def pin_problem(pin: str) -> str:
    """Why a new PIN is too weak ('' when it is acceptable)."""

    if len(pin) < MIN_PIN_LENGTH:
        return f"批准口令至少 {MIN_PIN_LENGTH} 位"
    if pin.isdigit():
        return "批准口令不能全是数字（加几个字母）"
    if pin != pin.strip():
        return "批准口令首尾不能有空格"
    return ""


def _derive(pin: str, salt: str, n: int, r: int, p: int) -> str:
    return hashlib.scrypt(
        pin.encode("utf-8"), salt=bytes.fromhex(salt), n=n, r=r, p=p, dklen=32, maxmem=256 * n * r + 2**24
    ).hex()


def make_key(approver: str, pin: str, *, n: int = SCRYPT_N, now: datetime | None = None) -> ApproverKey:
    """A new verifier for ``approver``; the PIN itself is not kept."""

    approver = approver.strip()
    if not approver:
        raise ApprovalProofError("批准人名字不能为空")
    problem = pin_problem(pin)
    if problem:
        raise ApprovalProofError(problem)
    salt = secrets.token_hex(16)
    return ApproverKey(
        approver=approver,
        salt=salt,
        verifier=_derive(pin, salt, n, SCRYPT_R, SCRYPT_P),
        n=n,
        r=SCRYPT_R,
        p=SCRYPT_P,
        created_at=(now or datetime.now(UTC)).isoformat(),
    )


def registry_text(keys: list[ApproverKey]) -> str:
    payload = {"schema_version": SCHEMA_VERSION, "approvers": [key.to_json() for key in keys]}
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def parse_registry(text: str) -> list[ApproverKey]:
    try:
        payload = json.loads(text)
        if payload.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("schema_version")
        keys = []
        for item in payload["approvers"]:
            key = ApproverKey(
                approver=str(item["approver"]).strip(),
                salt=str(item["salt"]),
                verifier=str(item["verifier"]),
                n=int(item["n"]),
                r=int(item["r"]),
                p=int(item["p"]),
                created_at=str(item.get("created_at", "")),
            )
            bytes.fromhex(key.salt)
            bytes.fromhex(key.verifier)
            if not key.approver or key.n < _MIN_SCRYPT_N or key.n & (key.n - 1) or key.r < 1 or key.p < 1:
                raise ValueError("key")
            keys.append(key)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ApprovalProofError(f"批准人登记文件 {REGISTRY_RELATIVE_PATH} 格式无效，所有批准一律拒绝") from error
    if not keys:
        raise ApprovalProofError(f"批准人登记文件 {REGISTRY_RELATIVE_PATH} 里没有批准人，所有批准一律拒绝")
    return keys


class ApprovalProofService:
    """Reads the committed approver verifiers of one control root and turns a typed PIN into approval evidence."""

    def __init__(self, workspace_root: str | Path) -> None:
        self._root = Path(workspace_root).resolve()

    def _origin(self) -> str | None:
        try:
            return native_registry.origin(self._root, self._git)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            raise ApprovalProofError(UNVERIFIED_SOURCE) from error

    @property
    def registry_relative_path(self) -> str:
        return native_registry.NEW if self._origin() else REGISTRY_RELATIVE_PATH

    @property
    def registry_path(self) -> Path:
        return self._root / self.registry_relative_path

    @staticmethod
    def _decode(content: str, origin: str | None) -> list[ApproverKey]:
        if origin is None:
            return parse_registry(content)
        try:
            record = json.loads(content)
            if (
                not isinstance(record, dict)
                or record.get("schema_version") != "approvers.personal.v1"
                or record.get("origin") != origin
                or record.keys() - {"schema_version", "approvers", "origin", "studio_owner_key_id"}
            ):
                raise ValueError("origin")
            record["schema_version"] = SCHEMA_VERSION
            keys = parse_registry(json.dumps(record))
            if (
                record["approvers"] != [key.to_json() for key in keys]
                or any(len(key.salt) != 32 or len(key.verifier) != 64 for key in keys)
            ):
                raise ValueError("incomplete")
            return keys
        except (ValueError, ApprovalProofError) as error:
            raise ApprovalProofError("新建个人工程的登记不完整或不属于原工程。") from error

    def _native_head(self, origin: str) -> tuple[str, list[ApproverKey]]:
        def read(*args: str) -> bytes:
            result = self._git("--no-lazy-fetch", "--no-replace-objects", *args)
            if args[0] == "rev-parse" and result.returncode == 1 and not result.stderr:
                raise ApprovalProofError(NATIVE_UNENROLLED)
            if result.returncode or result.stderr:
                raise ApprovalProofError("新建个人工程的原提交无法核验，审批暂停。")
            return result.stdout

        head = read("rev-parse", "--verify", "-q", "HEAD^{commit}").decode("ascii").strip()
        path = native_registry.NEW
        blob = read("rev-parse", "--verify", "-q", f"{head}:{path}").decode("ascii").strip()
        if read("ls-tree", "-z", head, "--", path) != f"100644 blob {blob}\t{path}\0".encode():
            raise ApprovalProofError("新建个人工程登记文件类型无法核验。")
        content = read("cat-file", "blob", blob).decode("utf-8")
        keys = self._decode(content, origin)
        if self._origin() != origin or read("rev-parse", "--verify", "HEAD^{commit}") != (head + "\n").encode():
            raise ApprovalProofError("读取期间工程或批准登记发生变化。")
        return content, keys

    def committed_keys(self) -> list[ApproverKey] | None:
        """The verifiers in Git HEAD, or None only when the PIN was provably never set up (the old format check).

        Fails closed (audit 72, high-1): anything that keeps the committed file from being read - an inherited
        ``GIT_DIR``, no ``git`` on PATH, a HEAD that points nowhere, a repository that is not this root - refuses every
        approval instead of falling back.  So does a registry that exists in the working tree but not in HEAD, or one
        that ever existed in the history but is gone from HEAD: once switched on, the PIN cannot be switched off by
        moving HEAD or deleting the file.
        """

        keys, problem = self.committed_state()
        if problem:
            raise ApprovalProofError(problem)
        return keys

    def committed_studio_owner(self) -> ApproverKey:
        """A single enrolled owner, or the unique key designated by the same committed policy."""
        keys = self.committed_keys()
        if not keys:
            raise ApprovalProofError("尚未登记本人口令；可保留私人草稿。受管营业须先在原控制根登记并提交批准口令。")
        try:
            origin = self._origin()
            if origin:
                content, confirmed = self._native_head(origin)
            else:
                shown = self._git("show", f"HEAD:{REGISTRY_RELATIVE_PATH}")
                content = shown.stdout.decode("utf-8")
                confirmed = parse_registry(content) if not shown.returncode else []
            if confirmed != keys:
                raise ApprovalProofError("已提交的工作室负责人登记在核验期间变化。")
            registry = json.loads(content)
            if "studio_owner_key_id" not in registry and len(keys) == 1:
                return keys[0]
            selected = [key for key in keys if key.key_id == registry.get("studio_owner_key_id")]
            if len(selected) == 1:
                return selected[0]
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            raise ApprovalProofError("无法核验已提交的工作室负责人登记。") from error
        raise ApprovalProofError("多人登记须在原 Git 审批登记中提交唯一的 studio_owner_key_id。")

    def committed_state(self) -> tuple[list[ApproverKey] | None, str]:
        """(keys or None, '') when the state is clear; (None, reason) when approvals must be refused."""

        keys, problem, _ = self._read_policy()
        return keys, problem

    def _read_policy(self) -> tuple[list[ApproverKey] | None, str, bool]:
        """Read the same policy for signing and display. Mark failures from an enclosing root."""
        enclosing = next((parent for parent in self._root.parents if (parent / ".git").exists()), None)
        if enclosing is not None:
            # A folder below a repository (e.g. ``-w <control root>/0100_PLC自动化``) must not shed the PIN that
            # repository enforces, whether or not the folder has a .git of its own (a planted ``git init`` or gitlink
            # file would otherwise stop the search; audit 72 re-reviews).  Found on the file system, so a missing git
            # cannot hide it; the enclosing repository's own check walks further up in turn.
            keys, problem = ApprovalProofService(enclosing).committed_state()
            if keys is not None or problem:
                return None, (
                    f"批准口令由上级仓库 {enclosing} 管着，这一步必须在控制根运行（-w/--control-root 指向它），"
                    "不能用它的子目录当工作区"
                    + (f"；{problem}" if problem else "")
                ), True
        keys, problem = self._local_committed_state()
        return keys, problem, False

    def _local_committed_state(self) -> tuple[list[ApproverKey] | None, str]:
        try:
            origin = self._origin()
            if origin:
                return self._native_head(origin)[1], ""
        except ApprovalProofError as error:
            return None, str(error)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None, "无法核验已提交的个人工程登记。"
        if not (self._root / ".git").exists():
            # Not inside any PIN-enforcing Git working tree (a scratch workspace): there is no committed file to read.
            return None, ""
        refuse = f"读不到 Git 里已提交的批准人登记文件（{REGISTRY_RELATIVE_PATH}），为安全起见所有批准一律拒绝："
        try:
            top = self._git("rev-parse", "--show-toplevel")
            if top.returncode != 0 or Path(top.stdout.decode("utf-8").strip()).resolve() != self._root:
                return None, refuse + "Git 仓库不是这个控制根"
            head = self._git("rev-parse", "--verify", "-q", "HEAD^{commit}")
            if head.returncode != 0:
                refs = self._git("for-each-ref", "--count=1")
                if refs.returncode == 0 and not refs.stdout.strip() and not (self._root / REGISTRY_RELATIVE_PATH).exists():
                    return None, ""  # a brand-new repository with no commit yet
                return None, refuse + "HEAD 不指向任何提交"
            listed = self._git("ls-tree", "--name-only", "HEAD", "--", REGISTRY_RELATIVE_PATH)
            if listed.returncode != 0:
                return None, refuse + "git ls-tree 出错"
            if not listed.stdout.strip():
                if (self._root / REGISTRY_RELATIVE_PATH).exists():
                    return None, (
                        f"批准人登记文件 {REGISTRY_RELATIVE_PATH} 还没提交（或已被移出 HEAD）；"
                        "请先提交它，提交前所有批准一律拒绝"
                    )
                ever = self._git("rev-list", "-n", "1", "--all", "--", REGISTRY_RELATIVE_PATH)
                if ever.returncode != 0:
                    return None, refuse + "git rev-list 出错"
                if ever.stdout.strip():
                    return None, refuse + "批准口令曾经启用过，现在 HEAD 里却没有登记文件"
                return None, ""
            shown = self._git("show", f"HEAD:{REGISTRY_RELATIVE_PATH}")
            if shown.returncode != 0:
                return None, refuse + "git show 出错"
        except ApprovalProofError as error:
            return None, refuse + str(error)
        except (OSError, subprocess.SubprocessError) as error:
            return None, refuse + f"无法运行 git（{type(error).__name__}）"
        except UnicodeDecodeError:
            return None, refuse + "Git 输出的路径不是合法 UTF-8"
        try:
            return parse_registry(shown.stdout.decode("utf-8")), ""
        except ApprovalProofError as error:
            return None, str(error)
        except UnicodeDecodeError:
            return None, refuse + "登记文件不是合法 UTF-8"

    def _git(self, *arguments: str) -> subprocess.CompletedProcess[bytes]:
        """git in this root only: inherited GIT_* variables (GIT_DIR, GIT_WORK_TREE, ...) could point it elsewhere."""

        environment = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
        return run_git_bounded(
            ["git", "-c", "core.fsmonitor=false", "-C", str(self._root), *arguments],
            default_timeout=30.0,
            error_cls=ApprovalProofError,
            where=self._root,
            capture_output=True,
            check=False,
            env=environment,
        )

    def cockpit_readiness(self, *, detailed: bool = True) -> HumanProofReadiness:
        """Disclose where the user can act, never a verifier, PIN or approval reference."""
        keys, problem, enclosing = self._read_policy()
        if detailed:
            from auto_pm.application.core.approval_registry_diagnostics import policy_guidance

            reason = policy_guidance(self, keys, problem, enclosing)
        else:
            boundary = "营业状态请另查，Agent 开工须另有本工程的明确工单批准。"
            if enclosing:
                reason = "审批暂不可用。请本人在原控制根核查上级工程的审批规则。" + boundary
            elif problem:
                reason = (
                    "审批暂不可用。请本人在原控制根核查本工程已提交的审批登记，详细原因可在体检报告、"
                    "登记窗口或 pm approver-pin status 查看。" + boundary
                )
            elif keys is not None:
                reason = "已启用批准口令，须由本人输入。" + boundary
            else:
                reason = ""
        if problem:
            return HumanProofReadiness(
                status="BLOCKED",
                reason=reason,
                issue="ENCLOSING_POLICY" if enclosing else "LOCAL_POLICY",
            )
        if keys is not None:
            return HumanProofReadiness(status="PIN_REQUIRED", reason=reason)
        return HumanProofReadiness(status="LEGACY_CONFIRMATION", reason=reason)

    def enforced(self) -> bool:
        return self.committed_keys() is not None

    def working_keys(self) -> list[ApproverKey]:
        """The verifiers in the working tree file (what ``init`` edits before the user commits it)."""

        origin = self._origin()
        path = self._root / (native_registry.NEW if origin else REGISTRY_RELATIVE_PATH)
        if not path.is_file():
            return []
        return self._decode(path.read_text(encoding="utf-8"), origin)

    def write_working_keys(self, keys: list[ApproverKey]) -> Path:
        origin = self._origin()
        path = self._root / (native_registry.NEW if origin else REGISTRY_RELATIVE_PATH)
        content = registry_text(keys)
        if path.is_file():
            previous = json.loads(path.read_text(encoding="utf-8"))
            if "studio_owner_key_id" in previous:
                payload = json.loads(content)
                payload["studio_owner_key_id"] = previous["studio_owner_key_id"]
                content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if origin:
            from auto_pm.application.core.approval_registry_diagnostics import inspect_registration

            state = inspect_registration(self, *self._read_policy())
            if state.kind not in ("first", "ready"):
                raise ApprovalProofError("请先由本人核对原登记及暂存区，勿覆盖。")
            payload = json.loads(content)
            payload.update(schema_version="approvers.personal.v1", origin=origin)
            content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            self._decode(content, origin)
            if self._origin() != origin:
                raise ApprovalProofError("个人工程身份在登记期间变化。")
        path.parent.mkdir(parents=True, exist_ok=True)
        if origin and state.kind == "first":
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(content)
        else:
            path.write_text(content, encoding="utf-8", newline="\n")
        return path

    # ------------------------------------------------------------------ verification
    def attest(self, pin: str, *, purpose: str, subject: str, now: datetime | None = None) -> ApprovalProof:
        """Verify ``pin`` against the committed verifiers; refuse when none is committed (callers decide that case)."""

        keys = self.committed_keys()
        if keys is None:
            raise ApprovalProofError("还没有提交批准口令（pm approver-pin init 后要提交登记文件）")
        moment = now or datetime.now(UTC)
        self._refuse_when_locked(moment)
        if not pin:
            raise ApprovalProofError(
                "已启用批准口令：这一步必须由用户本人输入批准口令"
                "（批准范围用 main.py pm approve，最终验收用 main.py pm accept，命令或驾驶舱会提示输入）。"
                "agent 不得索要或代填口令"
            )
        for key in keys:
            if hmac.compare_digest(_derive(pin, key.salt, key.n, key.r, key.p), key.verifier):
                self._clear_failures()
                digest = hashlib.sha256(f"{purpose}\n{subject}".encode()).hexdigest()[:16]
                return ApprovalProof(
                    approver=key.approver,
                    key_id=key.key_id,
                    evidence_ref=f"user-confirmation:pin-{key.key_id}-{purpose}-{digest}",
                )
        left = self._record_failure(moment)
        if left <= 0:
            raise ApprovalProofError(f"批准口令错误；已连续错 {MAX_FAILURES} 次，批准锁定 15 分钟")
        raise ApprovalProofError(f"批准口令错误（再错 {left} 次锁定 15 分钟）；未写入任何内容")

    def resolve(
        self, *, pin: str, approver: str, evidence_ref: str, purpose: str, subject: str
    ) -> tuple[str, str]:
        """(approver, evidence reference) to record for one human approval.

        Without a committed verifier: the caller's values, unchanged (they still go through the old format check).
        With one: the verified key's approver and a PIN reference; a caller-supplied approver must be that same person.
        """

        if self.committed_keys() is None:
            return approver, evidence_ref
        proof = self.attest(pin, purpose=purpose, subject=subject)
        if approver.strip() and approver.strip() != proof.approver:
            raise ApprovalProofError(f"批准口令属于 {proof.approver}，与填写的批准人 {approver.strip()} 不一致")
        return proof.approver, proof.evidence_ref

    def require(self, *, pin: str, purpose: str, subject: str) -> ApprovalProof | None:
        """A proof when a verifier is committed (refusing without a valid PIN), None otherwise."""

        if self.committed_keys() is None:
            return None
        return self.attest(pin, purpose=purpose, subject=subject)

    # ------------------------------------------------------------------ wrong-PIN lockout
    @property
    def _failures_path(self) -> Path:
        return self._root / _FAILURES_RELATIVE_PATH

    def _failures(self) -> dict[str, object]:
        try:
            data = json.loads(self._failures_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _refuse_when_locked(self, now: datetime) -> None:
        until = str(self._failures().get("locked_until", ""))
        if until:
            try:
                locked_until = datetime.fromisoformat(until)
            except ValueError:
                return
            if now < locked_until:
                raise ApprovalProofError(
                    f"批准口令连续输错 {MAX_FAILURES} 次，锁定到 {locked_until.astimezone().strftime('%H:%M')}（本机时间）"
                )

    def _record_failure(self, now: datetime) -> int:
        data = self._failures()
        raw = data.get("count", 0)
        count = (raw if isinstance(raw, int) else 0) + 1
        record: dict[str, object] = {"count": count, "last_failure": now.isoformat()}
        if count >= MAX_FAILURES:
            record = {"count": 0, "locked_until": (now + LOCKOUT).isoformat(), "last_failure": now.isoformat()}
        try:
            self._failures_path.parent.mkdir(parents=True, exist_ok=True)
            self._failures_path.write_text(json.dumps(record), encoding="utf-8")
        except OSError:
            pass
        return MAX_FAILURES - count

    def _clear_failures(self) -> None:
        try:
            self._failures_path.unlink(missing_ok=True)
        except OSError:
            pass
