"""Prepare the repository's pinned, workspace-local MinGit distribution."""

from __future__ import annotations

import hashlib
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

from linux_dev_env import DevEnvError

CACHE_NAME = ".sw008-dev-tools"
SETUP_GIT = r"py -3.12 -B scripts\windows_dev_env.py setup"


@dataclass(frozen=True)
class MinGitPin:
    url: str
    filename: str
    version: str
    sha256: str


def read_pin(root: Path) -> MinGitPin:
    """Use the existing release asset pin without changing the packaging workflow."""
    script = (root / "packaging/windows/build.ps1").read_text(encoding="utf-8")
    urls = re.findall(
        r"^\$gitUrl = '(https://github\.com/git-for-windows/git/releases/download/v"
        r"(\d+\.\d+\.\d+\.windows\.\d+)/(MinGit-(\d+\.\d+\.\d+\.\d+)-64-bit\.zip))'$",
        script, re.MULTILINE,
    )
    hashes = re.findall(r"^\$gitSha = '([a-f0-9]{64})'$", script, re.MULTILINE)
    if len(urls) != 1 or len(hashes) != 1:
        raise DevEnvError("无法确认打包脚本中唯一的官方 MinGit x64 下载地址和 SHA-256。")
    url, version, filename, archive_version = urls[0]
    if version.replace(".windows", "") != archive_version:
        raise DevEnvError("打包脚本中的 MinGit 发布版本与 ZIP 文件名不匹配。")
    return MinGitPin(url, filename, version, hashes[0])


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _entries(archive: ZipFile) -> list[str]:
    seen = set()
    files = []
    for entry in archive.infolist():
        name = entry.filename.removesuffix("/")
        path = PurePosixPath(name)
        if (not path.parts or path.is_absolute() or path.as_posix() != name or ".." in path.parts
                or "\\" in name or ":" in name or name.casefold() in seen
                or stat.S_ISLNK(entry.external_attr >> 16)):
            raise DevEnvError(f"MinGit ZIP 包含无法安全解压的条目：{entry.filename}")
        seen.add(name.casefold())
        if not entry.is_dir():
            files.append(name)
    return files


def _real_path(path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise DevEnvError(f"MinGit 缓存含重定向路径，请改用干净检出：{path}")


def _check_archive(path: Path, pin: MinGitPin) -> None:
    _real_path(path)
    if not path.is_file() or file_sha256(path) != pin.sha256:
        raise DevEnvError(f"MinGit ZIP 缺失或 SHA-256 不匹配。请从官方发布页取得 {pin.filename}。")


def _verify_cache(target: Path, pin: MinGitPin) -> Path:
    source = target / pin.filename
    tree = target / "git"
    _real_path(tree)
    _check_archive(source, pin)
    with ZipFile(source) as archive:
        files = set(_entries(archive))
        actual: set[str] = set()
        for directory, dirs, names in tree.walk():
            for name in (*dirs, *names):
                _real_path(directory / name)
            actual.update((directory / name).relative_to(tree).as_posix() for name in names)
        if files != actual:
            raise DevEnvError("MinGit 解压目录存在新增或缺失文件。请保留该目录并在干净检出中重新准备。")
        for name in sorted(files):
            with archive.open(name) as expected:
                if hashlib.sha256(expected.read()).hexdigest() != file_sha256(tree / name):
                    raise DevEnvError(f"MinGit 解压文件与已验证的 ZIP 不符：{name}")
    git = tree / "cmd" / "git.exe"
    if not git.is_file():
        raise DevEnvError("已验证的 MinGit 缺少 cmd/git.exe。")
    return git


def prepare_mingit(root: Path, *, create: bool, local_archive: Path | None = None) -> tuple[Path, MinGitPin]:
    """Only setup stages a fresh extract. Check and verify read the cached copy offline."""
    pin = read_pin(root)
    cache = root / CACHE_NAME
    target = cache / pin.filename.removesuffix(".zip")
    for directory in (cache, target):
        _real_path(directory)
    if not target.exists():
        if not create:
            raise DevEnvError(f"尚未准备固定版本的 MinGit。请运行 {SETUP_GIT}。")
        cache.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="mingit-", dir=cache) as temporary:
            staged = Path(temporary) / "prepared"
            staged.mkdir()
            source = staged / pin.filename
            if local_archive is None:
                try:
                    with urlopen(pin.url, timeout=60) as response, source.open("xb") as output:
                        shutil.copyfileobj(response, output)
                except URLError as error:
                    raise DevEnvError(
                        f"下载官方 MinGit 失败：{error}。可用 setup --mingit-archive 提供已下载的官方 ZIP。"
                    ) from error
            else:
                shutil.copyfile(local_archive, source)
            _check_archive(source, pin)
            try:
                with ZipFile(source) as archive:
                    _entries(archive)
                    archive.extractall(staged / "git")
            except BadZipFile as error:
                raise DevEnvError("已固定摘要的 MinGit ZIP 无法解压。") from error
            if not (staged / "git" / "cmd" / "git.exe").is_file():
                raise DevEnvError("官方 MinGit ZIP 缺少 cmd/git.exe。")
            try:
                staged.rename(target)
            except FileExistsError:
                # Another setup may have prepared the same pin. Verify its bytes before using it.
                _real_path(target)
    return _verify_cache(target, pin), pin
