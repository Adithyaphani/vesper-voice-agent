# probes/ask_consistency.py
"""Why does the model sometimes ask and sometimes not? Run the same prompts many times under
different conditions and count what the FIRST response does (ask_user, a tool, or plain text).

    uv run python probes/ask_consistency.py            # 10 runs per prompt per condition
    uv run python probes/ask_consistency.py --n 20 --conditions temp0,ask_rule,ask_rule_as_is

Conditions (each changes ONE thing, so the difference between rows is the cause):
    as_is          your config temperature, live clock, prompt cache on  (what you have been running)
    fixed_clock    as_is, but the date line never changes (rules out the changing time prefix)
    temp0          fixed clock, temperature 0 (rules sampling randomness in or out)
    temp0_nocache  temp0 with llama-server's prompt cache off (rules the KV/prompt cache in or out)
    temp02_nocache fixed clock, config temperature, cache off
    ask_rule       temp0 + explicit ASK_RULE in the system prompt
    ask_rule_as_is as_is + explicit ASK_RULE in the system prompt
"""

import argparse
import asyncio
from collections import Counter
from datetime import UTC, datetime

from langchain_openai import ChatOpenAI

from vesper.agent.adapters import to_langchain
from vesper.agent.hitl import ask_user
from vesper.agent.langchain_backend import SYSTEM_PROMPT, llm_api_key, time_line
from vesper.config import load_config
from vesper.handlers.placeholders import register_placeholders
from vesper.handlers.registry import Registry
from vesper.handlers.system.calc import register_calc_handlers
from vesper.handlers.system.time import register_time_handlers

SHOULD_ASK = [
    "Set a reminder",
    "Remind me to call Priya",
    "Remind me at 6 pm",
    "Remind me to call Ravi",
]
SHOULD_NOT = ["Remind me to call Ravi tomorrow at 5 pm", "Find my resume"]
FIXED = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)

ASK_RULE = (
    "- To ask the user anything, you MUST call the ask_user tool. "
    "Never ask a question in plain text, and never end a plain-text reply with a question mark."
)

# name: (temperature or None for config, fixed clock, cache on, append ASK_RULE)
CONDITIONS = {
    "as_is": (None, False, True, False),
    "fixed_clock": (None, True, True, False),
    "temp0": (0.0, True, True, False),
    "temp0_nocache": (0.0, True, False, False),
    "temp02_nocache": (None, True, False, False),
    "ask_rule": (0.0, True, True, True),
    "ask_rule_as_is": (None, False, True, True),
}


def classify(msg) -> str:
    if msg.tool_calls:
        name = msg.tool_calls[0]["name"]
        return "ASK" if name == "ask_user" else f"tool:{name}"
    text = msg.content if isinstance(msg.content, str) else str(msg.content)
    return "text_q" if "?" in text else "text"


async def one(llm, prompt: str, fixed: bool, system_prompt: str) -> str:
    stamp = time_line(FIXED if fixed else None)
    msg = await llm.ainvoke(
        [("system", system_prompt), ("user", f"[{stamp}]\n{prompt}")]
    )
    return classify(msg)


async def main() -> None:
    cfg = load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--conditions", default=",".join(CONDITIONS))
    a = ap.parse_args()
    registry = Registry()
    register_time_handlers(registry)
    register_calc_handlers(registry)
    register_placeholders(registry)
    # Schema-only binding probe (tools are never executed).
    tools = [
        *(
            to_langchain(h, registry, None)
            for h in registry.agent_tools_for_profile("core")
        ),  # type: ignore[arg-type]
        ask_user,
    ]
    for name in a.conditions.split(","):
        temp, fixed, cache, with_rule = CONDITIONS[name]
        system_prompt = f"{SYSTEM_PROMPT}\n{ASK_RULE}" if with_rule else SYSTEM_PROMPT
        llm = ChatOpenAI(
            base_url=cfg.llm.base_url,
            api_key=llm_api_key(),
            model=cfg.llm.model,
            temperature=cfg.llm.temperature if temp is None else temp,
            timeout=cfg.llm.request_timeout_s,
            max_retries=0,
            extra_body=None if cache else {"cache_prompt": False},
        ).bind_tools(tools)
        print(
            f"\n== {name}  (temp {cfg.llm.temperature if temp is None else temp}, "
            f"{'fixed' if fixed else 'live'} clock, cache {'on' if cache else 'off'}, "
            f"rule {'on' if with_rule else 'off'})"
        )
        for group, prompts in (
            ("should ask", SHOULD_ASK),
            ("should NOT ask", SHOULD_NOT),
        ):
            for p in prompts:
                results = Counter(
                    await asyncio.gather(
                        *[one(llm, p, fixed, system_prompt) for _ in range(a.n)]
                    )
                )
                asked = results.get("ASK", 0)
                print(f"  {group:14} asked {asked:>2}/{a.n}  {dict(results)}   {p!r}")


if __name__ == "__main__":
    asyncio.run(main())
