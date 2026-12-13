"""Explicit, anonymous download of the selected official portable archive."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

from auto_pm.application.core.github_integration import github_preference
from auto_pm.application.core.update_check_service import (
    MAX_RESPONSE_BYTES,
    OFFICIAL_RELEASE_TAG_PREFIX,
    OFFICIAL_REPO,
    PORTABLE_ZIP_NAME,
    ReleaseAsset,
    UpdateCheckResult,
    is_trusted_release_url,
    parse_semver,
    verified_asset,
)

_CHUNK = 4 * 1024 * 1024
_API = f"/repos/{OFFICIAL_REPO}/releases"
_ACTIVE = threading.Lock()


class DownloadError(Exception):
    """Only fixed diagnostics may cross the UI boundary."""


def _require(condition: bool, reason: str = "invalid response") -> None:
    if not condition:
        raise DownloadError(reason)


@dataclass(frozen=True)
class DownloadProgress:
    stage: str = "metadata"
    completed: int = 0
    total: int = 0
    reused: int = 0
    mode: str = ""


def _redirect(location: str) -> str:
    _require(location.isascii() and all(32 < ord(c) < 127 for c in location))
    parsed = urlsplit(location)
    _require(
        parsed.scheme == "https"
        and parsed.netloc == "release-assets.githubusercontent.com"
        and not parsed.fragment
        and bool(
            re.fullmatch(r"/github-production-release-asset/[0-9]+/[a-zA-Z0-9_-]+", parsed.path)
        ),
        "untrusted redirect",
    )
    return parsed.path + ("?" + parsed.query if parsed.query else "")


def _connect(host: str, timeout: float) -> http.client.HTTPConnection:
    return http.client.HTTPSConnection(host, timeout=timeout)


def _safe_path(path: Path) -> os.stat_result:
    info = path.lstat()
    _require(
        not stat.S_ISLNK(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
        "unsafe path",
    )
    return info


def _directory(path: Path) -> tuple[int, int]:
    _require(
        path.is_absolute() and ".." not in path.parts and not path.drive.startswith("\\\\"),
        "unsafe directory",
    )
    for part in (*reversed(path.parents), path):
        info = _safe_path(part)
        _require(stat.S_ISDIR(info.st_mode), "unsafe directory")
    return info.st_dev, info.st_ino


def _file_identity(path: Path) -> tuple[int, int]:
    info = _safe_path(path)
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe temporary file")
    return info.st_dev, info.st_ino


@dataclass(frozen=True)
class DownloadResult:
    path: Path
    mode: str
    reused_bytes: int
    retries: int


class _RetryError(Exception):
    def __init__(self, delay: float = 0.2):
        self.delay = delay


def _lock_part(file: BinaryIO) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


class ReleaseDownload:
    """One user-selected task. Call run on a background thread, again to resume.

    protected_roots must include all managed project and ledger locations known
    to the caller. A failed identity check requires explicit discard before restart.
    """

    etag: str
    hashes: dict[str, str]
    asset: ReleaseAsset
    file: BinaryIO
    _remaining: int
    _next: float
    _blocked_until: float
    retries: int

    def __init__(
        self,
        control_root: Path,
        destination: Path,
        selected: UpdateCheckResult,
        *,
        protected_roots: tuple[Path, ...],
        connections: int = 2,
        bytes_per_second: int = 0,
        timeout: float = 1800,
        retries: int = 2,
    ):
        _require(
            connections in (1, 2)
            and bytes_per_second >= 0
            and 0 < timeout <= 86400
            and 0 <= retries <= 5,
            "invalid limits",
        )
        self.root = control_root
        self.destination = destination
        self.target = destination / PORTABLE_ZIP_NAME
        self.selected = selected
        self.protected = (
            control_root,
            Path(sys.executable).parent,
            Path(__file__).resolve().parents[3],
            *protected_roots,
        )
        self.connections = connections
        self.rate = bytes_per_second
        self.timeout = timeout
        self.max_retries = retries
        self._mutex = threading.Lock()
        self._stop = threading.Event()
        self.progress = DownloadProgress()
        self.cleanup = "unconfirmed"
        self._cancel = False
        self._owned = False
        self._generation = ""
        self._state_id: tuple[int, int] | None = None
        self._handles: set[http.client.HTTPConnection] = set()
        self._sockets: set[socket.socket] = set()
        self._scratch = destination / ".sw008-download"
        self._state = self._scratch / "state.json"
        self._part = self._scratch / "archive.part"

    def pause(self) -> None:
        self._stop.set()
        with self._mutex:
            for stream in self._sockets:
                with suppress(OSError):
                    stream.shutdown(socket.SHUT_RDWR)
            for connection in self._handles:
                if connection.sock is not None:
                    with suppress(OSError):
                        connection.sock.shutdown(socket.SHUT_RDWR)

    def cancel(self) -> None:
        self._cancel = True
        self.pause()
        if self._owned and _ACTIVE.acquire(blocking=False):
            try:
                with suppress(OSError, DownloadError):
                    self._discard_paused()
            finally:
                _ACTIVE.release()

    def _report(self, stage: str, count: int, mode: str) -> None:
        self.progress = DownloadProgress(stage, count, self.asset.size, self.reused, mode)

    def _check(self) -> None:
        _require(not self._stop.is_set(), "stopped")
        _require(time.monotonic() < self._deadline, "timeout")
        _require(github_preference(self.root) is not False, "offline")

    def _wait_until(self, until: float) -> None:
        while True:
            self._check()
            remaining = until - time.monotonic()
            if remaining <= 0:
                return
            self._stop.wait(min(remaining, 0.15))

    def _charge(self, count: int) -> None:
        with self._mutex:
            _require(self._remaining >= count, "traffic budget")
            if self.rate:
                self._next = max(self._next, time.monotonic()) + count / self.rate
            until = self._next
        self._wait_until(until)

    @contextmanager
    def _response(
        self, path: str, headers: dict[str, str], *, binary: bool
    ) -> Iterator[http.client.HTTPResponse]:
        host = "api.github.com"
        for hop in range(4):
            self._wait_until(self._blocked_until)
            connection = _connect(host, min(10, self._deadline - time.monotonic()))
            stream = None
            with self._mutex:
                self._handles.add(connection)
            try:
                self._check()
                connection.request(
                    "GET",
                    path,
                    headers={
                        "User-Agent": "SW008-Cockpit",
                        "Accept-Encoding": "identity",
                        "Accept": "application/octet-stream"
                        if binary
                        else "application/vnd.github+json",
                        **headers,
                    },
                )
                stream = connection.sock
                if stream is not None:
                    with self._mutex:
                        self._sockets.add(stream)
                self._check()
                with connection.getresponse() as response:
                    self._check()
                    if response.status == 429:
                        value = response.getheader("Retry-After", "1")
                        delay = (
                            int(value)
                            if value.isdigit()
                            else parsedate_to_datetime(value).timestamp() - time.time()
                        )
                        with self._mutex:
                            self._blocked_until = max(
                                self._blocked_until, time.monotonic() + max(1, delay)
                            )
                        raise _RetryError()
                    if response.status in (502, 503, 504):
                        raise _RetryError()
                    if response.status in (301, 302, 303, 307, 308):
                        _require(binary and hop < 3, "redirect refused")
                        path = _redirect(response.getheader("Location", ""))
                        host = "release-assets.githubusercontent.com"
                        continue
                    _require(
                        response.getheader("Content-Encoding", "identity").lower() == "identity"
                    )
                    _require(
                        not (
                            response.getheader("Transfer-Encoding")
                            and response.getheader("Content-Length")
                        )
                    )
                    yield response
                    return
            finally:
                connection.close()
                with self._mutex:
                    self._handles.discard(connection)
                    if stream is not None:
                        self._sockets.discard(stream)

    def _metadata(self) -> ReleaseAsset:
        selected = self.selected
        tag = selected.release_url.removeprefix(OFFICIAL_RELEASE_TAG_PREFIX)
        latest = parse_semver(tag)
        current = parse_semver(selected.current_version)
        _require(
            selected.status == "update_available"
            and selected.has_update
            and is_trusted_release_url(selected.release_url)
            and tag.isascii()
            and latest is not None
            and current is not None
            and latest > current
            and selected.latest_version == ".".join(map(str, latest))
            and re.fullmatch("[a-f0-9]{64}", selected.zip_sha256) is not None,
            "check release again",
        )
        with self._response(f"{_API}/tags/{tag}", {}, binary=False) as response:
            _require(response.status == 200, "metadata unavailable")
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            _require(len(raw) <= MAX_RESPONSE_BYTES)
            asset = verified_asset(json.loads(raw), tag, selected.zip_sha256)
            if asset is None or (selected.asset is not None and asset != selected.asset):
                raise DownloadError("asset changed")
            return asset

    def _read(self, response: http.client.HTTPResponse, size: int) -> Iterator[bytes]:
        length = response.getheader("Content-Length")
        _require(length is None or length == str(size), "size mismatch")
        remaining = size
        while remaining:
            count = min(remaining, 65536)
            self._charge(count)
            data = response.read(count)
            with self._mutex:
                self._remaining -= len(data)
                _require(self._remaining >= 0, "traffic budget")
            if not data or (length is not None and len(data) < count):
                raise _RetryError()
            remaining -= len(data)
            yield data
        _require(not response.read(1), "oversized body")

    def _fetch(self, offset: int, *, single: bool = False) -> tuple[str, bytes]:
        end = min(offset + _CHUNK, self.asset.size) - 1
        headers = {} if single else {"Range": f"bytes={offset}-{end}"}
        if self.etag:
            headers["If-Range"] = self.etag
        while True:
            try:
                with self._response(
                    f"{_API}/assets/{self.asset.asset_id}", headers, binary=True
                ) as response:
                    if response.status == 200 and not self.etag and offset == 0:
                        _require(response.getheader("Content-Range") is None)
                        self._report("transfer", 0, "single")
                        self.file.seek(0)
                        for data in self._read(response, self.asset.size):
                            self._guard()
                            self.file.write(data)
                            self._report("transfer", self.file.tell(), "single")
                        return "single", b""
                    _require(response.status == 206 and not single, "range refused")
                    _require(
                        response.getheader("Content-Range")
                        == f"bytes {offset}-{end}/{self.asset.size}",
                        "range changed",
                    )
                    tag = response.getheader("ETag", "")
                    if self.etag:
                        _require(tag == self.etag, "validator changed")
                    elif not re.fullmatch(r'"[a-zA-Z0-9._:-]{1,128}"', tag):
                        return "fallback", b""
                    return tag, b"".join(self._read(response, end - offset + 1))
            except (
                _RetryError,
                ConnectionError,
                TimeoutError,
                http.client.IncompleteRead,
            ) as error:
                self._check()
                with self._mutex:
                    _require(self.retries < self.max_retries, "retry budget")
                    self.retries += 1
                self._wait_until(
                    time.monotonic() + (error.delay if isinstance(error, _RetryError) else 0.2)
                )

    def _guard(self) -> None:
        self._check()
        _require(
            _directory(self.destination) == self._dest_id
            and _directory(self._scratch) == self._scratch_id
            and _file_identity(self._part) == self._file_id,
            "target changed",
        )
        _require(not os.path.lexists(self.target), "target exists")

    def _save(self, offset: int, data: bytes) -> None:
        self._guard()
        self.file.seek(offset)
        self.file.write(data)
        self.file.flush()
        os.fsync(self.file.fileno())
        self.hashes[str(offset)] = hashlib.sha256(data).hexdigest()
        self._write_state()
        self._report("transfer", self._completed(), "range")

    def _completed(self) -> int:
        return sum(min(_CHUNK, self.asset.size - int(k)) for k in self.hashes)

    def _write_state(self) -> None:
        record = {
            "generation": self._generation,
            "asset": asdict(self.asset),
            "etag": self.etag,
            "chunks": self.hashes,
            "identity": self._file_id,
            "chunk_size": _CHUNK,
        }
        self._guard()
        tmp = tempfile.NamedTemporaryFile(
            dir=self._scratch, delete=False, mode="w", encoding="ascii"
        )
        staged = Path(tmp.name)
        identity = _file_identity(staged)
        try:
            with tmp:
                json.dump(record, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
            self._guard()
            _require(_file_identity(staged) == identity, "state replaced")
            if self._state_id is not None:
                _require(_file_identity(self._state) == self._state_id, "state replaced")
            else:
                _require(not os.path.lexists(self._state), "state exists")
            os.replace(staged, self._state)
            self._state_id = identity
        finally:
            with suppress(OSError, DownloadError):
                if (
                    _directory(self._scratch) == self._scratch_id
                    and _file_identity(staged) == identity
                ):
                    staged.unlink()

    def _transfer(self) -> str:
        if not self.etag:
            tag, data = self._fetch(0)
            if tag == "fallback":
                self._fetch(0, single=True)
                return "single-no-validator"
            if tag == "single":
                return tag
            self.etag = tag
            self._save(0, data)

        offsets = iter(i for i in range(0, self.asset.size, _CHUNK) if str(i) not in self.hashes)
        with ThreadPoolExecutor(max_workers=self.connections) as pool:
            pending: dict[Future[tuple[str, bytes]], int] = {}
            try:
                while True:
                    while len(pending) < self.connections:
                        offset = next(offsets, None)
                        if offset is None:
                            break
                        pending[pool.submit(self._fetch, offset)] = offset
                    if not pending:
                        return "range"
                    done, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        _, data = future.result()
                        self._save(pending.pop(future), data)
            finally:
                if pending:
                    self.pause()

    def _validate_folder(self) -> None:
        identity = _directory(self.destination)
        _require(getattr(self, "_dest_id", identity) == identity, "target changed")
        self._dest_id = identity
        for root in self.protected:
            _require(
                not self.destination.resolve().is_relative_to(root.resolve()), "protected directory"
            )
        _require(
            not any(p.name.lower() in {".git", ".auto-pm"} for p in self.destination.parents)
            and self.destination.name.lower() not in {".git", ".auto-pm"},
            "protected directory",
        )
        _require(not os.path.lexists(self.target), "target exists")

    def _restore(self, file: BinaryIO, info: os.stat_result, *, live: bool) -> None:
        _require(_file_identity(self._state) == self._state_id, "state replaced")
        _require(self._state.stat().st_size <= 128 * 1024)
        state = json.loads(self._state.read_bytes())
        _require(
            isinstance(state, dict)
            and isinstance(state.get("chunks"), dict)
            and isinstance(state.get("etag"), str)
            and isinstance(state.get("generation"), str),
            "checkpoint damaged",
        )
        _require(
            state["asset"] == asdict(self.asset) and state["chunk_size"] == _CHUNK,
            "asset changed",
        )
        self.etag = state["etag"]
        _require(bool(re.fullmatch(r'"[a-zA-Z0-9._:-]{1,128}"', self.etag)))
        _require(
            list(self._file_id) == state["identity"] and info.st_size <= self.asset.size,
            "temporary file replaced",
        )
        for offset in range(0, self.asset.size, _CHUNK):
            if live:
                self._check()
            expected = state["chunks"].get(str(offset))
            if expected:
                file.seek(offset)
                size = min(_CHUNK, self.asset.size - offset)
                data = file.read(size)
                if len(data) == size and hashlib.sha256(data).hexdigest() == expected:
                    self.hashes[str(offset)] = expected
                    self.reused += size
        if self.selected.asset is not None:
            _require(
                self.reused > 0
                and state["chunks"] == self.hashes
                and re.fullmatch("[a-f0-9]{32}", state["generation"]) is not None,
                "checkpoint damaged",
            )

    def inspect_checkpoint(self) -> int:
        """Called on a fresh task before offering resume. No traffic or ownership transfer."""
        _require(not self._owned and self.selected.asset is not None, "check release again")
        assert self.selected.asset is not None
        self.asset = self.selected.asset
        self._validate_folder()
        if not os.path.lexists(self._scratch):
            return 0
        self._scratch_id = _directory(self._scratch)
        self._file_id = _file_identity(self._part)
        self._state_id = _file_identity(self._state)
        self.reused = 0
        self.hashes = {}
        with self._part.open("r+b") as file:
            _lock_part(file)
            info = os.fstat(file.fileno())
            _require(os.path.samestat(info, _safe_path(self._part)), "temporary file replaced")
            self._restore(file, info, live=False)
        return self.reused

    def _probe_resume(self) -> None:
        # Even a complete checkpoint must prove that the server still honors If-Range.
        self._remaining += 1
        with self._response(
            f"{_API}/assets/{self.asset.asset_id}",
            {"Range": "bytes=0-0", "If-Range": self.etag},
            binary=True,
        ) as response:
            _require(
                response.status == 206
                and response.getheader("Content-Range") == f"bytes 0-0/{self.asset.size}"
                and response.getheader("ETag") == self.etag,
                "validator changed",
            )
            _require(len(b"".join(self._read(response, 1))) == 1, "range changed")

    def _prepare(self, resume: bool) -> BinaryIO:
        self.hashes = {}
        self.etag = ""
        self.reused = 0
        _require(_directory(self.destination) == self._dest_id, "target changed")
        if not resume:
            self._scratch.mkdir(mode=0o700)
        self._scratch_id = _directory(self._scratch)
        try:
            file = self._part.open("r+b" if resume else "x+b")
        except OSError:
            if not resume and _directory(self._scratch) == self._scratch_id:
                with suppress(OSError):
                    self._scratch.rmdir()
            raise
        locked = False
        try:
            _lock_part(file)
            info = os.fstat(file.fileno())
            self._file_id = info.st_dev, info.st_ino
            locked = True
            self._guard()
            if resume:
                self._restore(file, info, live=True)
                if self.selected.asset is not None:
                    self._probe_resume()
                self._report("transfer", self.reused, "range")
            _require(
                shutil.disk_usage(self.destination).free >= self.asset.size - self.reused,
                "insufficient space",
            )
            self._guard()
            self._generation = secrets.token_hex(16)
            if resume:
                # Revoke earlier owners even if this run stops before saving another piece.
                self._write_state()
            self._owned = True
            return file
        finally:
            if not self._owned:
                try:
                    if locked and not resume and os.fstat(file.fileno()).st_size == 0:
                        with suppress(OSError, DownloadError):
                            self._remove_locked(file, published=False)
                finally:
                    file.close()

    def _remove_locked(self, file: BinaryIO, published: bool) -> None:
        info = os.fstat(file.fileno())
        if (
            (info.st_dev, info.st_ino) != self._file_id
            or _directory(self.destination) != self._dest_id
            or _directory(self._scratch) != self._scratch_id
            or not os.path.samestat(info, _safe_path(self._part))
            or info.st_nlink != (2 if published else 1)
        ):
            return
        if self._state_id is None:
            if os.path.lexists(self._state):
                return
        else:
            if (
                _file_identity(self._state) != self._state_id
                or self._state.stat().st_size > 128 * 1024
            ):
                return
            try:
                record = json.loads(self._state.read_bytes())
            except (ValueError, RecursionError):
                return
            if not isinstance(record, dict) or record.get("generation") != self._generation:
                return
            self._state.unlink()
        # A resume requires a live state file. Windows refuses unlink of an
        # open CRT handle, so retire the generation under lock before closing.
        if sys.platform == "win32":
            file.close()
            if not os.path.samestat(info, _safe_path(self._part)):
                return
        self._part.unlink()
        self._owned = False
        self._scratch.rmdir()
        if _directory(self.destination) == self._dest_id:
            try:
                self._scratch.lstat()
            except FileNotFoundError:
                self.cleanup = "cleaned"

    def _discard_paused(self) -> None:
        if not self._owned or _directory(self.destination) != self._dest_id:
            return
        if _directory(self._scratch) != self._scratch_id:
            return
        info = _safe_path(self._part)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != self._file_id:
            return
        with self._part.open("r+b") as file:
            _lock_part(file)
            self._remove_locked(file, published=False)

    def cleanup_status(self) -> str:
        """Inspect only after the worker stopped. Never infer cleanup from cancel()."""
        try:
            if getattr(self, "_dest_id", None) != _directory(self.destination):
                return "unknown"
            try:
                self._scratch.lstat()
            except FileNotFoundError:
                return "cleaned" if self.cleanup == "cleaned" else "empty"
        except (OSError, DownloadError):
            return "unknown"
        return "residual"

    def _watch(self, finished: threading.Event) -> None:
        while not finished.wait(0.1):
            if time.monotonic() >= self._deadline or github_preference(self.root) is False:
                self.pause()
                return

    def _run(self, resume: bool) -> DownloadResult:
        self._next = self._blocked_until = 0.0
        self.retries = 0
        self._check()
        self._validate_folder()
        if resume:
            _directory(self._scratch)
            _file_identity(self._part)
            _file_identity(self._state)
        _require(
            os.path.lexists(self._scratch) == resume,
            "explicit resume or clean destination required",
        )
        self.asset = self._metadata()
        self._remaining = self.asset.size + self.max_retries * _CHUNK
        self._check()
        _require(_directory(self.destination) == self._dest_id, "target changed")
        if resume:
            _directory(self._scratch)
        else:
            _require(
                shutil.disk_usage(self.destination).free >= self.asset.size, "insufficient space"
            )
        self._state_id = _file_identity(self._state) if resume else None
        published = False
        self.file = self._prepare(resume)
        try:
            mode = self._transfer()
            self._guard()
            self._report("verifying", self.asset.size, mode)
            self.file.flush()
            os.fsync(self.file.fileno())
            _require(self.file.seek(0, os.SEEK_END) == self.asset.size, "size mismatch")
            self.file.seek(0)
            written = os.fstat(self.file.fileno())
            digest = hashlib.sha256()
            while data := self.file.read(_CHUNK):
                self._check()
                digest.update(data)
            _require(digest.hexdigest() == self.asset.digest, "digest mismatch")
            if self.selected.asset is not None:
                _require(self._metadata() == self.asset, "asset changed")
            self._guard()
            verified = os.fstat(self.file.fileno())
            _require(
                verified.st_size == self.asset.size and verified.st_mtime_ns == written.st_mtime_ns,
                "temporary file changed",
            )
            self._check()
            os.link(self._part, self.target)
            published = True
            _require(os.path.samestat(verified, _safe_path(self.target)), "target changed")
            return DownloadResult(self.target, mode, self.reused, self.retries)
        except DownloadError as error:
            if str(error) in {
                "range refused",
                "validator changed",
                "range changed",
                "digest mismatch",
                "invalid response",
                "oversized body",
                "size mismatch",
            }:
                self._cancel = True
            raise
        finally:
            try:
                if published or self._cancel or self._state_id is None:
                    with suppress(OSError, DownloadError):
                        self._remove_locked(self.file, published)
            finally:
                self.file.close()

    def run(self, *, resume: bool = False) -> DownloadResult:
        """Blocking. Only a caller explicitly choosing resume may reuse checked ranges."""
        _require(_ACTIVE.acquire(blocking=False), "busy")
        try:
            _require(not self._cancel, "cancelled")
            if resume and (self._owned or self.selected.asset is None):
                if (
                    self._stop.is_set()
                    and self.selected.asset is None
                    and not self._owned
                    and not os.path.lexists(self._scratch)
                ):
                    resume = False
                self._stop.clear()
            _require(not self._stop.is_set(), "stopped")
            self.progress = DownloadProgress()
            self._owned = False
            try:
                self._deadline = time.monotonic() + self.timeout
                finished = threading.Event()
                watcher = threading.Thread(target=self._watch, args=(finished,), daemon=True)
                watcher.start()
                try:
                    return self._run(resume)
                finally:
                    finished.set()
                    watcher.join()
            except DownloadError as error:
                raise DownloadError(str(error)) from None
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                OverflowError,
                RecursionError,
                http.client.HTTPException,
            ):
                pass
            raise DownloadError("download unavailable")
        finally:
            _ACTIVE.release()
