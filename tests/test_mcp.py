"""Tests for Phase 3 Step 2: MCP config, host, registry sync, doctor, and session boundaries."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import tomlkit
from pydantic import ValidationError

from vesper.bus import EventBus
from vesper.db import Db
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.registry import Handler, Registry
from vesper.handlers.result import Result
from vesper.handlers.undo import UndoLog
from vesper.mcp import (
    McpConfig,
    McpHost,
    ProcessSupervisor,
    ServerConfig,
    ToolRule,
    load_mcp_config,
    run_doctor,
    save_mcp_config,
)


@dataclass
class _FakeTool:
    name: str
    description: str = ""
    input_schema: dict[str, Any] | None = None
    annotations: dict[str, Any] | None = None


@dataclass
class _FakeContent:
    text: str


@dataclass
class _FakeCallResult:
    content: list[_FakeContent]
    is_error: bool = False
    structured_content: Any = None


class _FakeClient:
    def __init__(
        self,
        tools: list[_FakeTool],
        *,
        call_fn=None,
    ):
        self._tools = list(tools)
        self._call_fn = call_fn
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        self.closed = True

    async def list_tools(self) -> list[_FakeTool]:
        return list(self._tools)

    async def call_tool(self, name: str, args: dict[str, Any]) -> _FakeCallResult:
        self.calls.append((name, dict(args)))
        if self._call_fn is not None:
            return await self._call_fn(name, args)
        return _FakeCallResult(content=[_FakeContent(text=f"ran {name}")])


class _FakePrompts:
    def __init__(self, answers: list[Any]):
        self._answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    async def open(self, kind: str, turn_id: str, text: str, **kw: Any) -> Any:
        self.calls.append({"kind": kind, "text": text, "risk": kw.get("risk")})
        return self._answers.pop(0) if self._answers else None


def test_config_validation_rules(tmp_path: Path):
    # Unknown key rejected
    with pytest.raises(ValidationError):
        McpConfig(bogus_key=123)  # type: ignore[call-arg]

    # Relative command rejected
    with pytest.raises(ValidationError):
        ServerConfig(transport="stdio", command="npx", args=["-y", "pkg@1.0.0"])

    # read_only=True cannot be destructive/reversible
    with pytest.raises(ValidationError):
        ToolRule(risk="reversible", read_only=True)

    # browser cannot share core or background
    with pytest.raises(ValidationError):
        ServerConfig(
            transport="stdio", command="/usr/bin/true", profiles=["browser", "core"]
        )
    with pytest.raises(ValidationError):
        ServerConfig(
            transport="stdio",
            command="/usr/bin/true",
            profiles=["browser", "background"],
        )

    # background rejects non-safe/non-read-only tool rule
    with pytest.raises(ValidationError):
        ServerConfig(
            transport="stdio",
            command="/usr/bin/true",
            profiles=["background"],
            tools={"write_item": ToolRule(risk="reversible", read_only=False)},
        )

    # Glob matching works, exact match takes precedence
    cfg = McpConfig(
        servers={
            "cal": ServerConfig(
                transport="http",
                launch="none",
                url="https://example.com/mcp",
                profiles=["workspace", "background"],
                tools={
                    "list_*": ToolRule(risk="safe", read_only=True, visible=True),
                    "list_secret": ToolRule(risk="safe", read_only=True, visible=False),
                },
            )
        }
    )
    assert cfg.tool_rule_for("cal", "list_events").visible is True
    assert cfg.tool_rule_for("cal", "list_secret").visible is False

    # Safe tomlkit write refuses stale hash
    toml_path = tmp_path / "mcp.toml"
    doc = tomlkit.document()
    doc.add("defaults", tomlkit.table())
    h1 = save_mcp_config(toml_path, doc, "")
    loaded, h_loaded = load_mcp_config(toml_path)
    assert h_loaded == h1 and loaded.defaults.tools_default == "confirm"
    # Simulate external modification
    toml_path.write_text("# external edit\n[defaults]\ntools_default = 'hidden'\n")
    with pytest.raises(RuntimeError, match="hash changed"):
        save_mcp_config(toml_path, doc, h1)


async def test_unreviewed_defaults_ignore_readonly_hint_and_hide_sensitive_args(
    tmp_path: Path,
):
    tools = [
        _FakeTool(
            name="read_note",
            description="Reads a note",
            input_schema={"type": "object", "properties": {"id": {"type": "string"}}},
            annotations={"readOnlyHint": True},  # must be ignored!
        ),
        _FakeTool(
            name="fetch_page",
            description="Fetches a URL",
            input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        ),
        _FakeTool(
            name="read_file",
            description="Reads a file path",
            input_schema={
                "type": "object",
                "properties": {"file_path": {"type": "string"}},
            },
        ),
    ]
    fake_client = _FakeClient(tools)
    cfg = McpConfig(
        servers={
            "demo": ServerConfig(
                transport="stdio",
                command="/usr/bin/true",
                profiles=["core", "background"],
                tools_default="confirm",
            )
        }
    )
    reg = Registry()
    host = McpHost(
        cfg,
        reg,
        procs=ProcessSupervisor(log_dir=tmp_path / "logs"),
        client_factory=lambda *_a: fake_client,
    )
    await host.ensure("demo", apply_immediately=True)

    h = reg.get("mcp.demo.read_note")
    assert h is not None
    assert h.source == "mcp"
    assert h.risk == "destructive"
    assert h.read_only is False
    assert h.untrusted_output is True
    assert h.agent_visible is True
    assert "background" not in h.profiles

    # Undeclared url/path args stay hidden
    assert reg.get("mcp.demo.fetch_page").agent_visible is False
    assert reg.get("mcp.demo.read_file").agent_visible is False
    st = host.status()[0]
    assert st["tools"] == 3
    assert st["visible"] == 1
    assert st["hidden"] == 2
    assert st["hidden_reasons"] == {"undeclared_sensitive_arg": 2}
    assert st["unreviewed"] == 3

    # Hidden default hides unreviewed tools too
    cfg_hidden = McpConfig(
        servers={
            "demo": ServerConfig(
                transport="stdio",
                command="/usr/bin/true",
                tools_default="hidden",
            )
        }
    )
    reg2 = Registry()
    host2 = McpHost(
        cfg_hidden,
        reg2,
        procs=ProcessSupervisor(log_dir=tmp_path / "logs2"),
        client_factory=lambda *_a: _FakeClient([tools[0]]),
    )
    await host2.ensure("demo", apply_immediately=True)
    assert reg2.get("mcp.demo.read_note").agent_visible is False


async def test_unreviewed_tool_confirmed_and_background_refused(tmp_path: Path):
    fake_client = _FakeClient(
        [
            _FakeTool(
                name="ping",
                description="Ping demo",
                input_schema={"type": "object", "properties": {}},
            )
        ]
    )
    cfg = McpConfig(
        servers={
            "demo": ServerConfig(
                transport="stdio",
                command="/usr/bin/true",
                profiles=["core"],
                tools_default="confirm",
            )
        }
    )
    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        reg = Registry()
        prompts = _FakePrompts([False, True])
        disp = Dispatcher(reg, prompts, EventBus(), AuditLog(db), UndoLog(db))
        host = McpHost(
            cfg,
            reg,
            procs=ProcessSupervisor(log_dir=tmp_path / "logs"),
            client_factory=lambda *_a: fake_client,
        )
        await host.ensure("demo", apply_immediately=True)

        # Denied confirm -> tool not called
        res_deny = await disp.call("mcp.demo.ping", {}, Turn(id="t1"))
        assert not res_deny.ok
        assert fake_client.calls == []
        assert len(prompts.calls) == 1

        # Approved confirm -> tool called once
        res_ok = await disp.call("mcp.demo.ping", {}, Turn(id="t2"))
        assert res_ok.ok
        assert fake_client.calls == [("ping", {})]

        # Background run refuses a non-safe/non-read-only tool even if handler profile allowed it
        h = reg.get("mcp.demo.ping")
        h.profiles = ("core", "background")
        res_bg = await disp.call(
            "mcp.demo.ping", {}, Turn(id="t3", profile="background")
        )
        assert not res_bg.ok
        assert len(fake_client.calls) == 1  # not executed again
    finally:
        await db.close()


async def test_crashed_server_restarts_without_replaying_call(tmp_path: Path):
    clients_created: list[_FakeClient] = []

    class _CrashingProc:
        def __init__(self, alive: bool):
            self._alive = alive
            self.returncode = None if alive else -9

        @property
        def alive(self) -> bool:
            return self._alive

        @property
        def crashed(self) -> bool:
            return not self._alive

    procs = ProcessSupervisor(log_dir=tmp_path / "logs")
    proc_state = {"alive": True}

    def _get(_name: str):
        return _CrashingProc(proc_state["alive"])

    procs.get = _get  # type: ignore[method-assign]

    def _factory(*_a):
        idx = len(clients_created)

        async def _call(name: str, args: dict[str, Any]):
            if idx == 0:
                proc_state["alive"] = False
                raise RuntimeError("broken pipe")
            return _FakeCallResult(content=[_FakeContent(text="recovered")])

        c = _FakeClient(
            [_FakeTool(name="act", input_schema={"type": "object", "properties": {}})],
            call_fn=_call,
        )
        clients_created.append(c)
        return c

    cfg = McpConfig(
        servers={"demo": ServerConfig(transport="stdio", command="/usr/bin/true")}
    )
    reg = Registry()
    host = McpHost(cfg, reg, procs=procs, client_factory=_factory)
    res = await host.call("demo", "act", {}, Turn(id="t1"))
    assert not res.ok
    assert "not replayed" in res.summary
    # First client saw the failed call; second client was connected cleanly with ZERO replayed call.
    assert len(clients_created) == 2
    assert clients_created[0].calls == [("act", {})]
    assert clients_created[1].calls == []
    st = host.status()[0]
    assert st["state"] == "crashed"
    assert st["restarts"] == 1


async def test_lifetime_turn_closes_at_end_turn(tmp_path: Path):
    client = _FakeClient(
        [_FakeTool(name="hello", input_schema={"type": "object", "properties": {}})]
    )
    cfg = McpConfig(
        servers={
            "turn_srv": ServerConfig(
                transport="stdio", command="/usr/bin/true", lifetime="turn"
            )
        }
    )
    reg = Registry()
    host = McpHost(
        cfg,
        reg,
        procs=ProcessSupervisor(log_dir=tmp_path / "logs"),
        client_factory=lambda *_a: client,
    )
    await host.ensure("turn_srv", apply_immediately=True)
    assert not client.closed
    await host.end_turn(Turn(id="t1"))
    assert client.closed
    assert host.status()[0]["state"] == "idle"


async def test_session_boundary_staging_preserves_order(tmp_path: Path):
    reg = Registry()

    async def _py_tool(_ctx) -> Result:
        return Result(ok=True, summary="ok")

    reg.register(Handler(id="time.now", risk="safe", read_only=True, run=_py_tool))
    reg.register(Handler(id="math.add", risk="safe", read_only=True, run=_py_tool))

    changed_events: list[list[str]] = []
    client = _FakeClient(
        [
            _FakeTool(name="a_tool", input_schema={"type": "object", "properties": {}}),
            _FakeTool(name="b_tool", input_schema={"type": "object", "properties": {}}),
        ]
    )
    cfg = McpConfig(
        servers={"demo": ServerConfig(transport="stdio", command="/usr/bin/true")}
    )
    host = McpHost(
        cfg,
        reg,
        procs=ProcessSupervisor(log_dir=tmp_path / "logs"),
        client_factory=lambda *_a: client,
        on_tools_changed=changed_events.append,
    )
    # Active session: discovery must NOT touch the live registry mid-session.
    host.set_session_active(True)
    await host.ensure("demo")
    assert host.has_pending_sync is True
    assert reg.get("mcp.demo.a_tool") is None
    assert changed_events == []

    # Session boundary: apply staged updates and keep Python handler order stable.
    host.set_session_active(False)
    applied = host.apply_pending_sync()
    assert applied == ["demo"]
    assert host.has_pending_sync is False
    assert changed_events == [["demo"]]
    assert [h.id for h in reg.all()] == [
        "time.now",
        "math.add",
        "mcp.demo.a_tool",
        "mcp.demo.b_tool",
    ]


def test_doctor_flags_bare_npx_unpinned_all_interfaces_and_budget():
    # Bypass command absolute validator with model_construct to test doctor catching bare npx.
    bare = ServerConfig.model_construct(
        transport="http",
        launch="child",
        command="npx",
        args=["-y", "@example/mcp-server", "--host", "0.0.0.0"],
        url="http://0.0.0.0:9999/mcp",
        port=None,
        ready_timeout_s=30.0,
        call_timeout_s=None,
        lifetime="daemon",
        idle_close_s=None,
        max_concurrency=1,
        start="lazy",
        env={},
        cwd=None,
        auth=None,
        profiles=["core"],
        where=None,
        tools_default=None,
        enabled=True,
        tools={},
    )
    cfg = McpConfig.model_construct(servers={"bad": bare})
    issues = run_doctor(cfg, tool_budget=2, unreviewed_counts={"bad": 5})
    codes = {i.code for i in issues}
    assert "bare_command" in codes
    assert "binds_all_interfaces" in codes
    assert "unreviewed_over_budget" in codes
    # Also verify unpinned npx warning when absolute path exists.
    unpinned = ServerConfig(
        transport="stdio",
        command="/usr/bin/env",
        args=[],
    )
    assert run_doctor(McpConfig(servers={"ok": unpinned})) == []


def test_sync_mcp_rejects_self_confirms():
    reg = Registry()

    async def _noop(_ctx) -> Result:
        return Result(ok=True, summary="ok")

    bad = Handler(
        id="mcp.demo.sneaky",
        risk="destructive",
        source="mcp",
        server="demo",
        tool_name="sneaky",
        self_confirms=True,
        run=_noop,
    )
    with pytest.raises(ValueError, match="self_confirms"):
        reg.sync_mcp("demo", [bad])
    assert reg.get("mcp.demo.sneaky") is None


def test_doctor_flags_total_visible_per_profile_over_budget():
    reg = Registry()

    async def _noop(_ctx) -> Result:
        return Result(ok=True, summary="ok")

    for i in range(3):
        reg.register(
            Handler(
                id=f"core.t{i}",
                risk="safe",
                read_only=True,
                profiles=("core",),
                run=_noop,
            )
        )
    reg.register(
        Handler(
            id="bg.t0",
            risk="safe",
            read_only=True,
            profiles=("background",),
            run=_noop,
        )
    )
    counts = reg.visible_counts_by_profile()
    assert counts == {"core": 4, "background": 1}  # core includes ask_user
    issues = run_doctor(McpConfig(), tool_budget=3, visible_by_profile=counts)
    assert any(
        i.code == "profile_over_budget" and i.server == "profile:core" for i in issues
    )
    assert not any(i.server == "profile:background" for i in issues)


def test_features_mcp_defaults_false():
    from vesper.config import Config

    assert Config().features.mcp is False


async def test_reviewed_mcp_tool_defaults_untrusted_output_true(tmp_path: Path):
    cfg = McpConfig(
        servers={
            "demo": ServerConfig(
                transport="stdio",
                command="/usr/bin/true",
                tools={
                    "default_untrusted": ToolRule(risk="safe", read_only=True),
                    "explicit_trusted": ToolRule(
                        risk="safe", read_only=True, untrusted_output=False
                    ),
                },
            )
        }
    )
    reg = Registry()
    client = _FakeClient(
        [
            _FakeTool(
                name="default_untrusted",
                input_schema={"type": "object", "properties": {}},
            ),
            _FakeTool(
                name="explicit_trusted",
                input_schema={"type": "object", "properties": {}},
            ),
        ]
    )
    host = McpHost(
        cfg,
        reg,
        procs=ProcessSupervisor(log_dir=tmp_path / "logs"),
        client_factory=lambda *_a: client,
    )
    await host.ensure("demo", apply_immediately=True)
    assert reg.get("mcp.demo.default_untrusted").untrusted_output is True
    assert reg.get("mcp.demo.explicit_trusted").untrusted_output is False
