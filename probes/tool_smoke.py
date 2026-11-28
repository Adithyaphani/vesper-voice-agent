"""Stage A smoke test: does llama-server + model gives STRUCTURED tool calls through the
same LangChain client the backend uses? Run it before building anything on the agent.

    uv run python probes/tool_smoke.py
    uv run python/tool_smoke.py --base-url http://127.0.0.1:8080/v1 --model qwen3.5-9b
"""

import argparse
import asyncio
import datetime
import sys

import httpx
from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessageChunk
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

from vesper.agent.langchain_backend import llm_api_key
from vesper.config import load_config

RESULTS: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f" [{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    return ok


@tool
def get_time() -> str:
    """Return current time as ISO string."""
    return datetime.datetime.now(datetime.UTC).isoformat()


@tool
def add(a: float, b: float) -> float:
    """Add two numbers."""
    return a + b


def looks_like_text_tool_call(text: str) -> bool:
    t = text or ""
    return "<tool_call>" in t or '"name"' in t and '"arguments"' in t


async def check_server(base_url: str, model: str) -> None:
    print("1. Server and model name")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"{base_url}/models")
        ids = [m.get("id") for m in r.json().get("data", [])]
    except Exception as exc:  # noqa: BLE001
        record("llama-server reacable", False, repr(exc))
        raise SystemExit(
            "Cannot continue: start llama-server first (systemctl --user start llama-server)."
        )
    record("llama-server reachable", True, f"models: {ids}")
    # llama-server usually accepts any name for a single loaded model, but record what it reports.
    record(
        "configured model name matches",
        model in ids,
        f"cfg.llm.model={model!r}: set it to one of {ids} if you want an exact match",
    )


async def check_plain_tool_call(llm: BaseChatModel) -> None:
    print("2. One tool call (non-streaming)")
    bound = llm.bind_tools([get_time, add])
    msg = await bound.ainvoke(
        [{"role": "user", "content": "What time is it? Use the tool."}]
    )
    calls = msg.tool_calls
    ok = bool(calls) and calls[0]["name"] == "get_time"
    detail = f"tool_calls={[(c['name'], c['args']) for c in calls]}"
    if not calls:
        detail += f"; content={msg.content[:160]!r}"
        if looks_like_text_tool_call(
            msg.content if isinstance(msg.content, str) else ""
        ):
            detail += " <- the model wrote thecall as TEXT: use --jninja and a template with tool support"
    record("structured tool call returned", ok, detail)
    record(
        "no reasoning text in content",
        not ("<think>" in str(msg.content)),
        "reasoning arrives separately (reasoning_content)"
        if msg.additional_kwargs.get("reasoning_content")
        else "",
    )


async def check_streamed_tool_call(llm: BaseChatModel) -> None:
    print("3. One tool call (streaming, as the daemon streams it)")
    bound = llm.bind_tools([get_time, add])
    merged, pieces, text = None, 0, ""
    async for chunk in bound.astream("What is 17 plus 25? Use the tool."):
        assert isinstance(chunk, AIMessageChunk)
        pieces += 1 if chunk.tool_call_chunks else 0
        text += chunk.content if isinstance(chunk.content, str) else ""
        merged = chunk if merged is None else merged + chunk
    calls = merged.tool_calls if merged else []
    ok = (
        len(calls) == 1
        and calls[0]["name"] == "add"
        and calls[0]["args"] == {"a": 17, "b": 25}
    )
    record(
        "streamed tool call assembles into one complete call",
        ok,
        f"{[(c['name'], c['args']) for c in calls]} from {pieces} chunk(s) carrying tool data",
    )
    record(
        "no reasoning text in streamed content",
        "<think>" not in text,
        f"content={text[:100]!r}" if text else "",
    )


async def check_agent(llm) -> None:
    print("4. create_agent loop (no middleware)")
    agent = create_agent(
        model=llm,
        tools=[get_time, add],
        system_prompt="You are a helpful assistant. Use tools when needed.",
    )
    result = await asyncio.wait_for(
        agent.ainvoke(
            {
                "messages": [
                    (
                        "user",
                        "What is 17 plus 25? Use the add tool, then tell me the result.",
                    )
                ]
            }
        ),
        90,
    )
    msgs = result["messages"]
    called = [
        (c["name"], c["args"])
        for m in msgs
        if getattr(m, "tool_calls", None)
        for c in m.tool_calls
    ]
    final = (
        msgs[-1].content if isinstance(msgs[-1].content, str) else str(msgs[-1].content)
    )
    print(msgs)
    record(
        "agent called add(17, 25)",
        ("add", {"a": 17, "b": 25}) in called,
        f"calls={called}",
    )
    record("final answer mentions 42", "42" in final, f"answer={final[:120]!r}")


async def check_two_system_messages(llm) -> None:
    print("5. Two system messages (why the date goes in the user message)")
    try:
        await llm.ainvoke(
            [
                ("system", "You are terse."),
                ("system", "The date is Saturday."),
                ("user", "Say hi."),
            ]
        )
        record(
            "server accepts a second system message",
            True,
            "fine on this template, but the backend avoids it anyway",
        )
    except Exception as exc:  # noqa: BLE001
        record(
            "server accepts a second system message",
            False,
            f"rejected ({type(exc).__name__}): this confirms the date must NOT be a second system message",
        )


async def main() -> int:
    cfg = load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=cfg.llm.base_url)
    ap.add_argument("--model", default=cfg.llm.model)
    a = ap.parse_args()
    llm = ChatOpenAI(
        base_url=a.base_url,
        api_key=llm_api_key(),
        model=a.model,
        temperature=cfg.llm.temperature,
        timeout=cfg.llm.request_timeout_s,
        max_retries=0,
    )
    await check_server(a.base_url, a.model)
    for check in (
        check_plain_tool_call,
        check_streamed_tool_call,
        check_agent,
        check_two_system_messages,
    ):
        try:
            await check(llm)
        except Exception as exc:  # noqa: BLE001
            record(check.__name__, False, f"{type(exc).__name__}: {exc}")
    failed = [
        r
        for r in RESULTS
        if not r[1]
        and not r[0].startswith("server accepts")
        and not r[0].startswith("configured model")
    ]
    print(
        f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed"
        + (f"; failed: {[r[0] for r in failed]}" if failed else "")
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
