# probes/ask_consistency.py
"""Why does the model sometimes ask and sometimes not? Run the same prompts many times under
different conditions and count what the FIRST response does (ask_user, a tool, or plain text).

    uv run python probes/ask_consistency.py            # 10 runs per prompt per condition
    uv run python probes/ask_consistency.py --n 20 --conditions as_is,fixed_clock

Conditions (each changes ONE thing, so the difference between rows is the cause):
    as_is        your config temperature, live clock, prompt cache on  (what you have been running)
    fixed_clock  as_is, but the date line never changes (rules out the changing time prefix)
    temp0        fixed clock, temperature 0 (rules sampling randomness in or out)
    temp0_nocache  temp0 with llama-server's prompt cache off (rules the KV/prompt cache in or out)
    temp02_nocache fixed clock, config temperature, cache off
"""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone

from langchain_openai import ChatOpenAI

from vesper.agent.hitl import ask_user
from vesper.agent.langchain_backend import SYSTEM_PROMPT, time_line
from vesper.config import load_config
from vesper.eval.agent_backend import make_tools

SHOULD_ASK = ["Set a reminder", "Remind me to call Priya", "Remind me at 6 pm", "Remind me to call Ravi"]
SHOULD_NOT = ["Remind me to call Ravi tomorrow at 5 pm", "Find my resume"]
FIXED = datetime(2026, 11, 26, 10, 0, tzinfo=timezone.utc)

CONDITIONS = {                      # name: (temperature or None for config, fixed clock, cache on)
    "as_is":          (None, False, True),
    "fixed_clock":    (None, True,  True),
    "temp0":          (0.0,  True,  True),
    "temp0_nocache":  (0.0,  True,  False),
    "temp02_nocache": (None, True,  False),
}


def classify(msg) -> str:
    if msg.tool_calls:
        return "ASK" if msg.tool_calls[0]["name"] == "ask_user" else f"tool:{msg.tool_calls[0]['name']}"
    return "text"


async def one(llm, prompt: str, fixed: bool) -> str:
    stamp = time_line(FIXED if fixed else None)
    msg = await llm.ainvoke([("system", SYSTEM_PROMPT), ("user", f"[{stamp}]\n{prompt}")])
    return classify(msg)


async def main() -> None:
    cfg = load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--conditions", default=",".join(CONDITIONS))
    a = ap.parse_args()
    tools = [*make_tools([]), ask_user]
    for name in a.conditions.split(","):
        temp, fixed, cache = CONDITIONS[name]
        llm = ChatOpenAI(base_url=cfg.llm.base_url, api_key="none", model=cfg.llm.model,
                         temperature=cfg.llm.temperature if temp is None else temp,
                         timeout=cfg.llm.request_timeout_s, max_retries=0,
                         extra_body=None if cache else {"cache_prompt": False}).bind_tools(tools)
        print(f"\n== {name}  (temp {cfg.llm.temperature if temp is None else temp}, "
              f"{'fixed' if fixed else 'live'} clock, cache {'on' if cache else 'off'})")
        for group, prompts in (("should ask", SHOULD_ASK), ("should NOT ask", SHOULD_NOT)):
            for p in prompts:
                results = Counter(await asyncio.gather(*[one(llm, p, fixed) for _ in range(a.n)]))
                asked = results.get("ASK", 0)
                print(f"  {group:14} asked {asked:>2}/{a.n}  {dict(results)}   {p!r}")


if __name__ == "__main__":
    asyncio.run(main())