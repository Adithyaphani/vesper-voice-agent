"""Tests for Phase 3 Step 5: model table, cloud breaker, local_only, router fixes, browser domains, and local model error."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import openai
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

import vesper.router.tier1 as tier1_mod
from vesper.agent.adapters import tools_for_profile
from vesper.agent.breaker import Breaker
from vesper.agent.langchain_backend import LangChainBackend
from vesper.agent.models import (
    CLOUD_FALLBACK_NOTICE,
    LOCAL_UNAVAILABLE_MESSAGE,
    ModelRoutingBackend,
    ModelTable,
    make_chat_model,
    validate_configured_models,
)
from vesper.backends.fake import FakeWindowManager
from vesper.backends.select import select_backend
from vesper.bus import EventBus
from vesper.config import (
    Config,
    ModelConfig,
    ModelsConfig,
    ProfileConfig,
    ProfilesConfig,
    RouterConfig,
)
from vesper.db import Db
from vesper.eval.scripted import ScriptedModel
from vesper.files.workingset import WorkingSet
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.files import register_file_handlers, register_undo_handler
from vesper.handlers.registry import Handler, Registry
from vesper.handlers.reminders import register_reminder_handlers
from vesper.handlers.result import Result
from vesper.handlers.session import register_session_handlers
from vesper.handlers.system import (
    register_calc_handlers,
    register_system_handlers,
    register_time_handlers,
)
from vesper.handlers.undo import UndoLog
from vesper.handlers.windows import register_window_handlers
from vesper.index.apps import AppIndex
from vesper.index.bookmarks import BookmarkIndex
from vesper.index.files import FileIndex
from vesper.index.music import MusicIndex
from vesper.index.recents import RecentIndex
from vesper.index.store import EntityStore
from vesper.mcp.config import McpConfig, ServerConfig, ToolRule
from vesper.mcp.doctor import run_doctor
from vesper.mcp.sync import build_mcp_handlers
from vesper.prompts import Prompts
from vesper.protocol import Event, State
from vesper.protocol import EventType as T
from vesper.router.intents import (
    COMMAND_SESSION_INTENT_FILES,
    WINDOW_INTENT_FILES,
    load_intents,
)
from vesper.router.semantic import OnnxEmbedder, SemanticRouter
from vesper.router.slots import default_slot_registry
from vesper.router.tier1 import Tier1Router
from vesper.sched.prefs import Prefs
from vesper.sched.runner import JobRunner
from vesper.sched.store import JobStore
from vesper.session_ids import SessionIds
from vesper.state import StateMachine
from vesper.supervisor import Supervisor


class _FakeClock:
    def __init__(self, t: float = 100.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, delta: float) -> None:
        self.t += delta


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _cloud_cfg(
    *,
    port: int | None = None,
    daily_token_cap: int | None = None,
    deny_tools: list[str] | None = None,
    core_model: str = "cloud",
    state_dir: Path | None = None,
) -> Config:
    p = port or _unused_loopback_port()
    return Config(
        models=ModelsConfig(
            cloud=ModelConfig(
                kind="openai_compat",
                base_url=f"http://127.0.0.1:{p}/v1",
                model="fake-cloud-model",
                request_timeout_s=1.0,
                daily_token_cap=daily_token_cap,
                deny_tools=list(deny_tools or []),
            )
        ),
        profiles=ProfilesConfig(core=ProfileConfig(model=core_model)),
        **({"state_dir": state_dir} if state_dir is not None else {}),
    )


# ---------------------------------------------------------------------------
# 1. Circuit breaker state machine (injected clock)
# ---------------------------------------------------------------------------


def test_breaker_opens_after_three_failures_and_half_opens_after_cooldown():
    clk = _FakeClock(100.0)
    brk = Breaker(failures_to_open=3, window_s=60.0, cooldown_s=120.0, clock=clk)

    assert brk.state == "closed"
    assert brk.allow() is True

    brk.failure()
    clk.advance(10.0)
    brk.failure()
    assert brk.state == "closed"
    assert brk.allow() is True

    clk.advance(10.0)
    brk.failure()
    assert brk.state == "open"
    assert brk.allow() is False

    # Still open just before cooldown expires.
    clk.advance(119.0)
    assert brk.state == "open"
    assert brk.allow() is False

    # Half-open after cooldown: allows exactly one probe.
    clk.advance(1.0)
    assert brk.state == "half_open"
    assert brk.allow() is True
    assert brk.allow() is False

    # Failed probe re-opens for a full cooldown window.
    brk.failure()
    assert brk.state == "open"
    assert brk.allow() is False

    # Probe succeeds after next cooldown -> closed again.
    clk.advance(120.0)
    assert brk.state == "half_open"
    assert brk.allow() is True
    brk.success()
    assert brk.state == "closed"
    assert brk.allow() is True


def test_breaker_sliding_window_expires_old_failures():
    clk = _FakeClock(0.0)
    brk = Breaker(failures_to_open=3, window_s=60.0, cooldown_s=120.0, clock=clk)

    brk.failure()
    clk.advance(30.0)
    brk.failure()
    clk.advance(65.0)  # both earlier failures are now > 60s old
    brk.failure()
    assert brk.state == "closed"


# ---------------------------------------------------------------------------
# 2. Startup key validation (no silent fallback) & daily_token_cap
# ---------------------------------------------------------------------------


def test_cloud_profile_missing_key_fails_at_startup_without_fallback():
    cfg = _cloud_cfg(core_model="cloud")

    def _missing_secret(name: str) -> str:
        raise RuntimeError(f"missing {name}")

    with pytest.raises(RuntimeError, match="missing its API key"):
        validate_configured_models(cfg, secret_getter=_missing_secret)


def test_daily_token_cap_behaves_like_open_breaker():
    clk = _FakeClock(10.0)
    cfg = _cloud_cfg(daily_token_cap=1000)
    table = ModelTable(cfg, clock=clk, date_clock=lambda: "2026-12-23")

    assert table.allow_cloud("cloud") is True
    table.record_tokens("cloud", 600)
    assert table.cap_reached("cloud") is False
    assert table.allow_cloud("cloud") is True

    table.record_tokens("cloud", 400)
    assert table.cap_reached("cloud") is True
    assert table.allow_cloud("cloud") is False


# ---------------------------------------------------------------------------
# 3. Fault tests: dead port during cloud turn -> local fallback + rest state
# ---------------------------------------------------------------------------


async def test_dead_port_cloud_turn_falls_back_to_local_and_supervisor_recovers(
    tmp_path: Path,
):
    dead_port = _unused_loopback_port()
    cfg = _cloud_cfg(port=dead_port, core_model="cloud", state_dir=tmp_path)
    clk = _FakeClock(50.0)
    table = ModelTable(cfg, clock=clk)

    conn = await aiosqlite.connect(tmp_path / "agent.sqlite")
    try:
        saver = AsyncSqliteSaver(conn)
        await saver.setup()

        local_llm = ScriptedModel(
            script=[
                "say:Local reply one.",
                "say:Local reply two.",
                "say:Local reply three.",
                "say:Local reply four.",
            ]
        )
        cloud_llm = make_chat_model(
            cfg,
            "cloud",
            cfg.models.get("cloud"),
            secret_getter=lambda _name: "fake-key-for-dead-port",
        )
        local_backend = LangChainBackend(
            cfg, [], saver, llm=local_llm, model_name="local", is_cloud=False
        )
        cloud_backend = LangChainBackend(
            cfg,
            [],
            saver,
            llm=cloud_llm,
            model_name="cloud",
            is_cloud=True,
            raise_on_unavailable=True,
        )
        routing = ModelRoutingBackend(
            cfg,
            local_backend,
            cloud_backends={"cloud": cloud_backend},
            table=table,
        )

        bus = EventBus()
        q, _ = bus.subscribe()
        sm = StateMachine(bus)
        sup = Supervisor(cfg, bus, sm, routing)

        def _drain() -> list[Event]:
            out: list[Event] = []
            while not q.empty():
                out.append(q.get_nowait())
            return out

        # Turn 1: cloud hits dead port -> finishes on local, no cloud mark, supervisor returns to IDLE.
        assert sup.start_text_turn("hello") is True
        await sup.wait_current_turn()
        assert sm.get() == State.IDLE.value

        seen = _drain()
        answers = [e for e in seen if e.type is T.ANSWER]
        assert len(answers) == 1
        assert CLOUD_FALLBACK_NOTICE in answers[0].data["text"].lower()
        assert answers[0].data.get("model") == "local"
        assert not answers[0].data.get("cloud")

        # Next turn still works; after 3 total cloud failures, breaker opens.
        for _ in range(2):
            assert sup.start_text_turn("hello again") is True
            await sup.wait_current_turn()
            assert sm.get() == State.IDLE.value
            seen.extend(_drain())
        assert table.breaker_for("cloud").state == "open"

        # 4th turn: breaker is open so cloud isn't even attempted, still finishes on local cleanly.
        assert sup.start_text_turn("fourth turn") is True
        await sup.wait_current_turn()
        assert sm.get() == State.IDLE.value
        seen.extend(_drain())
        assert len([e for e in seen if e.type is T.ANSWER]) == 4

        # After cooldown, breaker half-opens.
        clk.advance(120.0)
        assert table.breaker_for("cloud").state == "half_open"
    finally:
        await conn.close()


async def test_local_profile_never_falls_back_to_cloud(tmp_path: Path):
    """One-way guarantee: a local-profile turn never escalates to cloud."""
    dead_port = _unused_loopback_port()
    cfg = _cloud_cfg(port=dead_port, core_model="local")
    cfg.llm.base_url = f"http://127.0.0.1:{dead_port}/v1"
    cfg.llm.request_timeout_s = 1.0

    cloud_called = False

    class _SentinelCloud:
        async def run(self, *_a: Any, **_kw: Any):
            nonlocal cloud_called
            cloud_called = True
            yield Event(type=T.ANSWER, data={"text": "should never run"})

    conn = await aiosqlite.connect(tmp_path / "agent.sqlite")
    try:
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        local_backend = LangChainBackend(
            cfg, [], saver, model_name="local", is_cloud=False
        )
        routing = ModelRoutingBackend(
            cfg, local_backend, cloud_backends={"cloud": _SentinelCloud()}
        )
        events = [ev async for ev in routing.run("t1", "hi")]
        assert cloud_called is False
        errs = [e for e in events if e.type is T.ERROR]
        assert len(errs) == 1
        assert errs[0].data["code"] == "model_unavailable"
        assert errs[0].data["message"] == LOCAL_UNAVAILABLE_MESSAGE
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# 4. Property test: local_only & deny_tools never in cloud tools; dispatcher refuses; audit logs model
# ---------------------------------------------------------------------------


async def test_property_local_only_and_deny_tools_excluded_from_cloud_and_refused_by_dispatcher(
    tmp_path: Path,
):
    db = Db(tmp_path / "vesper.db")
    try:
        await db.open()
        cfg = _cloud_cfg(deny_tools=["volume.set"])
        bus = EventBus()
        sm = StateMachine(bus)
        prompts = Prompts(bus, sm)
        sessions = SessionIds()
        ws = WorkingSet()
        store = EntityStore(
            apps=AppIndex(app_dirs=[], desktop_override="KDE"),
            files=FileIndex(db, roots=[], deny_paths=[], deny_names=[]),
            music=MusicIndex(
                music_dirs=[],
                video_dirs=[],
                allowed_roots=[],
                deny_paths=[],
                deny_names=[],
            ),
            bookmarks=BookmarkIndex(enabled=False),
            recents=RecentIndex(
                db, roots=[], deny_paths=[], deny_names=[], xbel_path=tmp_path / "none"
            ),
        )
        _d, backends = select_backend(env_desktop="KDE", windows=FakeWindowManager([]))
        reg = Registry()
        register_time_handlers(reg)
        register_calc_handlers(reg)
        register_session_handlers(reg, sessions)
        register_system_handlers(reg, backends, store, cfg)
        register_window_handlers(reg, backends)
        register_file_handlers(reg, store, ws, cfg, backends)
        prefs = Prefs(db)
        job_store = JobStore(db)
        job_runner = JobRunner(job_store, bus, cfg.scheduler)
        register_reminder_handlers(reg, prefs, job_store, job_runner)
        audit = AuditLog(db)
        undo = UndoLog(db)
        disp = Dispatcher(reg, prompts, bus, audit, undo)
        register_undo_handler(reg, disp, undo)

        # Register an additional explicit local_only handler for property coverage.
        async def _secret_local(_ctx: Any) -> Result:
            return Result(ok=True, summary="secret")

        reg.register(
            Handler(
                id="local.secret_read",
                risk="safe",
                read_only=True,
                local_only=True,
                run=_secret_local,
            )
        )

        cloud_cfg = cfg.models.get("cloud")
        assert cloud_cfg is not None
        cloud_tools = tools_for_profile(
            reg, disp, "core", model_cfg=cloud_cfg, profile_cfg=cfg.profiles.core
        )
        cloud_tool_names = {t.name for t in cloud_tools}

        # Property check across every handler in the registry.
        for h in reg.all():
            mname = reg.model_name(h)
            if h.local_only or h.id == "clipboard.read" or h.id in cloud_cfg.deny_tools:
                assert mname not in cloud_tool_names, (
                    f"{h.id} ({mname}) leaked into cloud tool list"
                )

        # Dispatcher refuses local_only and deny_tools on a cloud turn, and audit records the model name.
        cloud_turn = Turn(
            id="t-cloud",
            session_id="s-cloud",
            utterance="read clipboard",
            model="cloud",
            is_cloud=True,
            deny_tools=frozenset({"clipboard.read", "volume.set"}),
        )
        res_clip = await disp.call("clipboard.read", {}, cloud_turn)
        assert res_clip.ok is False
        assert "cloud" in res_clip.summary.lower()

        res_local_only = await disp.call("local.secret_read", {}, cloud_turn)
        assert res_local_only.ok is False

        res_denied = await disp.call("volume.set", {"percent": 50}, cloud_turn)
        assert res_denied.ok is False

        rows = await audit.recent(10)
        assert len(rows) >= 3
        for row in rows[:3]:
            assert row["model"] == "cloud"
            assert row["refused"] == "not available for cloud models"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 5. Item 2: router.ask = 0.89 & real-embedder fallthrough for "set a reminder" / "what's up"
# ---------------------------------------------------------------------------


async def test_router_ask_default_is_089_and_real_embedder_falls_through(
    tmp_path: Path,
):
    assert RouterConfig().ask == 0.89

    embed_dir = Path("models/embed/bge-small-en-v1.5")
    if not embed_dir.exists():
        pytest.skip("bge-small-en-v1.5 model not present")

    db = Db(tmp_path / "vesper.db")
    try:
        await db.open()
        cfg = Config(state_dir=tmp_path, data_dir=tmp_path)
        bus = EventBus()
        sm = StateMachine(bus)
        prompts = Prompts(bus, sm)
        sessions = SessionIds()
        ws = WorkingSet()
        store = EntityStore(
            apps=AppIndex(app_dirs=[], desktop_override="KDE"),
            files=FileIndex(db, roots=[], deny_paths=[], deny_names=[]),
            music=MusicIndex(
                music_dirs=[],
                video_dirs=[],
                allowed_roots=[],
                deny_paths=[],
                deny_names=[],
            ),
            bookmarks=BookmarkIndex(enabled=False),
            recents=RecentIndex(
                db, roots=[], deny_paths=[], deny_names=[], xbel_path=tmp_path / "none"
            ),
        )
        _d, backends = select_backend(env_desktop="KDE", windows=FakeWindowManager([]))
        reg = Registry()
        register_time_handlers(reg)
        register_calc_handlers(reg)
        register_session_handlers(reg, sessions)
        register_system_handlers(reg, backends, store, cfg)
        register_window_handlers(reg, backends)
        register_file_handlers(reg, store, ws, cfg, backends)
        prefs = Prefs(db)
        job_store = JobStore(db)
        job_runner = JobRunner(job_store, bus, cfg.scheduler)
        register_reminder_handlers(reg, prefs, job_store, job_runner)
        disp = Dispatcher(reg, prompts, bus, AuditLog(db), UndoLog(db))
        register_undo_handler(reg, disp, UndoLog(db))

        sreg = default_slot_registry()
        store.register_slot_resolvers(sreg, working_set=ws, cfg=cfg)
        intents = load_intents(
            None,
            reg,
            sreg,
            skip_files=WINDOW_INTENT_FILES | COMMAND_SESSION_INTENT_FILES,
        )
        embedder = OnnxEmbedder(embed_dir)
        sem = SemanticRouter(
            intents,
            embedder,
            prompts,
            bus,
            db=db,
            accept=cfg.router.accept,
            ask=cfg.router.ask,
            connectors=cfg.router.connectors,
            length_margin=cfg.router.length_margin,
        )

        for phrase in ("set a reminder", "what's up"):
            dec = await sem.route(Turn(id="t-real", utterance=phrase))
            assert dec.tier == 0 and dec.intent is None, (
                f"{phrase!r} unexpectedly matched {dec}"
            )
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 6. Item 3: no _COMMAND_VERBS; connector in {text}/{query} falls through; files.search index exception
# ---------------------------------------------------------------------------


async def test_tier1_connector_rule_without_command_verbs_and_files_search_index_exception(
    tmp_path: Path,
):
    assert not hasattr(tier1_mod, "_COMMAND_VERBS")

    db = Db(tmp_path / "vesper.db")
    try:
        await db.open()
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "salt_and_pepper.txt").write_text("recipe", encoding="utf-8")

        cfg = Config(state_dir=tmp_path, data_dir=tmp_path)
        bus = EventBus()
        sm = StateMachine(bus)
        prompts = Prompts(bus, sm)
        sessions = SessionIds()
        ws = WorkingSet()
        fidx = FileIndex(db, roots=[str(docs)], deny_paths=[], deny_names=[])
        await fidx.refresh(full=True)
        store = EntityStore(
            apps=AppIndex(app_dirs=[], desktop_override="KDE"),
            files=fidx,
            music=MusicIndex(
                music_dirs=[],
                video_dirs=[],
                allowed_roots=[],
                deny_paths=[],
                deny_names=[],
            ),
            bookmarks=BookmarkIndex(enabled=False),
            recents=RecentIndex(
                db, roots=[], deny_paths=[], deny_names=[], xbel_path=tmp_path / "none"
            ),
        )
        _d, backends = select_backend(env_desktop="KDE", windows=FakeWindowManager([]))
        reg = Registry()
        register_time_handlers(reg)
        register_calc_handlers(reg)
        register_session_handlers(reg, sessions)
        register_system_handlers(reg, backends, store, cfg)
        register_file_handlers(reg, store, ws, cfg, backends)
        prefs = Prefs(db)
        job_store = JobStore(db)
        job_runner = JobRunner(job_store, bus, cfg.scheduler)
        register_reminder_handlers(reg, prefs, job_store, job_runner)
        undo = UndoLog(db)
        disp = Dispatcher(reg, prompts, bus, AuditLog(db), undo)
        register_undo_handler(reg, disp, undo)

        sreg = default_slot_registry()
        store.register_slot_resolvers(sreg, working_set=ws, cfg=cfg)
        intents = load_intents(
            None,
            reg,
            sreg,
            skip_files=WINDOW_INTENT_FILES | COMMAND_SESSION_INTENT_FILES,
        )
        router = Tier1Router(
            intents,
            sreg,
            prompts,
            bus,
            connectors=cfg.router.connectors,
            file_name_exists=fidx.has_exact_name,
        )

        # All connector utterances fall through to the agent (Tier 0).
        for phrase in (
            "find the report and summarize it",
            "remind me to buy milk and eggs",
            "remind me at 9 am to buy milk and eggs",
            "find the budget file and remind me to review it tomorrow at 9 a.m.",
        ):
            dec = await router.route(Turn(id="t-conn", utterance=phrase))
            assert dec.tier == 0, f"{phrase!r} -> {dec}"
        # Utterances matching a Tier-1 template with a connector in {text}/{query} skip Tier 2.
        dec_rem = await router.route(
            Turn(id="t-rem-conn", utterance="remind me at 9 am to buy milk and eggs")
        )
        assert dec_rem.tier == 0 and dec_rem.skip_tier2 is True

        # Exact file name match (underscore treated as space) stays Tier 1.
        dec_hit = await router.route(Turn(id="t-hit", utterance="find salt and pepper"))
        assert dec_hit.tier == 1 and dec_hit.intent == "files.search"
        assert dec_hit.args["query"] == "salt and pepper"

        # Without a matching file in the index, a connector query falls through.
        dec_miss = await router.route(
            Turn(id="t-miss", utterance="find bread and butter")
        )
        assert dec_miss.tier == 0 and dec_miss.skip_tier2 is True
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 7. Item 4: ADR 0007 domains enforcement on browser-profile MCP servers
# ---------------------------------------------------------------------------


def test_browser_profile_url_tool_requires_domains_in_sync_and_doctor():
    tool_schema = {
        "name": "navigate",
        "description": "Open a web page",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    }

    async def _call(_srv: str, _tool: str, _args: dict[str, Any], _turn: Any) -> Result:
        return Result(ok=True, summary="ok")

    cfg_missing = McpConfig(
        servers={
            "web": ServerConfig(
                enabled=True,
                transport="stdio",
                command="/bin/echo",
                profiles=["browser"],
                tools={
                    "navigate": ToolRule(
                        risk="safe",
                        read_only=True,
                        visible=True,
                        args={"url": "url"},
                        domains=[],
                    )
                },
            )
        }
    )
    handlers, summary = build_mcp_handlers("web", [tool_schema], cfg_missing, _call)
    assert len(handlers) == 1
    assert handlers[0].agent_visible is False
    assert summary.hidden_reasons.get("browser_missing_domains") == 1

    issues = run_doctor(cfg_missing)
    assert any(
        i.level == "error" and i.server == "web" and i.code == "browser_missing_domains"
        for i in issues
    )

    # Once domains is set, tool becomes visible and doctor is clean.
    cfg_ok = McpConfig(
        servers={
            "web": ServerConfig(
                enabled=True,
                transport="stdio",
                command="/bin/echo",
                profiles=["browser"],
                tools={
                    "navigate": ToolRule(
                        risk="safe",
                        read_only=True,
                        visible=True,
                        args={"url": "url"},
                        domains=["example.com"],
                    )
                },
            )
        }
    )
    handlers_ok, summary_ok = build_mcp_handlers("web", [tool_schema], cfg_ok, _call)
    assert handlers_ok[0].agent_visible is True
    assert "browser_missing_domains" not in summary_ok.hidden_reasons
    assert not any(i.code == "browser_missing_domains" for i in run_doctor(cfg_ok))


# ---------------------------------------------------------------------------
# 8. Item 5: unreachable local model error message
# ---------------------------------------------------------------------------


async def test_unreachable_local_model_says_local_model_is_not_running(tmp_path: Path):
    class _FailingLocalLlm(GenericFakeChatModel):
        def _generate(self, *_a: Any, **_kw: Any):
            raise openai.APIConnectionError(
                request=httpx.Request(
                    "POST", "http://127.0.0.1:8080/v1/chat/completions"
                )
            )

        def bind_tools(self, tools, **kwargs):
            return self

    conn = await aiosqlite.connect(tmp_path / "agent.sqlite")
    try:
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        backend = LangChainBackend(
            Config(), [], saver, llm=_FailingLocalLlm(messages=iter([]))
        )
        events = [ev async for ev in backend.run("t1", "hello")]
        errs = [e for e in events if e.type is T.ERROR]
        assert len(errs) == 1
        assert errs[0].data["code"] == "model_unavailable"
        assert errs[0].data["message"] == "the local model is not running"
    finally:
        await conn.close()
