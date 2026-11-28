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
    async with websockets.connect(url) as ws:
        async for raw in ws:
            ev = json.loads(raw)
            print(
                f"{ev['seq']:>5} {ev['type']:<20} {ev.get('turn_id') or '-':<12} {json.dumps(ev['data'], ensure_ascii=False)}"
            )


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
    sub.add_parser("status")
    a = ap.parse_args()
    if a.cmd == "tail":
        asyncio.run(tail(a.since))
    elif a.cmd == "say":
        asyncio.run(say(" ".join(a.text)))
    else:
        status()


if __name__ == "__main__":
    sys.exit(main())
