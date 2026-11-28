import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx
import websockets

from ..config import load_config


def _cfg_token():
    cfg = load_config()
    return cfg, Path(cfg.api.token_file).read_text().strip()


async def tail(since: int | None):
    cfg, token = _cfg_token()
    url = f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}" + (
        f"&since={since}" if since is not None else ""
    )
    try:
        async with websockets.connect(url) as ws:
            async for raw in ws:
                ev = json.loads(raw)
                print(
                    f"{ev['seq']:>5} {ev['type']:<20} {ev.get('turn_id') or '-':<12} {json.dumps(ev['data'], ensure_ascii=False)}"
                )
    except websockets.ConnectionClosed as exc:
        print(f"disconnected ({exc.rcvd.code if exc.rcvd else 'closed'})")


async def say(text: str):
    cfg, token = _cfg_token()
    async with websockets.connect(
        f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}"
    ) as ws:
        await ws.send(json.dumps({"type": "submit_text", "data": {"text": text}}))
        async for raw in ws:
            ev = json.loads(raw)
            if ev["type"] in ("answer", "error", "ask_user"):
                d = ev["data"]
                print(d.get("text") or d.get("question") or d)
                break


async def ptt(action: str | None = None):
    cfg, token = _cfg_token()
    url = f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}"
    async with websockets.connect(url) as ws:
        if action in ("start", "stop", "toggle"):
            await ws.send(
                json.dumps({"type": "push_to_talk", "data": {"action": action}})
            )
            return
        await ws.send(json.dumps({"type": "push_to_talk", "data": {"action": "start"}}))
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None, input, "Listening... press Enter to finish speaking. "
        )
        await ws.send(json.dumps({"type": "push_to_talk", "data": {"action": "stop"}}))


def status():
    cfg, _ = _cfg_token()
    print(httpx.get(f"http://{cfg.api.host}:{cfg.api.port}/health", timeout=2).json())


def main():
    ap = argparse.ArgumentParser(prog="vesperctl")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tail")
    t.add_argument("--since", type=int)
    s = sub.add_parser("say")
    s.add_argument("text", nargs="+")
    p = sub.add_parser("ptt")
    p.add_argument("action", nargs="?", choices=["start", "stop", "toggle"])
    sub.add_parser("status")
    a = ap.parse_args()
    if a.cmd == "tail":
        asyncio.run(tail(a.since))
    elif a.cmd == "say":
        asyncio.run(say(" ".join(a.text)))
    elif a.cmd == "ptt":
        asyncio.run(ptt(a.action))
    else:
        status()


if __name__ == "__main__":
    sys.exit(main())
