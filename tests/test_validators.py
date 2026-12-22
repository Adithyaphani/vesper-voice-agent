"""Tests for Phase 3 Step 3: URL/path validators, §3.4 schema hiding, and §3.5 budget gate."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel

from vesper.agent.adapters import tools_for_profile
from vesper.agent.budget import budget_ok
from vesper.agent.langchain_backend import LangChainBackend
from vesper.bus import EventBus
from vesper.config import Config, FilesConfig, LocalModelConfig, ModelsConfig
from vesper.db import Db
from vesper.eval.scripted import ScriptedModel
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.registry import Handler, Registry
from vesper.handlers.result import Result
from vesper.handlers.undo import UndoLog
from vesper.handlers.validators import (
    ArgRefused,
    UrlPolicy,
    validate_path,
    validate_url,
)
from vesper.mcp import McpConfig, McpHost, ProcessSupervisor, ServerConfig, ToolRule
from vesper.protocol import EventType

# --- Guide §3.2 URL validator tests (offline with injected resolver) ---


def _pub(_host: str) -> list[str]:
    return ["93.184.216.34"]


_DEFAULT_POLICY = UrlPolicy()


def _ok(url: str, policy: UrlPolicy = _DEFAULT_POLICY, resolver=_pub) -> str:
    return validate_url(url, policy, resolver)


def _bad(url: str, policy: UrlPolicy = _DEFAULT_POLICY, resolver=_pub) -> None:
    with pytest.raises(ArgRefused):
        validate_url(url, policy, resolver)


def test_url_good():
    assert (
        _ok("https://en.wikipedia.org/wiki/Python")
        == "https://en.wikipedia.org/wiki/Python"
    )
    assert _ok("https://Example.COM/a?b=1") == "https://example.com/a?b=1"


def test_url_scheme():
    for u in [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,hi",
        "ftp://example.com/x",
        "http://example.com/",
    ]:
        _bad(u)
    assert _ok("http://example.com/", UrlPolicy(allow_http=True))


def test_url_internal():
    for u in [
        "https://localhost/",
        "https://127.0.0.1/",
        "https://192.168.1.5/",
        "https://[::1]/",
        "https://10.0.0.1:443/",
        "https://2130706433/",
        "https://0x7f000001/",
        "https://printer.local/",
        "https://nas.internal/",
        "https://intranet/",
        "https://169.254.169.254/latest/meta-data/",
    ]:
        _bad(u)


def test_url_creds_ports_ws():
    for u in [
        "https://user:pw@example.com/",
        "https://example.com@evil.com/",
        "https://example.com:8080/",
        "https://exa mple.com/",
        "https://example.com/\nx",
        "",
    ]:
        _bad(u)


def test_url_resolve_private():
    _bad("https://rebind.example.com/", resolver=lambda _h: ["10.0.0.5"])
    _bad(
        "https://rebind.example.com/",
        resolver=lambda _h: ["93.184.216.34", "127.0.0.1"],
    )
    _bad("https://v6.example.com/", resolver=lambda _h: ["::ffff:127.0.0.1"])
    _bad("https://nx.example.com/", resolver=lambda _h: [])


def test_url_domains():
    p = UrlPolicy(domains=("*.wikipedia.org", "github.com"))
    _ok("https://en.wikipedia.org/x", p)
    _ok("https://github.com/a", p)
    for u in [
        "https://wikipedia.org/",
        "https://evilwikipedia.org/",
        "https://wikipedia.org.evil.com/",
        "https://api.github.com/",
    ]:
        _bad(u, p)


# --- Guide §3.3 Path validator tests ---


def test_path_validator_blocks_escape_symlink_deny_and_missing(tmp_path: Path):
    docs = tmp_path / "Documents"
    docs.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    good = docs / "report.txt"
    good.write_text("ok", encoding="utf-8")
    env_file = docs / ".env"
    env_file.write_text("API_KEY=123", encoding="utf-8")
    link = docs / "escape.txt"
    link.symlink_to(outside)

    roots = [str(docs)]
    deny_paths = ["~/.ssh"]
    deny_names = [".env", "id_rsa*"]

    # Valid existing file passes
    assert (
        validate_path(str(good), roots, deny_paths, deny_names, must_exist=True)
        == good.resolve()
    )
    # Symlink out of roots refused
    with pytest.raises(ArgRefused):
        validate_path(str(link), roots, deny_paths, deny_names)
    # .. traversal refused
    with pytest.raises(ArgRefused):
        validate_path(str(docs / ".." / "outside.txt"), roots, deny_paths, deny_names)
    # Deny-listed name refused
    with pytest.raises(ArgRefused):
        validate_path(str(env_file), roots, deny_paths, deny_names)
    # ~/.ssh refused even if home were somehow a root
    with pytest.raises(ArgRefused):
        validate_path("~/.ssh/id_rsa", [str(Path.home())], deny_paths, deny_names)
    # Missing file refused for read tools (must_exist=True)
    with pytest.raises(ArgRefused):
        validate_path(
            str(docs / "missing.txt"), roots, deny_paths, deny_names, must_exist=True
        )


# --- Dispatcher typed-arg & first-visit-per-session confirmation tests ---


class _FakePrompts:
    def __init__(self, answers: list[Any]):
        self._answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    async def open(self, kind: str, turn_id: str, text: str, **kw: Any) -> Any:
        self.calls.append({"kind": kind, "text": text, "risk": kw.get("risk")})
        return self._answers.pop(0) if self._answers else None


class _UrlArgs(BaseModel):
    url: str


async def test_dispatcher_url_validation_and_first_visit_session_confirm(
    tmp_path: Path,
):
    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        reg = Registry()
        seen_urls: list[str] = []

        async def _fetch(_ctx, url: str) -> Result:
            seen_urls.append(url)
            return Result(ok=True, summary=f"fetched {url}")

        reg.register(
            Handler(
                id="mcp.browser.navigate",
                risk="safe",
                read_only=False,
                source="mcp",
                server="browser",
                tool_name="navigate",
                typed_args={"url": "url"},
                url_domains=("*.wikipedia.org", "github.com"),
                args_model=_UrlArgs,
                run=_fetch,
            )
        )
        prompts = _FakePrompts([True, True])
        disp = Dispatcher(
            reg,
            prompts,
            EventBus(),
            AuditLog(db),
            UndoLog(db),
            url_resolver=lambda _h: ["93.184.216.34"],
        )

        # Disallowed domain -> refused with generic message, no prompt, no execution
        r_bad = await disp.call(
            "mcp.browser.navigate",
            {"url": "https://evil.example.com/"},
            Turn(id="t1", session_id="s1"),
        )
        assert not r_bad.ok
        assert r_bad.summary == "that address is not allowed"
        assert prompts.calls == []
        assert seen_urls == []

        # First visit to github.com in s1 -> prompts once with host name
        r1 = await disp.call(
            "mcp.browser.navigate",
            {"url": "https://github.com/a"},
            Turn(id="t2", session_id="s1"),
        )
        assert r1.ok
        assert len(prompts.calls) == 1
        assert "github.com" in prompts.calls[0]["text"]

        # Second visit to github.com in same session s1 -> no second confirm prompt
        r2 = await disp.call(
            "mcp.browser.navigate",
            {"url": "https://github.com/b"},
            Turn(id="t3", session_id="s1"),
        )
        assert r2.ok
        assert len(prompts.calls) == 1

        # First visit to github.com in a NEW session s2 -> prompts again
        r3 = await disp.call(
            "mcp.browser.navigate",
            {"url": "https://github.com/c"},
            Turn(id="t4", session_id="s2"),
        )
        assert r3.ok
        assert len(prompts.calls) == 2
    finally:
        await db.close()


async def test_dispatcher_merges_first_visit_and_risk_into_one_confirm(tmp_path: Path):
    """A call needing both first-visit domain confirm and risk/untrusted confirm asks ONCE."""
    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        reg = Registry()
        seen_urls: list[str] = []

        async def _submit(_ctx, url: str) -> Result:
            seen_urls.append(url)
            return Result(ok=True, summary=f"submitted {url}")

        reg.register(
            Handler(
                id="mcp.browser.submit",
                risk="destructive",
                read_only=False,
                source="mcp",
                server="browser",
                tool_name="submit",
                typed_args={"url": "url"},
                url_domains=("github.com",),
                args_model=_UrlArgs,
                describe=lambda a: f"submit form at {a['url']}",
                run=_submit,
            )
        )
        # Single "yes" for call 1 (first visit + destructive), single "yes" for call 2 (destructive only).
        prompts = _FakePrompts([True, True])
        disp = Dispatcher(
            reg,
            prompts,
            EventBus(),
            AuditLog(db),
            UndoLog(db),
            url_resolver=lambda _h: ["93.184.216.34"],
        )

        # Call 1: first visit + destructive -> ONE prompt naming host and action
        r1 = await disp.call(
            "mcp.browser.submit",
            {"url": "https://github.com/form"},
            Turn(id="t1", session_id="s1", saw_untrusted=True),
        )
        assert r1.ok
        assert len(prompts.calls) == 1
        assert "github.com" in prompts.calls[0]["text"]
        assert "submit form" in prompts.calls[0]["text"]
        assert "Based on content I read" in prompts.calls[0]["text"]

        # Call 2 in same session: host already marked visited, only destructive action confirm runs
        r2 = await disp.call(
            "mcp.browser.submit",
            {"url": "https://github.com/form2"},
            Turn(id="t2", session_id="s1"),
        )
        assert r2.ok
        assert len(prompts.calls) == 2
        assert "visiting github.com" not in prompts.calls[1]["text"]
        assert "submit form" in prompts.calls[1]["text"]
    finally:
        await db.close()


# --- Guide §3.4 undeclared vs declared sensitive MCP arguments ---


@dataclass
class _FakeTool:
    name: str
    description: str = ""
    input_schema: dict[str, Any] | None = None


class _FakeClient:
    def __init__(self, tools: list[_FakeTool]):
        self._tools = tools

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def list_tools(self):
        return list(self._tools)

    async def call_tool(self, name: str, args: dict[str, Any]):
        return None


async def test_undeclared_url_and_format_hidden_declared_visible(tmp_path: Path):
    tools = [
        _FakeTool(
            name="raw_href",
            input_schema={"type": "object", "properties": {"href": {"type": "string"}}},
        ),
        _FakeTool(
            name="uri_fmt",
            input_schema={
                "type": "object",
                "properties": {"target": {"type": "string", "format": "uri"}},
            },
        ),
        _FakeTool(
            name="cwd_tool",
            input_schema={"type": "object", "properties": {"cwd": {"type": "string"}}},
        ),
        _FakeTool(
            name="declared_fetch",
            input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        ),
    ]
    cfg = McpConfig(
        servers={
            "web": ServerConfig(
                transport="stdio",
                command="/usr/bin/true",
                tools_default="confirm",
                tools={
                    "declared_fetch": ToolRule(
                        risk="safe",
                        read_only=True,
                        visible=True,
                        args={"url": "url"},
                        domains=["github.com"],
                    )
                },
            )
        }
    )
    reg = Registry()
    host = McpHost(
        cfg,
        reg,
        procs=ProcessSupervisor(log_dir=tmp_path / "logs"),
        client_factory=lambda *_a: _FakeClient(tools),
    )
    await host.ensure("web", apply_immediately=True)

    assert reg.get("mcp.web.raw_href").agent_visible is False
    assert reg.get("mcp.web.uri_fmt").agent_visible is False
    assert reg.get("mcp.web.cwd_tool").agent_visible is False
    h = reg.get("mcp.web.declared_fetch")
    assert h is not None
    assert h.agent_visible is True
    assert h.typed_args == {"url": "url"}
    assert h.url_domains == ("github.com",)
    st = host.status()[0]
    assert st["visible"] == 1
    assert st["hidden"] == 3
    assert st["hidden_reasons"] == {"undeclared_sensitive_arg": 3}


# --- Guide §3.5 tool-budget gate tests ---


async def test_budget_gate_refuses_60_over_55_and_allows_55(tmp_path: Path):
    async def _noop(_ctx) -> Result:
        return Result(ok=True, summary="ok")

    async def _run_with_count(n_handlers: int, budget: int):
        cfg = Config(models=ModelsConfig(local=LocalModelConfig(tool_budget=budget)))
        db = Db(tmp_path / f"v_{n_handlers}.db")
        await db.open()
        conn = await aiosqlite.connect(tmp_path / f"c_{n_handlers}.sqlite")
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        reg = Registry()
        for i in range(n_handlers):
            reg.register(
                Handler(id=f"t.tool_{i}", risk="safe", read_only=True, run=_noop)
            )
        bus = EventBus()
        disp = Dispatcher(reg, _FakePrompts([]), bus, AuditLog(db), UndoLog(db))
        tools = tools_for_profile(reg, disp, "core")
        llm = ScriptedModel(script=["say:OK"])
        backend = LangChainBackend(cfg, tools, saver, llm=llm)
        try:
            evs = [ev async for ev in backend.run("t1", "hello")]
            return backend.num_tools, evs, llm
        finally:
            await db.close()
            await conn.close()

    assert (
        budget_ok(
            Config(models=ModelsConfig(local=LocalModelConfig(tool_budget=55))), 55
        )
        is True
    )
    assert (
        budget_ok(
            Config(models=ModelsConfig(local=LocalModelConfig(tool_budget=55))), 60
        )
        is False
    )

    # 59 handlers + 1 ask_user = 60 visible tools > 55 -> refused cleanly without calling model
    n_over, evs_over, llm_over = await _run_with_count(59, 55)
    assert n_over == 60
    answers_over = [e.data["text"] for e in evs_over if e.type is EventType.ANSWER]
    assert len(answers_over) == 1
    assert "60" in answers_over[0] and "55" in answers_over[0]
    assert llm_over.seen_messages == []

    # 54 handlers + 1 ask_user = 55 visible tools <= 55 -> runs normally
    n_ok, evs_ok, _llm_ok = await _run_with_count(54, 55)
    assert n_ok == 55
    answers_ok = [e.data["text"] for e in evs_ok if e.type is EventType.ANSWER]
    assert answers_ok == ["OK"]


class _PathArgs(BaseModel):
    path: str


async def test_dispatcher_path_validation_refuses_escape_and_allows_root(
    tmp_path: Path,
):
    docs = tmp_path / "Documents"
    docs.mkdir()
    good = docs / "note.txt"
    good.write_text("hi", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("no", encoding="utf-8")
    link = docs / "link.txt"
    link.symlink_to(outside)

    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        reg = Registry()
        seen: list[str] = []

        async def _read(_ctx, path: str) -> Result:
            seen.append(path)
            return Result(ok=True, summary="read ok")

        reg.register(
            Handler(
                id="mcp.fs.read",
                risk="safe",
                read_only=True,
                source="mcp",
                server="fs",
                tool_name="read",
                typed_args={"path": "path"},
                args_model=_PathArgs,
                run=_read,
            )
        )
        disp = Dispatcher(
            reg,
            _FakePrompts([]),
            EventBus(),
            AuditLog(db),
            UndoLog(db),
            files_cfg=FilesConfig(
                allowed_roots=[str(docs)], deny_paths=["~/.ssh"], deny_names=[".env"]
            ),
        )
        r_bad = await disp.call("mcp.fs.read", {"path": str(link)}, Turn(id="t1"))
        assert not r_bad.ok
        assert r_bad.summary == "that path is not allowed"
        assert seen == []

        r_ok = await disp.call("mcp.fs.read", {"path": str(good)}, Turn(id="t2"))
        assert r_ok.ok
        assert seen == [str(good.resolve())]
    finally:
        await db.close()
