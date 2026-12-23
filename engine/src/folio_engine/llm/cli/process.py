"""The only place that starts a provider's program.

Which programs: a fixed list of names, looked up in known folders and checked
before use. Never a path, a flag or a command that came from a request or from
a book. The book's text travels through stdin or a private file, never as an
argument (other users can list those), and never through a shell.
"""

import asyncio
import contextlib
import json
import logging
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ..provider import ProviderError

log = logging.getLogger(__name__)

WINDOWS = sys.platform == "win32"
MAX_OUTPUT = 8 * 1024 * 1024
MAX_INPUT = 4 * 1024 * 1024
KEEP_STDERR = 64 * 1024

# What a program needs to find its own settings, the network and a language.
# Anything else, FOLIO_TOKEN and other services' keys included, stays here.
_ENV = ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
        "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "USERPROFILE", "USERNAME", "HOMEDRIVE", "HOMEPATH", "APPDATA",
        "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PATHEXT", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE")


def search_dirs() -> list[Path]:
    """PATH plus the usual install folders: apps opened from the Finder get a bare PATH."""
    home = Path.home()
    dirs = [Path(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p and os.path.isabs(p)]
    if WINDOWS:
        for var, sub in (("APPDATA", "npm"), ("LOCALAPPDATA", "Programs/claude"), ("LOCALAPPDATA", "Volta/bin"),
                         ("LOCALAPPDATA", "Microsoft/WinGet/Links"), ("PROGRAMFILES", "nodejs")):
            if base := os.environ.get(var):
                dirs.append(Path(base) / sub)
        dirs.append(home / ".local/bin")
    else:
        dirs += [home / ".local/bin", home / ".claude/local", Path("/opt/homebrew/bin"), Path("/usr/local/bin"),
                 home / ".volta/bin", home / ".bun/bin", home / ".npm-global/bin", home / "go/bin"]
        dirs += sorted((home / ".nvm/versions/node").glob("*/bin"), reverse=True)
    return list(dict.fromkeys(dirs))


@dataclass(frozen=True)
class Program:
    """A checked executable: `command` is what to run, without arguments."""
    name: str
    command: tuple[str, ...]
    path: Path  # the file that was checked

    @property
    def stamp(self) -> tuple:
        st = self.path.stat()
        return str(self.path), st.st_size, st.st_mtime_ns


def find(name: str, package: str | None, provider: str) -> Program:
    """Locate `name`; `package` is the npm package that may provide it."""
    refused = None
    for folder in search_dirs():
        try:
            if WINDOWS:
                program = _windows(folder, name, package)
            else:
                file = folder / name
                program = _posix(name, file) if file.is_file() else None
        except _Refused as e:
            refused = refused or e
            continue
        except OSError:
            continue
        if program:
            return program
    if refused:
        raise ProviderError("unsafe", f"{name}: {refused}", provider, detail=str(refused))
    raise ProviderError("missing", f"{name} is not installed", provider)


class _Refused(Exception):
    pass


def _posix(name: str, file: Path) -> Program:
    real = file.resolve(strict=True)
    _check_owner(real)
    with real.open("rb") as f:
        head = f.read(256)
    if head[:4] in (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xce\xfa\xed\xfe"):
        return Program(name, (str(file),), real)  # not `real`: launchers such as Volta look at the name
    if head.startswith(b"#!"):
        line = head.split(b"\n", 1)[0].decode("utf-8", "replace")
        for kind, locate in INTERPRETERS.items():
            if kind in line.rsplit("/", 1)[-1]:
                if not (interpreter := locate(file.parent)):
                    raise _Refused(f"{kind} was not found")
                return Program(name, (interpreter, str(real)), real)
    raise _Refused("it is a custom script, not the official program")


def _check_owner(file: Path) -> None:
    for p in (file, file.parent):
        st = p.stat()
        if st.st_mode & stat.S_IWOTH and not st.st_mode & stat.S_ISVTX:
            raise _Refused("other users of this computer can change it")
    if file.stat().st_uid not in (0, os.getuid()):
        raise _Refused("it belongs to another user")


def _node(beside: Path) -> str | None:
    exe = "node.exe" if WINDOWS else "node"
    for folder in [beside, *search_dirs()]:
        if (candidate := folder / exe).is_file():
            if not WINDOWS:
                _check_owner(candidate.resolve(strict=True))
            return str(candidate)
    return None


INTERPRETERS = {"node": _node}


def _windows(folder: Path, name: str, package: str | None) -> Program | None:
    """`name.exe`, or what npm's `name.cmd` stands for. Batch files are never run:
    cmd.exe re-parses their arguments."""
    exe = folder / f"{name}.exe"
    if exe.is_file():
        return Program(name, (str(exe),), exe)
    if not (package and (folder / f"{name}.cmd").is_file()):
        return None
    root = folder / "node_modules" / package
    if not (manifest := root / "package.json").is_file():
        raise _Refused("only a launcher script was found, not the official program")
    entry = json.loads(manifest.read_text(encoding="utf-8")).get("bin")
    entry = entry.get(name) if isinstance(entry, dict) else entry
    target = (root / str(entry)).resolve() if entry else None
    if not target or not target.is_file() or not target.is_relative_to(root.resolve()):
        raise _Refused("its package is incomplete")
    if target.suffix.lower() == ".exe":
        return Program(name, (str(target),), target)
    if target.suffix.lower() not in (".js", ".mjs", ".cjs"):
        raise _Refused("its package has an unexpected launcher")
    if not (node := _node(folder)):
        raise _Refused("node was not found")
    return Program(name, (node, str(target)), target)


def environment(program: Program, own: tuple[str, ...], extra: Mapping[str, str], tmp: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in (*_ENV, *own) if os.environ.get(k)}
    here = [str(Path(program.command[0]).parent)]
    if WINDOWS:
        root = env.get("SYSTEMROOT", r"C:\Windows")
        system = [rf"{root}\System32", root, rf"{root}\System32\WindowsPowerShell\v1.0"]
    else:
        system = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    env["PATH"] = os.pathsep.join(here + system)
    env["TMPDIR"] = env["TEMP"] = env["TMP"] = str(tmp)
    env.update(NO_COLOR="1", TERM="dumb", CI="1")
    return {**env, **extra}


@dataclass
class Result:
    code: int
    stdout: str
    stderr: str
    seconds: float


@dataclass
class Call:
    """One run: arguments, what goes through stdin, and private files.

    `files` are written outside the working folder; "{name}" in an argument or a
    variable is replaced with the path of that file.
    """
    args: list[str]
    stdin: str = ""
    files: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)


_live: dict[int, "asyncio.subprocess.Process"] = {}


async def run(program: Program, call: Call, *, provider: str, own_env: tuple[str, ...] = (),
              timeout: float = 600, max_output: int = MAX_OUTPUT) -> Result:
    """Run to the end in an empty folder. Cancelling, a timeout or too much output kill the whole tree."""
    data = call.stdin.encode("utf-8", "replace")
    if len(data) > MAX_INPUT:
        raise ProviderError("output", "the request is too large", provider)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="aibook-", ignore_cleanup_errors=True) as root:
        base = Path(root).resolve()
        work, private, tmp = base / "work", base / "private", base / "tmp"
        for folder in (work, private, tmp):
            folder.mkdir(mode=0o700)
        paths = {}
        for name, text in call.files.items():
            paths[name] = str(private / name)
            (private / name).parent.mkdir(parents=True, exist_ok=True)
            (private / name).write_text(text, encoding="utf-8")

        def fill(value: str) -> str:
            for name, path in paths.items():
                value = value.replace("{" + name + "}", path)
            return value.replace("{private}", str(private))

        options: dict = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} \
            if WINDOWS else {"start_new_session": True}
        try:
            proc = await asyncio.create_subprocess_exec(
                *program.command, *map(fill, call.args), cwd=work,
                env=environment(program, own_env, {k: fill(v) for k, v in call.env.items()}, tmp),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **options)
        except OSError as e:
            raise ProviderError("unsafe", f"{program.name} could not start ({type(e).__name__})", provider,
                                detail=type(e).__name__) from e
        _live[proc.pid] = proc
        job = _windows_job(proc.pid) if WINDOWS else None
        try:
            async with asyncio.timeout(timeout):
                out, err, _ = await asyncio.gather(
                    _read(proc.stdout, max_output, provider), _tail(proc.stderr), _write(proc.stdin, data))
                code = await proc.wait()
        except TimeoutError as e:
            raise ProviderError("timeout", f"{program.name} took more than {timeout:.0f} s", provider,
                                seconds=str(round(timeout))) from e
        finally:
            # Also after a normal end: helpers it left behind must not outlive the request.
            await asyncio.shield(_end(proc))
            if job:
                job()
            _live.pop(proc.pid, None)
            proc._transport.close()  # pipes a killed helper may still hold open
    return Result(code, out, err, time.monotonic() - started)


async def _write(stream: asyncio.StreamWriter, data: bytes) -> None:
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
        stream.write(data)
        await stream.drain()
    with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
        stream.close()


async def _read(stream: asyncio.StreamReader, limit: int, provider: str) -> str:
    chunks, size = [], 0
    while chunk := await stream.read(65536):
        size += len(chunk)
        if size > limit:
            raise ProviderError("output", "the answer is too large", provider)
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", "replace")


async def _tail(stream: asyncio.StreamReader) -> str:
    kept = b""
    while chunk := await stream.read(65536):
        kept = (kept + chunk)[-KEEP_STDERR:]
    return kept.decode("utf-8", "replace")


async def _end(proc: "asyncio.subprocess.Process") -> None:
    _kill(proc.pid, proc.returncode is None)
    if proc.returncode is None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), 5)


def _kill(pid: int, alive: bool) -> None:
    """The process, its group, and descendants that moved to a group of their own."""
    stray = []
    if alive:
        with contextlib.suppress(Exception):
            import psutil

            stray = psutil.Process(pid).children(recursive=True)
    if WINDOWS:
        if alive:
            taskkill = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
            subprocess.run([taskkill, "/T", "/F", "/PID", str(pid)], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)
    for child in stray:
        with contextlib.suppress(Exception):
            child.kill()


def kill_all() -> None:
    """For the engine's own exit, which may not wait for tasks to finish."""
    for pid, proc in list(_live.items()):
        _kill(pid, proc.returncode is None)
    _live.clear()


def _windows_job(pid: int):
    """A job object that ends every descendant when the engine closes it or dies."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("Basic", Basic), ("Io", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcess", ctypes.c_size_t), ("PeakJob", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = k32.OpenProcess.restype = wintypes.HANDLE
    k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    k32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = k32.CreateJobObjectW(None, None)
    if not handle:
        return None
    info = Extended()
    info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info))
    process = k32.OpenProcess(0x0101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
    if process:
        k32.AssignProcessToJobObject(handle, process)
        k32.CloseHandle(process)
    return lambda: k32.CloseHandle(handle)
