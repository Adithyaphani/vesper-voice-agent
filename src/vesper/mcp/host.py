"""`McpHost`: single daemon-side gateway to configured stdio and HTTP MCP servers.

Layer:
    MCP Host. Owns one FastMCP `Client` (or injected fake client) and one
    concurrency lock per server, supervises child HTTP processes, refuses
    sampling requests, handles reconnect-first / restart-second without
    replaying calls, closes `lifetime="turn"` servers at turn end, and stages
    tool-list updates for application only at session boundaries.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import httpx

from ..handlers.registry import Registry
from ..handlers.result import Result
from .config import McpConfig, ServerConfig, resolve_env
from .elicitation import handle_elicitation
from .procs import ProcessSupervisor, format_server_args, format_server_url
from .sync import sync_mcp_tools

log = logging.getLogger(__name__)


async def wait_ready(url: str, timeout_s: float) -> None:
    """Poll `url` until an HTTP server responds (status < 500) or `timeout_s` expires."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    last_err: Exception | None = None
    async with httpx.AsyncClient(timeout=2.0) as client:
        while loop.time() < deadline:
            try:
                resp = await client.get(url)
                if resp.status_code < 500:
                    return
            except Exception as exc:  # noqa: BLE001
                last_err = exc
            await asyncio.sleep(0.1)
    raise TimeoutError(
        f"MCP HTTP server at {url} not ready within {timeout_s:.1f}s ({last_err!r})"
    )


def _format_tool_result(res: Any) -> Result:
    if res is None:
        return Result(ok=True, summary="Done.")
    is_err = bool(getattr(res, "is_error", False) or getattr(res, "isError", False))
    content = getattr(res, "content", None) or []
    parts: list[str] = []
    for item in content:
        txt = getattr(item, "text", None)
        if txt is None and isinstance(item, dict):
            txt = item.get("text")
        if txt:
            parts.append(str(txt))
    text = "\n".join(parts).strip()
    structured = getattr(res, "structured_content", None)
    if not text and structured is not None:
        text = str(structured)
    if is_err:
        return Result.error_(text or "MCP tool returned an error.")
    return Result(ok=True, summary=text or "Done.", data=structured)


def _default_client_factory(
    name: str,
    srv: ServerConfig,
    url: str | None,
    log_path: Path,
    elicitation_handler: Any,
) -> Any:
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport, StreamableHttpTransport

    if srv.transport == "stdio":
        if not srv.command:
            raise ValueError(f"MCP server {name!r} missing command")
        env = resolve_env(srv.env) if srv.env else None
        transport = StdioTransport(
            command=srv.command,
            args=format_server_args(srv.args, None),
            env=env,
            cwd=str(Path(srv.cwd).expanduser()) if srv.cwd else None,
            log_file=log_path,
        )
    else:
        if not url:
            raise ValueError(f"MCP server {name!r} missing url")
        transport = StreamableHttpTransport(url=url)
    # No sampling handler: server sampling requests are always refused.
    return Client(
        transport,
        sampling_handler=None,
        elicitation_handler=elicitation_handler,
    )


class McpHost:
    """Manages connections, process lifecycle, calls, and session-boundary tool sync."""

    def __init__(
        self,
        cfg: McpConfig,
        registry: Registry,
        *,
        procs: ProcessSupervisor | None = None,
        client_factory: Callable[..., Any] | None = None,
        on_tools_changed: Callable[[list[str]], None] | None = None,
        is_agent_waiting: Callable[[str], bool] | None = None,
        elicit_timeout_s: float = 15.0,
    ) -> None:
        """Initialise the MCP host with validated `cfg` and target `registry`."""
        self.cfg = cfg
        self.registry = registry
        self.procs = procs or ProcessSupervisor()
        self._client_factory = client_factory or _default_client_factory
        self._on_tools_changed = on_tools_changed
        self._is_agent_waiting = is_agent_waiting
        self._elicit_timeout_s = elicit_timeout_s
        self._clients: dict[str, Any] = {}
        self._stacks: dict[str, AsyncExitStack] = {}
        self._locks: dict[str, asyncio.Semaphore] = {}
        self._pending_sync: dict[str, list[Any]] = {}
        self._tool_counts: dict[str, int] = {}
        self._visible_counts: dict[str, int] = {}
        self._hidden_counts: dict[str, int] = {}
        self._hidden_reasons: dict[str, dict[str, int]] = {}
        self._unreviewed_counts: dict[str, int] = {}
        self._crashed: set[str] = set()
        self._last_error: dict[str, str] = {}
        self._restarts: dict[str, int] = {}
        self._in_session = False

    def set_session_active(self, active: bool) -> None:
        """Track whether a conversation session is currently active."""
        self._in_session = active

    @property
    def has_pending_sync(self) -> bool:
        """Return `True` if discovered MCP tool updates are waiting for a session boundary."""
        return bool(self._pending_sync)

    def _lock_for(self, name: str) -> asyncio.Semaphore:
        if name not in self._locks:
            srv = self.cfg.servers[name]
            self._locks[name] = asyncio.Semaphore(srv.max_concurrency)
        return self._locks[name]

    async def start(self) -> None:
        """Start all enabled servers configured with `start = "eager"`."""
        for name, srv in self.cfg.enabled_servers().items():
            if srv.start == "eager":
                try:
                    await self.ensure(name, apply_immediately=True)
                except Exception as exc:  # noqa: BLE001
                    self._last_error[name] = repr(exc)
                    log.warning("eager MCP server %r failed to start: %r", name, exc)

    def _make_elicitation_handler(self, server_name: str) -> Callable[..., Any]:
        async def _handler(
            message: str, response_type: Any, params: Any, context: Any
        ) -> Any:
            return await handle_elicitation(
                server_name,
                message,
                response_type,
                params,
                context,
                is_agent_waiting=self._is_agent_waiting,
                timeout_s=self._elicit_timeout_s,
            )

        return _handler

    async def ensure(self, name: str, *, apply_immediately: bool = False) -> Any:
        """Ensure server `name` is connected and its tools are discovered."""
        srv = self.cfg.servers[name]
        # Detect if a managed child died while idle.
        mp = self.procs.get(name)
        if mp is not None and mp.crashed and name in self._clients:
            self._crashed.add(name)
            await self.close(name, stop_process=False)

        if name in self._clients:
            return self._clients[name]

        url = srv.url
        if srv.launch == "child" and srv.transport == "http":
            mp = await self.procs.spawn(name, srv)
            url = format_server_url(srv.url, mp.port)
            if url is None:
                raise ValueError(f"MCP HTTP server {name!r} missing url")
            await wait_ready(url, srv.ready_timeout_s)
            self._restarts[name] = mp.restarts
        elif srv.transport == "http" and url is not None:
            await wait_ready(url, srv.ready_timeout_s)

        self.procs.log_dir.mkdir(parents=True, exist_ok=True)
        client = self._client_factory(
            name,
            srv,
            url,
            self.procs.log_path_for(name),
            self._make_elicitation_handler(name),
        )
        stack = AsyncExitStack()
        try:
            entered = await stack.enter_async_context(client)
        except Exception as exc:
            await stack.aclose()
            self._last_error[name] = repr(exc)
            raise
        self._stacks[name] = stack
        self._clients[name] = entered
        self._last_error.pop(name, None)

        tools = await entered.list_tools()
        self._tool_counts[name] = len(tools)
        if apply_immediately or not self._in_session:
            _, summary = sync_mcp_tools(self.registry, name, tools, self.cfg, self.call)
            self._visible_counts[name] = summary.visible
            self._hidden_counts[name] = summary.hidden
            self._hidden_reasons[name] = dict(summary.hidden_reasons)
            self._unreviewed_counts[name] = summary.unreviewed
            self._pending_sync.pop(name, None)
            if self._on_tools_changed is not None:
                self._on_tools_changed([name])
        else:
            # Stage updates until the next session boundary to preserve prompt cache.
            self._pending_sync[name] = list(tools)
        return entered

    def apply_pending_sync(self) -> list[str]:
        """Apply staged MCP tool updates at a session boundary.

        Returns the list of server names whose tools were synced.
        """
        if not self._pending_sync:
            return []
        applied: list[str] = []
        for name, tools in list(self._pending_sync.items()):
            if name not in self.cfg.servers:
                self._pending_sync.pop(name, None)
                continue
            _, summary = sync_mcp_tools(self.registry, name, tools, self.cfg, self.call)
            self._visible_counts[name] = summary.visible
            self._hidden_counts[name] = summary.hidden
            self._hidden_reasons[name] = dict(summary.hidden_reasons)
            self._unreviewed_counts[name] = summary.unreviewed
            self._pending_sync.pop(name, None)
            applied.append(name)
        if applied and self._on_tools_changed is not None:
            self._on_tools_changed(applied)
        return applied

    async def call(
        self, name: str, tool: str, args: dict[str, Any], turn: Any = None
    ) -> Result:
        """Invoke `tool` on server `name` under its lock without replaying failed calls."""
        timeout_s = self.cfg.effective_call_timeout_s(name)
        async with self._lock_for(name):
            client = await self.ensure(name)
            try:
                async with asyncio.timeout(timeout_s):
                    raw = await client.call_tool(tool, args)
            except Exception as exc:  # noqa: BLE001
                self._last_error[name] = repr(exc)
                mp = self.procs.get(name)
                if mp is not None and not mp.alive:
                    # Process exited: mark crashed and restart once; never replay the call.
                    self._crashed.add(name)
                    await self.close(name, stop_process=False)
                    with contextlib.suppress(Exception):
                        await self.ensure(name)
                        self._restarts[name] = self._restarts.get(name, 0) + 1
                    return Result.error_(
                        f"MCP server {name!r} crashed and was restarted; call not replayed."
                    )
                # Process appears alive: reconnect once; never replay the call.
                await self.close(name, stop_process=False)
                with contextlib.suppress(Exception):
                    await self.ensure(name)
                return Result.error_(
                    f"MCP call {name}.{tool} failed ({exc}); reconnected without replaying."
                )

            result = _format_tool_result(raw)
            if self.cfg.servers[name].lifetime == "call":
                await self.close(name)
            return result

    async def end_turn(self, _turn: Any = None) -> None:
        """Close servers with `lifetime = "turn"` (called from Supervisor's `finally`)."""
        for name in self.cfg.servers_with_lifetime("turn"):
            if name in self._clients or self.procs.is_alive(name):
                await self.close(name)

    async def close(self, name: str, *, stop_process: bool = True) -> None:
        """Disconnect client for server `name` and optionally stop its child process."""
        self._clients.pop(name, None)
        stack = self._stacks.pop(name, None)
        if stack is not None:
            with contextlib.suppress(Exception):
                await stack.aclose()
        if stop_process:
            await self.procs.stop(name)

    async def close_all(self) -> None:
        """Disconnect all MCP clients and terminate all managed child processes."""
        for name in list(self._clients):
            await self.close(name)
        await self.procs.stop_all()

    def status(self) -> list[dict[str, Any]]:
        """Return status summary dicts for `vesperctl mcp list`."""
        rows: list[dict[str, Any]] = []
        for name, srv in self.cfg.servers.items():
            mp = self.procs.get(name)
            if mp is not None and mp.crashed:
                self._crashed.add(name)
            if not srv.enabled:
                state = "disabled"
            elif name in self._crashed:
                state = "crashed"
            elif name in self._clients:
                state = "connected"
            else:
                state = "idle"
            rows.append(
                {
                    "name": name,
                    "transport": srv.transport,
                    "launch": srv.launch,
                    "enabled": srv.enabled,
                    "state": state,
                    "tools": self._tool_counts.get(name, 0),
                    "visible": self._visible_counts.get(name, 0),
                    "hidden": self._hidden_counts.get(name, 0),
                    "hidden_reasons": dict(self._hidden_reasons.get(name, {})),
                    "unreviewed": self._unreviewed_counts.get(name, 0),
                    "restarts": self._restarts.get(name, 0),
                    "pending_sync": name in self._pending_sync,
                    "last_error": self._last_error.get(name),
                }
            )
        return rows
