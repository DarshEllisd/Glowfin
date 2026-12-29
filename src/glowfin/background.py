"""Run the web app in the background: ``glowfin start`` and ``glowfin stop`` (prototype for #161).

The running app keeps ``server.json`` in its data folder locked, so "is it running?" never relies
on a process ID that another program may have by now. The file (readable only by the user) says
where the app listens and holds an id made up for this run; the app stops when it is sent that
id. It is written in place and never replaced, because the lock belongs to the file itself.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime
from io import TextIOWrapper
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, BinaryIO

ID_VAR = "GLOWFIN_INSTANCE_ID"
ID_HEADER = "X-Glowfin-Instance"
STOP_PATH = "/shutdown"
ALREADY_RUNNING = 3
# Closing waits up to 5 s for open requests and 30 s for indexing (see create_app).
CLOSE_REQUESTS = 5
STOP_TIMEOUT = 40.0
LOG_BYTES = 5_000_000
CRASH_BYTES = 1_000_000
# Windows doesn't let others read a locked part, so the lock is far past the end of the file.
_LOCK_AT = 1 << 30


def _state_path(data: Path) -> Path:
    return data / "server.json"


def log_path(data: Path) -> Path:
    return data / "server.log"


def crash_path(data: Path) -> Path:
    return data / "server.crash.log"


def _open_private(path: str | Path, flags: int) -> int:
    fd = os.open(path, flags, 0o600)
    if sys.platform != "win32":
        os.fchmod(fd, 0o600)  # it may exist already, with other rights
    return fd


# --- settings ------------------------------------------------------------------------------


def use_own_settings() -> Path:
    """Move to the data folder, so that only the user's own settings count; returns it.

    One app serves every project, so the ``.glowfin.toml`` and ``.env`` of the folder a command
    happens to run in must not decide how it behaves, or which data folder it uses.
    """
    from glowfin.config import config_dir, get_config

    for name in ("GLOWFIN_DATA_DIR", "REPOLENS_DATA_DIR", "GLOWFIN_CONFIG_DIR", "HF_HOME"):
        if value := os.environ.get(name, "").strip():
            os.environ[name] = str(Path(value).expanduser().absolute())
    config_dir().mkdir(parents=True, exist_ok=True)
    os.chdir(config_dir())
    get_config.cache_clear()
    data = get_config().data_dir.absolute()
    data.mkdir(parents=True, exist_ok=True)
    os.environ["GLOWFIN_DATA_DIR"] = str(data)
    os.chdir(data)
    get_config.cache_clear()
    return data


# --- logs ----------------------------------------------------------------------------------


class _PrivateLog(RotatingFileHandler):
    """A size-limited log whose files, new ones too, only the user can read."""

    def _open(self) -> TextIOWrapper:
        fd = _open_private(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        return TextIOWrapper(os.fdopen(fd, "ab"), encoding=self.encoding, errors=self.errors)


def log_to_file(data: Path, level: str) -> None:
    """Send the logs to ``server.log``. What Python prints when it crashes goes to stderr, which
    :func:`launch` points at ``server.crash.log``: rotation would lose it."""
    import faulthandler

    handler = _PrivateLog(
        log_path(data), maxBytes=LOG_BYTES, backupCount=1, encoding="utf-8", errors="replace"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    for name in ("glowfin", None):  # glowfin's logger doesn't pass its lines on to the root one
        logger = logging.getLogger(name)
        for old in list(logger.handlers):
            logger.removeHandler(old)
        logger.addHandler(handler)
    logging.getLogger("uvicorn").setLevel(level)
    faulthandler.enable()


# --- the app's side ------------------------------------------------------------------------


class Instance:
    """The running app's side: the locked state file and the id that stops it."""

    def __init__(self, data: Path, host: str, port: int) -> None:
        from glowfin import __version__

        self.data = data
        # Taken out of the environment, so the programs Glowfin runs don't get it.
        self.id = os.environ.pop(ID_VAR, "") or secrets.token_hex(16)
        self.state = {
            "pid": os.getpid(),
            "host": host,
            "port": port,
            "id": self.id,
            "version": __version__,
        }
        self._file: BinaryIO | None = None

    def acquire(self) -> bool:
        """Lock the state file and fill it in; ``False`` when another app has it."""
        from glowfin.utils.locks import try_lock

        self.data.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
        end = time.monotonic() + 0.5  # another command may be checking the lock right now
        while True:
            handle = os.fdopen(_open_private(_state_path(self.data), flags), "r+b")
            if try_lock(handle, _LOCK_AT):
                break
            handle.close()
            if time.monotonic() > end:
                return False
            time.sleep(0.01)
        self._file = handle
        self._write(json.dumps(self.state).encode())
        return True

    def _write(self, content: bytes) -> None:
        assert self._file is not None
        self._file.seek(0)
        self._file.truncate()
        self._file.write(content)
        self._file.flush()

    def release(self) -> None:
        """Empty the file and unlock it. It stays, so that every command locks the same one."""
        if self._file is not None:
            self._write(b"")
            self._file.close()
            self._file = None

    def accepts(self, supplied: str) -> bool:
        return secrets.compare_digest(supplied.encode(), self.id.encode())

    @staticmethod
    def close_app() -> None:
        signal.raise_signal(signal.SIGINT)  # what Ctrl-C does: uvicorn closes cleanly


# --- the commands' side --------------------------------------------------------------------


def is_running(data: Path) -> bool:
    """Whether an app holds the lock. Another command that is checking holds it for an instant,
    so it counts only when it stays held."""
    from glowfin.utils.locks import try_lock

    for attempt in range(3):
        if attempt:
            time.sleep(0.01)
        try:
            with _state_path(data).open("r+b") as handle:
                if try_lock(handle, _LOCK_AT):
                    return False
        except FileNotFoundError:
            return False
    return True


def read_state(data: Path) -> dict[str, Any] | None:
    """What the running app wrote, or ``None`` if it's missing or damaged."""
    try:
        state = json.loads(_state_path(data).read_bytes())
    except (OSError, ValueError, RecursionError):
        return None
    valid = (
        isinstance(state, dict)
        and type(state.get("pid")) is int
        and state["pid"] > 0
        and type(state.get("port")) is int
        and 0 < state["port"] < 65536
        and isinstance(state.get("host"), str)
        and isinstance(state.get("version"), str)
        and isinstance(state.get("id"), str)
        and state["id"].isascii()
        and state["id"].isalnum()
    )
    return state if valid else None


def _url(state: dict[str, Any]) -> str:
    host = state["host"]
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)  # noqa: S104
    return f"http://[{host}]:{state['port']}" if ":" in host else f"http://{host}:{state['port']}"


def url(state: dict[str, Any]) -> str:
    return _url(state).replace("//127.0.0.1", "//localhost")


def _answers(state: dict[str, Any], *, stop: bool = False) -> bool:
    """Ask the app whether the id is its own (and, with ``stop``, to close)."""
    import httpx

    # A new port can take 2 s to refuse a connection on Windows, so ask briefly and often.
    timeout = httpx.Timeout(5.0, connect=0.2)
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            response = client.request(
                "POST" if stop else "GET",
                _url(state) + STOP_PATH,
                headers={ID_HEADER: state["id"]},
            )
    except httpx.HTTPError:
        return False
    return response.status_code == 204


def find(data: Path, wait: float = 1.0) -> dict[str, Any] | None:
    """The running app's state, or ``None`` when no app runs on this data folder."""
    end = time.monotonic() + wait  # it may be writing the file right now
    while is_running(data):
        state = read_state(data)
        if state is not None:
            return state
        if time.monotonic() > end:
            raise RuntimeError(
                f"Glowfin is running, but {_state_path(data)} is damaged, so it can't be reached. "
                "End its process yourself, then run glowfin start again."
            )
        time.sleep(0.02)
    return None


def port_in_use(host: str, port: int) -> bool:
    """Whether another program has the port. Asked first, as loading the app takes seconds."""
    try:
        family, kind, proto, _, address = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
        )[0]
    except OSError:
        return False  # not a valid address: the app explains
    with socket.socket(family, kind, proto) as probe:
        if sys.platform != "win32":  # there it would allow a port that is taken
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(address)
        except OSError as exc:
            import errno

            return exc.errno == errno.EADDRINUSE
    return False


def _size(path: Path) -> int:
    return path.stat().st_size if path.is_file() else 0


def launch(
    data: Path, host: str, port: int, timeout: float = 60.0
) -> tuple[dict[str, Any] | None, str]:
    """Start the app in the background. Its state once it answers, or ``None`` and the last lines
    it logged."""
    instance = secrets.token_hex(16)
    # -P: don't import modules from the current folder.
    command = [sys.executable, "-P", "-c", "from glowfin.cli import main; main()", "serve"]
    command += ["--host", host, "--port", str(port)]
    options: dict[str, Any] = {"start_new_session": True}
    if sys.platform == "win32":
        options = {
            "creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        }
    crash = crash_path(data)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if _size(crash) > CRASH_BYTES:
        flags |= os.O_TRUNC
    with os.fdopen(_open_private(crash, flags), "ab") as errors:
        errors.write(f"--- started {datetime.now():%Y-%m-%d %H:%M:%S}\n".encode())
        errors.flush()
        before = {path: _size(path) for path in (log_path(data), crash)}
        child = subprocess.Popen(  # noqa: S603
            command,
            cwd=data,
            env={**os.environ, ID_VAR: instance},
            stdin=subprocess.DEVNULL,
            stdout=errors,
            stderr=errors,
            **options,
        )
    try:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            state = read_state(data)
            if state is not None and state["id"] == instance and _answers(state):
                return state, ""
            if child.poll() is not None:
                if child.returncode == ALREADY_RUNNING:
                    return find(data), ""
                break
            time.sleep(0.02)
        else:
            child.terminate()
    except BaseException:  # Ctrl-C while waiting: don't leave it starting
        child.terminate()
        raise
    lines: list[str] = []
    for path, size in before.items():
        if path.is_file():
            content = path.read_bytes()
            new = content[size:] if len(content) >= size else content
            lines += new.decode("utf-8", "replace").splitlines()[-8:]
    return None, "\n".join(lines)


def stop(data: Path, state: dict[str, Any], timeout: float = STOP_TIMEOUT) -> str:
    """Close the app: ``"stopped"``, or ``"killed"`` when it didn't close in time."""
    _answers(state, stop=True)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        current = read_state(data)
        if (current is not None and current["id"] != state["id"]) or not is_running(data):
            return "stopped"
        time.sleep(0.02)
    # The lock is still held by the app with this id, so the process ID is still its own.
    if is_running(data) and (read_state(data) or {}).get("id") == state["id"]:
        os.kill(state["pid"], signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL)
    return "killed"
