"""Child process supervisor for locally launched MCP servers.

Layer:
    MCP Host / Process Supervision. Launches child MCP servers in their own
    process group, redirects output to per-server log files, allocates free
    loopback ports when `port = "auto"`, and terminates process groups cleanly
    on stop, restart, or daemon exit.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import ServerConfig, resolve_env

log = logging.getLogger(__name__)


def pick_free_port() -> int:
    """Bind and release an ephemeral TCP port on `127.0.0.1`."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def format_server_args(args: list[str], port: int | None) -> list[str]:
    """Substitute `{port}` placeholder in server CLI args when `port` is set."""
    if port is None:
        return list(args)
    return [a.replace("{port}", str(port)) for a in args]


def format_server_url(url: str | None, port: int | None) -> str | None:
    """Substitute `{port}` placeholder in server URL when `port` is set."""
    if url is None or port is None:
        return url
    return url.replace("{port}", str(port))


@dataclass
class ManagedProcess:
    """Runtime tracking record for a spawned MCP child process."""

    name: str
    proc: subprocess.Popen[bytes]
    pgid: int
    log_path: Path
    port: int | None = None
    restarts: int = 0
    crashed: bool = False
    last_exit_code: int | None = None

    @property
    def alive(self) -> bool:
        """Return `True` if the child process is still running."""
        return self.proc.poll() is None


class ProcessSupervisor:
    """Supervises child-launched MCP servers in isolated process groups."""

    def __init__(self, log_dir: Path | None = None) -> None:
        """Initialise supervisor writing per-server logs under `log_dir`."""
        self.log_dir = (log_dir or Path("~/.local/state/vesper/mcp")).expanduser()
        self._procs: dict[str, ManagedProcess] = {}
        self._logs: dict[str, object] = {}

    def log_path_for(self, name: str) -> Path:
        """Return the log file path for server `name`."""
        return self.log_dir / f"{name}.log"

    def get(self, name: str) -> ManagedProcess | None:
        """Return the `ManagedProcess` for `name`, updating crash status if exited."""
        mp = self._procs.get(name)
        if mp is not None and not mp.alive and mp.last_exit_code is None:
            mp.last_exit_code = mp.proc.returncode
            mp.crashed = True
        return mp

    def is_alive(self, name: str) -> bool:
        """Return `True` if server `name` has a running child process."""
        mp = self.get(name)
        return mp is not None and mp.alive

    async def spawn(self, name: str, srv: ServerConfig) -> ManagedProcess:
        """Spawn child server `name` in its own process group."""
        if not srv.command:
            raise ValueError(f"MCP server {name!r} has launch='child' without command")
        prev = self.get(name)
        restarts = prev.restarts if prev is not None else 0
        if prev is not None and prev.alive:
            await self.stop(name)
            restarts = prev.restarts + 1

        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_path_for(name)
        port: int | None = None
        if srv.transport == "http":
            if srv.port == "auto" or (srv.url and "{port}" in srv.url):
                port = pick_free_port()
            elif isinstance(srv.port, int):
                port = srv.port
        cmd = [srv.command, *format_server_args(srv.args, port)]
        env = dict(os.environ)
        env.update(resolve_env(srv.env))
        cwd = str(Path(srv.cwd).expanduser()) if srv.cwd else None

        def _launch() -> tuple[subprocess.Popen[bytes], object]:
            fh = open(log_path, "ab")  # noqa: SIM115  # kept open for child process lifetime
            p = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=fh,
                start_new_session=True,
            )
            return p, fh

        proc, log_fh = await asyncio.to_thread(_launch)
        pgid = os.getpgid(proc.pid)
        self._close_log(name)
        self._logs[name] = log_fh
        mp = ManagedProcess(
            name=name,
            proc=proc,
            pgid=pgid,
            log_path=log_path,
            port=port,
            restarts=restarts,
        )
        self._procs[name] = mp
        log.info(
            "mcp child started: %s pid=%d pgid=%d port=%s",
            name,
            proc.pid,
            pgid,
            port,
        )
        return mp

    async def stop(self, name: str, *, grace_s: float = 3.0) -> None:
        """Stop server `name` by sending SIGTERM (then SIGKILL) to its process group."""
        mp = self._procs.pop(name, None)
        if mp is not None and mp.alive:
            try:
                os.killpg(mp.pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = asyncio.get_running_loop().time() + grace_s
            while mp.alive and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.05)
            if mp.alive:
                try:
                    os.killpg(mp.pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await asyncio.to_thread(mp.proc.wait)
        self._close_log(name)

    async def stop_all(self) -> None:
        """Terminate all managed child process groups."""
        for name in list(self._procs):
            await self.stop(name)

    def _close_log(self, name: str) -> None:
        fh = self._logs.pop(name, None)
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
