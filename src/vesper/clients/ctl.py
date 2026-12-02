import argparse
import asyncio
import json
import subprocess
import sys
from pathlib import Path

import httpx
import websockets

from ..config import load_config
from ..setup import LLAMA_ASSETS, run_setup

DAEMON_UNIT = "vesperd.service"
LLM_UNIT = "llama-server.service"

_EVENT_COLORS = {
    "state_changed": "\033[36m",
    "wake_detected": "\033[35m",
    "transcript_partial": "\033[90m",
    "transcript_final": "\033[32m",
    "token": "\033[37m",
    "tool_started": "\033[33m",
    "tool_finished": "\033[33m",
    "ask_user": "\033[95m",
    "answer": "\033[1;32m",
    "error": "\033[1;31m",
    "health": "\033[34m",
    "trace": "\033[90m",
}
_RESET = "\033[0m"


def _format_event(ev: dict, *, color: bool = False) -> str:
    ev_type = ev["type"]
    line = (
        f"{ev['seq']:>5} {ev_type:<20} {ev.get('turn_id') or '-':<12} "
        f"{json.dumps(ev['data'], ensure_ascii=False)}"
    )
    if color and ev_type in _EVENT_COLORS:
        return f"{_EVENT_COLORS[ev_type]}{line}{_RESET}"
    return line


def _cfg_token():
    cfg = load_config()
    return cfg, Path(cfg.api.token_file).read_text().strip()


async def tail(since: int | None, turn_id: str | None = None):
    cfg, token = _cfg_token()
    url = f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}" + (
        f"&since={since}" if since is not None else ""
    )
    use_color = sys.stdout.isatty()
    try:
        async with websockets.connect(url) as ws:
            async for raw in ws:
                ev = json.loads(raw)
                if turn_id is not None and ev.get("turn_id") != turn_id:
                    continue
                print(_format_event(ev, color=use_color))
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


def status() -> int:
    cfg = load_config()
    url = f"http://{cfg.api.host}:{cfg.api.port}/health"
    try:
        print(httpx.get(url, timeout=2).json())
        return 0
    except httpx.HTTPError as exc:
        print(f"vesperd not reachable at {url}: {exc}", file=sys.stderr)
        return 1


def _run_cmd(cmd: list[str]) -> int:
    try:
        return subprocess.run(cmd, check=False).returncode
    except KeyboardInterrupt:
        return 0


def service_start() -> int:
    return _run_cmd(["systemctl", "--user", "start", DAEMON_UNIT])


def service_stop(stop_all: bool = False) -> int:
    units = [DAEMON_UNIT, LLM_UNIT] if stop_all else [DAEMON_UNIT]
    return _run_cmd(["systemctl", "--user", "stop", *units])


def service_restart() -> int:
    return _run_cmd(["systemctl", "--user", "restart", DAEMON_UNIT])


def service_logs(lines: int | None = None, follow: bool = True) -> int:
    cmd = ["journalctl", "--user", "-u", DAEMON_UNIT]
    if lines is not None:
        cmd.extend(["-n", str(lines)])
    if follow:
        cmd.append("-f")
    return _run_cmd(cmd)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="vesperctl")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tail")
    t.add_argument("--since", type=int)
    t.add_argument("--turn", dest="turn_id", default=None, help="filter to one turn_id")
    s = sub.add_parser("say")
    s.add_argument("text", nargs="+")
    p = sub.add_parser("ptt")
    p.add_argument("action", nargs="?", choices=["start", "stop", "toggle"])
    sub.add_parser("status")
    sub.add_parser("start")
    st = sub.add_parser("stop")
    st.add_argument("--all", action="store_true", help="also stop llama-server.service")
    sub.add_parser("restart")
    lg = sub.add_parser("logs")
    lg.add_argument("-n", "--lines", type=int, default=None)
    lg.add_argument("--no-follow", action="store_true")
    su = sub.add_parser("setup")
    su.add_argument(
        "--backend",
        default="vulkan",
        choices=sorted(LLAMA_ASSETS),
        help="prebuilt llama.cpp backend to download (default: vulkan)",
    )
    su.add_argument(
        "--from-local",
        type=Path,
        default=None,
        help="symlink an existing local llama-server binary or build/bin directory",
    )
    su.add_argument(
        "--force", action="store_true", help="overwrite existing binaries/assets/units"
    )
    su.add_argument(
        "--no-systemd",
        action="store_true",
        help="skip installing systemd user units and daemon-reload",
    )
    a = ap.parse_args(argv)
    if a.cmd == "tail":
        try:
            asyncio.run(tail(a.since, turn_id=a.turn_id))
        except KeyboardInterrupt:
            pass
        return 0
    if a.cmd == "say":
        asyncio.run(say(" ".join(a.text)))
        return 0
    if a.cmd == "ptt":
        asyncio.run(ptt(a.action))
        return 0
    if a.cmd == "start":
        return service_start()
    if a.cmd == "stop":
        return service_stop(stop_all=a.all)
    if a.cmd == "restart":
        return service_restart()
    if a.cmd == "logs":
        return service_logs(lines=a.lines, follow=not a.no_follow)
    if a.cmd == "setup":
        return run_setup(
            backend=a.backend,
            from_local=a.from_local,
            force=a.force,
            install_systemd=not a.no_systemd,
        )
    return status()


if __name__ == "__main__":
    sys.exit(main())
