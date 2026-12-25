"""Run the web app in the background: ``glowfin start`` and ``glowfin stop`` (prototype for #161).

The running app holds a lock on ``server.lock`` in its data folder, so "is it running?" never
relies on a process ID that another program may have by now. ``server.json`` (readable only by
the user) says where it listens and holds an id made up for this run; the app stops when it is
sent that id. If either file is deleted while the app runs, the app puts it back.
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO

ID_VAR = "GLOWFIN_INSTANCE_ID"
ID_HEADER = "X-Glowfin-Instance"
STOP_PATH = "/shutdown"
ALREADY_RUNNING = 3
REPAIR_EVERY = 0.5
# Closing waits up to 5 s for open requests and 30 s for indexing (see create_app).
CLOSE_REQUESTS = 5
STOP_TIMEOUT = 40.0


def _lock_path(data: Path) -> Path:
    return data / "server.lock"


def _state_path(data: Path) -> Path:
    return data / "server.json"


def log_path(data: Path) -> Path:
    return data / "server.log"


def is_running(data: Path) -> bool:
    """Whether an app holds the lock of this data folder."""
    from glowfin.utils.locks import try_lock

    try:
        with _lock_path(data).open("r+b") as handle:
            return not try_lock(handle)
    except FileNotFoundError:
        return False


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
        and isinstance(state.get("id"), str)
        and state["id"].isascii()
        and state["id"].isalnum()
    )
    return state if valid else None


def _write_state(data: Path, state: dict[str, Any]) -> None:
    from glowfin.user_config import _write_private

    for _ in range(50):
        try:
            return _write_private(_state_path(data), json.dumps(state), mode=0o600)
        except PermissionError:  # Windows: another command is reading it
            time.sleep(0.01)


class Instance:
    """The running app's side: the lock, the state file and the id that stops it."""

    def __init__(self, data: Path, host: str, port: int) -> None:
        self.data = data
        # Taken out of the environment, so the programs Glowfin runs don't get it.
        self.id = os.environ.pop(ID_VAR, "") or secrets.token_hex(16)
        self.state = {"pid": os.getpid(), "host": host, "port": port, "id": self.id}
        self._lock: BinaryIO | None = None
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._repair, name="server-state", daemon=True)

    def acquire(self) -> bool:
        """Take the lock; ``False`` when another app has it."""
        from glowfin.utils.locks import try_lock

        self.data.mkdir(parents=True, exist_ok=True)
        handle = _lock_path(self.data).open("a+b")
        end = time.monotonic() + 0.5  # another command may be checking the lock right now
        while not try_lock(handle):
            if time.monotonic() > end:
                handle.close()
                return False
            time.sleep(0.01)
        self._lock = handle
        _write_state(self.data, self.state)
        self._thread.start()
        return True

    def _repair(self) -> None:
        from glowfin.utils.locks import try_lock

        while not self._closed.wait(REPAIR_EVERY):
            try:
                assert self._lock is not None
                try:
                    here = os.stat(_lock_path(self.data))
                    same = os.path.samestat(here, os.fstat(self._lock.fileno()))
                except FileNotFoundError:
                    same = False
                if not same:
                    handle = _lock_path(self.data).open("a+b")
                    if not try_lock(handle):
                        handle.close()
                        continue
                    self._lock.close()
                    self._lock = handle
                if read_state(self.data) != self.state:
                    _write_state(self.data, self.state)
            except OSError:
                continue  # the folder is gone or full: try again later

    def release(self) -> None:
        self._closed.set()
        if self._thread.is_alive():
            self._thread.join(2)
        if (read_state(self.data) or {}).get("id") == self.id:
            _state_path(self.data).unlink(missing_ok=True)
        if self._lock is not None:
            self._lock.close()
            self._lock = None

    def accepts(self, supplied: str) -> bool:
        return secrets.compare_digest(supplied.encode(), self.id.encode())

    @staticmethod
    def close_app() -> None:
        signal.raise_signal(signal.SIGINT)  # what Ctrl-C does: uvicorn closes cleanly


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


def find(data: Path, wait: float = 3.0) -> dict[str, Any] | None:
    """The running app's state, waiting for it to repair a deleted file if it has to."""
    end = time.monotonic() + wait
    while is_running(data):
        state = read_state(data)
        if state is not None:
            return state
        if time.monotonic() > end:
            raise RuntimeError("Glowfin is running, but its server.json can't be read.")
        time.sleep(0.02)
    # The lock file itself may have been deleted a moment ago.
    state = read_state(data)
    return state if state is not None and _answers(state) else None


def launch(data: Path, host: str, port: int, timeout: float = 60.0) -> dict[str, Any] | None:
    """Start the app in the background; its state once it answers, or ``None`` if it ended."""
    data.mkdir(parents=True, exist_ok=True)
    instance = secrets.token_hex(16)
    command = [sys.executable, "-c", "from glowfin.cli import main; main()", "serve"]
    command += ["--host", host, "--port", str(port)]
    options: dict[str, Any] = {"start_new_session": True}
    if sys.platform == "win32":
        options = {
            "creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        }
    fd = os.open(log_path(data), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as log:
        child = subprocess.Popen(  # noqa: S603
            command,
            env={**os.environ, ID_VAR: instance},
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            **options,
        )
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        state = read_state(data)
        if state is not None and state["id"] == instance and _answers(state):
            return state
        if child.poll() is not None:
            return find(data) if child.returncode == ALREADY_RUNNING else None
        time.sleep(0.02)
    child.terminate()
    return None


def stop(data: Path, state: dict[str, Any], timeout: float = STOP_TIMEOUT) -> str:
    """Close the app: ``"stopped"``, or ``"killed"`` when it didn't close in time."""
    _answers(state, stop=True)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        current = read_state(data)
        if not is_running(data) and (current is None or current["id"] != state["id"]):
            return "stopped"
        time.sleep(0.02)
    # The lock is still held, so the process ID is still the app's.
    if is_running(data) and (read_state(data) or {}).get("id") == state["id"]:
        os.kill(state["pid"], signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL)
        _state_path(data).unlink(missing_ok=True)
    return "killed"
