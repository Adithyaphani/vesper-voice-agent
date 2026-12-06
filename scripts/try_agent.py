"""Talk to LangChainBackend by hand, with the real model, and watch the protocol events.

    uv run python scripts/try_agent.py                    # interactive: type a request, Enter
    uv run python scripts/try_agent.py --once "What time is it?"
    uv run python scripts/try_agent.py --recover          # after killing it at a question prompt

When the agent asks a question, type your answer, or just press Enter to stay silent
(that sends the timeout path). It uses its own database, so it never touches the daemon's.
"""

import argparse
import asyncio
import time
import uuid

import aiosqlite
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from vesper.agent.adapters import tools_for_profile
from vesper.agent.langchain_backend import LangChainBackend
from vesper.bus import EventBus
from vesper.config import load_config
from vesper.db import Db
from vesper.handlers.audit import AuditLog
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.placeholders import register_placeholders
from vesper.handlers.registry import Registry
from vesper.handlers.system.calc import register_calc_handlers
from vesper.handlers.system.time import register_time_handlers
from vesper.handlers.undo import UndoLog
from vesper.prompts import Prompts
from vesper.protocol import EventType as T
from vesper.state import StateMachine


@tool
def boom() -> str:
    """A tool that always fails. Used to test error handling."""
    raise ValueError("disk on fire")


async def ainput(prompt: str) -> str:
    return await asyncio.get_running_loop().run_in_executor(None, input, prompt)


async def show(stream, t0: float) -> tuple[str | None, dict]:
    """Print events as they arrive. Returns (question or None, counts)."""
    counts: dict[str, int] = {}
    question, first_token, text = None, None, ""
    async for ev in stream:
        counts[ev.type.value] = counts.get(ev.type.value, 0) + 1
        if ev.type is T.TOKEN:
            first_token = first_token or time.monotonic() - t0
            text += ev.data["text"]
            print(ev.data["text"], end="", flush=True)
            continue
        if text:
            print()  # finish the token line before other output
            text = ""
        d = ev.data
        if ev.type is T.TOOL_STARTED:
            print(f"  -> tool_started   {d['tool']} {d['args_summary']}")
        elif ev.type is T.TOOL_FINISHED:
            print(f"  <- tool_finished  {d['tool']} ok={d['ok']} {d['result_summary']}")
        elif ev.type is T.ASK_USER:
            question = d["question"]
            print(f"  ?  ask_user       {question}")
        elif ev.type is T.ANSWER:
            print(f"  == answer: {d['text']}")
            if "<think>" in d["text"]:
                print(
                    "  !! reasoning text is in the answer: turn thinking off on the server"
                )
        elif ev.type is T.ERROR:
            print(f"  !! error: {d['code']}: {d.get('message', '')}")
    if text:
        print()
    ft = f"{first_token * 1000:.0f} ms" if first_token else "n/a"
    print(
        f"  [events {counts}; first token {ft}; total {(time.monotonic() - t0) * 1000:.0f} ms]"
    )
    return question, counts


async def turn(backend, text: str) -> None:
    turn_id = uuid.uuid4().hex[:8]
    print(f"\n[turn {turn_id}] {text}")
    question, _ = await show(backend.run(turn_id, text), time.monotonic())
    while question:
        reply = await ainput("   your answer (Enter = stay silent): ")
        reply = reply.strip() or None
        print("   (sending the timeout note)" if reply is None else "")
        question, _ = await show(backend.resume(turn_id, reply), time.monotonic())
    left = await backend.pending_question(turn_id)
    print(
        f"  parked after turn: {'YES, a question is still pending' if left else 'no'}"
    )


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", help="run one request and exit")
    ap.add_argument(
        "--recover",
        action="store_true",
        help="resume threads left paused by a previous run",
    )
    a = ap.parse_args()
    cfg = load_config()
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(cfg.state_dir / "agent_try.sqlite")
    db = Db(cfg.state_dir / "agent_try_vesper.db")
    try:
        await db.open()
        bus = EventBus()
        state = StateMachine(bus)
        prompts = Prompts(bus, state)
        registry = Registry()
        register_time_handlers(registry)
        register_calc_handlers(registry)
        register_placeholders(registry)
        dispatcher = Dispatcher(registry, prompts, bus, AuditLog(db), UndoLog(db))
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        tools = [*tools_for_profile(registry, dispatcher, "core"), boom]
        backend = LangChainBackend(cfg, tools, saver)
        if a.recover:
            ids = await backend.pending_threads()
            print(f"paused threads found: {ids or 'none'}")
            for tid in ids:
                print(f"\n[recovering {tid}]  (resuming with the timeout note)")
                await show(backend.resume(tid, None), time.monotonic())
            return
        if a.once:
            await turn(backend, a.once)
            return
        print("Type a request and press Enter. Ctrl+D or an empty line to quit.")
        while True:
            try:
                text = (await ainput("\nyou> ")).strip()
            except EOFError:
                break
            if not text:
                break
            await turn(backend, text)
    finally:
        await db.close()
        await conn.close()  # an open connection keeps the process alive


if __name__ == "__main__":
    asyncio.run(main())
