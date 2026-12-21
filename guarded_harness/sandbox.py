"""限制可信 POSIX 工作区中的文件访问、命令参数和进程生命周期。

测试命令仍会以当前系统用户身份执行仓库代码。对不可信项目还需操作系统级隔离。
"""

from __future__ import annotations

import hashlib
import math
import os
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TypedDict


class SandboxError(Exception):
    """可返回给模型的策略或 I/O 错误。消息不应包含主机绝对路径和原始异常。"""

    def __init__(self, code: str, message: str) -> None:
        """保存用于程序判断的错误码和可展示的安全说明。"""
        super().__init__(message)
        self.code = code


class CommandResult(TypedDict):
    """保存进程退出码和合并输出，分别标记截断、超时及取消。"""

    exit_code: int
    output: str
    truncated: bool
    timed_out: bool
    cancelled: bool


_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
_REGULAR = os.O_NONBLOCK | os.O_NOFOLLOW | os.O_RDONLY
_PRIVATE = {
    "__pycache__",
    "venv",
    "node_modules",
    "secrets",
    "credentials",
    "credentials.json",
    "id_rsa",
    "id_ecdsa",
    "id_ed25519",
    "id_dsa",
    "secrets.json",
    "secrets.toml",
}
_PROTECTED = {
    "test",
    "tests",
    "testing",
    "fixtures",
    "fixture",
    "expected",
    "snapshots",
    "snapshot",
    "golden",
    "config",
    "settings",
    "pytest",
    "spec",
    "specs",
    "conftest.py",
    "setup.py",
    "noxfile.py",
    "sitecustomize.py",
    "usercustomize.py",
}


def _private(name: str) -> bool:
    """判断单个路径分量是否属于隐藏目录、凭据、缓存或不可打印的文件名。"""
    lower = name.casefold()
    return (
        not name.isprintable()
        or lower.startswith(".")
        or lower in _PRIVATE
        or lower.endswith((".key", ".pem", ".p12", ".pfx", ".env", ".pyc"))
    )


def _business_source(relative: Path) -> bool:
    """检查相对路径及文件名，排除测试、配置、夹具和非 Python 文件。"""
    for part in relative.parts:
        name = part.casefold()
        tokens = name.replace("-", "_").replace(".", "_").split("_")
        if name in _PROTECTED or _PROTECTED.intersection(tokens):
            return False
    return relative.suffix == ".py"


class Sandbox:
    """在执行时重新核对根目录及路径，按操作者预先声明的参数运行命令。"""

    def __init__(
        self,
        root: Path,
        commands: dict[str, list[str]],
        writable: tuple[str, ...] = ("src",),
        *,
        max_file_bytes: int = 1_048_576,
        max_output_bytes: int = 65_536,
        env_allowlist: tuple[str, ...] = (),
    ) -> None:
        """固定工作区根目录的身份及命令参数，并设置访问范围。

        commands 将可信别名映射到固定参数数组。writable 限制可修改的业务源码范围。
        文件和输出上限以字节计，必须为正。只向子进程额外传递 env_allowlist 列出的变量。
        """
        self.root = Path(root).resolve(strict=True)
        self._identity = self.root.stat()
        if max_file_bytes < 1 or max_output_bytes < 1:
            raise ValueError("byte limits must be positive")
        self._writable = tuple(Path(name) for name in writable)
        self.max_file_bytes = max_file_bytes
        self.max_output_bytes = max_output_bytes
        self._commands: dict[str, tuple[str, ...]] = {}
        for name, argv in commands.items():
            if (
                not isinstance(argv, list)
                or not argv
                or not all(isinstance(arg, str) and "\x00" not in arg for arg in argv)
                or not argv[0]
            ):
                raise SandboxError("BAD_COMMAND", "commands require a fixed argument list")
            self._commands[name] = tuple(argv)
        self._env_allowlist = env_allowlist

    @contextmanager
    def _root_fd(self) -> Iterator[int]:
        """打开并验证原工作区目录，退出时关闭描述符。目录被替换时拒绝操作。"""
        try:
            directory = os.open(self.root, _DIRECTORY)
            try:
                if not os.path.samestat(os.fstat(directory), self._identity):
                    raise SandboxError("ROOT_CHANGED", "workspace directory changed")
                yield directory
            finally:
                os.close(directory)
        except OSError as exc:
            raise SandboxError("PATH_DENIED", "workspace path unavailable or unsafe") from exc

    @contextmanager
    def _checked(self, path: str, write: bool) -> Iterator[tuple[int, str, int]]:
        """逐级打开目录，向调用者提供父目录描述符、末级名称及文件权限。

        路径必须相对于工作区。读取要求文件存在，写入允许在已存在的授权目录中新建。
        调用方必须在上下文结束前完成访问，路径不合法或目标不安全时抛出 SandboxError。
        """
        if (
            not path
            or not path.isprintable()
            or "\\" in path
            or any(part in ("", ".", "..") for part in path.split("/"))
        ):
            raise SandboxError("PATH_DENIED", "expected a relative workspace path")
        relative = Path(path)
        if any(_private(part) for part in relative.parts):
            raise SandboxError("PATH_DENIED", "sensitive or internal path")
        if write and not (
            _business_source(relative) and any(relative.is_relative_to(p) for p in self._writable)
        ):
            raise SandboxError("WRITE_DENIED", "outside writable source scope")

        # 预检与实际执行之间路径可能被替换，逐层固定父目录并拒绝跟随符号链接。
        with self._root_fd() as root:
            parent = os.dup(root)
            try:
                for component in relative.parts[:-1]:
                    child = os.open(component, _DIRECTORY, dir_fd=parent)
                    os.close(parent)
                    parent = child
                leaf = relative.name
                mode = 0o600
                try:
                    info = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    if not write:
                        raise SandboxError("NOT_FOUND", "file does not exist") from None
                else:
                    _check_regular(info)
                    mode = info.st_mode & 0o777
                yield parent, leaf, mode
            finally:
                os.close(parent)

    def validate_path(self, path: str, *, write: bool = False) -> Path:
        """在调度前预检路径并返回绝对路径。实际读写时仍须通过 read 或 write 再次校验。"""
        with self._checked(path, write):
            return self.root / path

    def read(self, path: str) -> str:
        """读取完整的 UTF-8 文本。文件过大、编码错误或目标不再安全时拒绝返回内容。"""
        with self._checked(path, False) as (parent, name, _):
            with os.fdopen(os.open(name, _REGULAR, dir_fd=parent), "rb") as stream:
                _check_regular(os.fstat(stream.fileno()))
                data = stream.read(self.max_file_bytes + 1)
            if len(data) > self.max_file_bytes:
                raise SandboxError("TOO_LARGE", "file exceeds byte limit")
            try:
                return data.decode("utf-8")
            except UnicodeError:
                raise SandboxError("INVALID_TEXT", "expected UTF-8 text") from None

    def write(self, path: str, content: str) -> None:
        """先写入同目录临时文件并同步，再以原子替换提交完整源码。

        content 是整个文件的新内容。提交前会复核类型、权限范围和字节上限。
        此方法不处理审批或业务检查点，调用前必须先持久化写入意图。
        """
        with self._checked(path, True) as (parent, name, mode):
            try:
                data = content.encode("utf-8")
            except UnicodeError:
                raise SandboxError("INVALID_TEXT", "expected UTF-8 text") from None
            if len(data) > self.max_file_bytes:
                raise SandboxError("TOO_LARGE", "file exceeds byte limit")
            tmp = ".write-" + secrets.token_hex(16)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fchmod(fd, mode)
                    os.fsync(fd)
                os.replace(tmp, name, src_dir_fd=parent, dst_dir_fd=parent)
            except BaseException:
                with suppress(FileNotFoundError):
                    os.unlink(tmp, dir_fd=parent)
                raise

    def snapshot(self) -> dict[str, str]:
        """遍历可访问的普通文件，返回相对路径与内容摘要的映射，忽略链接、缓存和敏感路径。"""
        files: dict[str, str] = {}

        def visit(directory: int, prefix: str) -> None:
            """以当前目录描述符为起点递归收集文件摘要，prefix 只用于拼接相对路径。"""
            for name in sorted(os.listdir(directory)):
                if _private(name):
                    continue
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                path = prefix + name
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(name, _DIRECTORY, dir_fd=directory)
                    try:
                        visit(child, path + "/")
                    finally:
                        os.close(child)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    with os.fdopen(os.open(name, _REGULAR, dir_fd=directory), "rb") as stream:
                        _check_regular(os.fstat(stream.fileno()))
                        files[path] = hashlib.file_digest(stream, "sha256").hexdigest()

        with self._root_fd() as root:
            visit(root, "")
        return files

    def validate_command(self, name: str) -> list[str]:
        """按完整别名查找白名单并返回参数副本。未知别名触发 COMMAND_DENIED。"""
        if not isinstance(name, str) or name not in self._commands:
            raise SandboxError("COMMAND_DENIED", "command is not allowlisted")
        return list(self._commands[name])

    def run(
        self,
        name: str,
        *,
        timeout: float = 120,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> CommandResult:
        """启动独立进程组并返回执行结果，命令参数完全由白名单决定。

        timeout 以秒计，cancelled 回调返回 True 时中止运行。超时或取消时清理进程组，
        通过结果标志区分两种情况。输出超限时保留开头与结尾，便于查看失败和汇总。
        非法配置或启动失败抛出 SandboxError，命令自身失败通过 exit_code 返回。
        """
        argv = self.validate_command(name)
        if timeout <= 0 or not math.isfinite(timeout):
            raise SandboxError("BAD_TIMEOUT", "expected a finite positive timeout")
        if cancelled():
            return CommandResult(
                exit_code=-1, output="", truncated=False, timed_out=False, cancelled=True
            )
        env = {
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }
        env.update({k: os.environ[k] for k in self._env_allowlist if k in os.environ})
        deadline = time.monotonic() + timeout
        with self._root_fd():
            try:
                process = subprocess.Popen(
                    argv,
                    cwd=self.root,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as exc:
                raise SandboxError("COMMAND_FAILED", "could not start test command") from exc
        data = bytearray()
        limit = self.max_output_bytes
        truncated = timed_out = was_cancelled = False
        assert process.stdout is not None
        with process.stdout, selectors.DefaultSelector() as poll:
            try:
                poll.register(process.stdout, selectors.EVENT_READ)
                while poll.get_map() or process.poll() is None:
                    if cancelled():
                        was_cancelled = True
                        break
                    left = deadline - time.monotonic()
                    if left <= 0:
                        timed_out = True
                        break
                    if poll.select(min(left, 0.05)):
                        chunk = os.read(process.stdout.fileno(), 65_536)
                        if not chunk:
                            poll.unregister(process.stdout)
                            continue
                        data.extend(chunk)
                        # 同时保留开头的失败上下文和末尾的 pytest 汇总。
                        if len(data) > limit:
                            truncated = True
                            del data[limit // 2 : len(data) - (limit - limit // 2)]
            finally:
                # 即使回调抛错或主进程先退出，也要清理同组的剩余子进程。
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        return CommandResult(
            exit_code=process.returncode,
            output=data.decode("utf-8", errors="ignore"),
            truncated=truncated,
            timed_out=timed_out,
            cancelled=was_cancelled,
        )


def _check_regular(info: os.stat_result) -> None:
    """拒绝非普通文件和链接数不为一的目标，避免经硬链接访问其他路径。"""
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SandboxError("PATH_DENIED", "expected a regular file with a single link")
