"""`vesperctl` CLI for inspecting, driving, and provisioning `vesperd`.

Layer:
    Clients / CLI (`vesperctl` entrypoint). Provides subcommands for
    streaming events (`tail`), sending utterances (`say`), push-to-talk
    (`ptt`), health checks (`status`), systemd user-service management
    (`start`/`stop`/`restart`/`logs`), preference management (`prefs`),
    keyring secrets (`secret`), voiceprint management (`voiceprint`),
    session/reminder commands, and machine setup (`setup`).

Boundaries:
    - Thin CLI client only; communicates with `vesperd` over loopback HTTP/WS
      and delegates provisioning/secret/voiceprint helpers to `vesper.setup`,
      `vesper.secrets`, and `vesper.audio.speaker`.

Feature flags:
    - None.

Concurrency:
    - Short-lived synchronous CLI process using `asyncio.run()` for WebSocket
      commands.

Invariants:
    - Reads the `0600` session token from `api.token_file` for authenticated
      `/ws` and `/prefs` calls.

Failure modes:
    - Unreachable daemon or missing token prints diagnostics to `stderr` and
      returns non-zero exit status.

Side effects:
    - Connects to `127.0.0.1:8765`, invokes `systemctl --user` /
      `journalctl --user`, mutates keyring secrets, or deletes local
      voiceprint files.

References:
    - Design v2.0.6 (Thin clients), `docs/setup.md`, ADR 0005.
"""

import argparse
import asyncio
import contextlib
import getpass
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import websockets

from ..audio.speaker import delete_voiceprint
from ..config import load_config
from ..protocol import PROTOCOL_VERSION
from ..secrets import KEYRING_SERVICE, delete_secret, secret_source, set_secret
from ..setup import LLAMA_ASSETS, run_setup

DAEMON_UNIT = "vesperd.service"
LLM_UNIT = "llama-server.service"

_EVENT_COLORS = {
    "state_changed": "\033[36m",
    "wake_detected": "\033[35m",
    "transcript_partial": "\033[90m",
    "transcript_final": "\033[32m",
    "route_decision": "\033[36m",
    "token": "\033[37m",
    "tool_started": "\033[33m",
    "tool_finished": "\033[33m",
    "ask_user": "\033[95m",
    "candidates": "\033[95m",
    "confirm_request": "\033[95m",
    "prompt_closed": "\033[90m",
    "action_done": "\033[32m",
    "reminder_fired": "\033[1;33m",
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
    """Stream protocol events from `/ws` (optionally from `since` seq or filtered to `turn_id`)."""
    cfg, token = _cfg_token()
    url = f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}" + (
        f"&since={since}" if since is not None else ""
    )
    use_color = sys.stdout.isatty()
    warned_v = False
    try:
        async with websockets.connect(url) as ws:
            async for raw in ws:
                ev = json.loads(raw)
                ev_v = ev.get("v")
                if not warned_v and ev_v is not None and ev_v != PROTOCOL_VERSION:
                    print(
                        f"warning: protocol version mismatch (daemon={ev_v}, client={PROTOCOL_VERSION})",
                        file=sys.stderr,
                    )
                    warned_v = True
                if turn_id is not None and ev.get("turn_id") != turn_id:
                    continue
                print(_format_event(ev, color=use_color))
    except websockets.ConnectionClosed as exc:
        print(f"disconnected ({exc.rcvd.code if exc.rcvd else 'closed'})")


async def say(text: str):
    """Submit typed `text` via `submit_text` and print events until `answer` or `error`."""
    cfg, token = _cfg_token()
    async with websockets.connect(
        f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}"
    ) as ws:
        await ws.send(
            json.dumps(
                {
                    "v": PROTOCOL_VERSION,
                    "type": "submit_text",
                    "data": {"text": text},
                }
            )
        )
        async for raw in ws:
            ev = json.loads(raw)
            if ev["type"] in (
                "answer",
                "error",
                "ask_user",
                "confirm_request",
                "candidates",
            ):
                d = ev["data"]
                msg = d.get("text") or d.get("question") or d
                if ev["type"] == "answer" and d.get("cloud"):
                    tag = f"[cloud:{d['model']}]" if d.get("model") else "[cloud]"
                    print(f"{tag} {msg}")
                else:
                    print(msg)
                break


async def ptt(action: str | None = None):
    """Send a `push_to_talk` command (`start`, `stop`, `toggle`, or interactive Enter-to-stop)."""
    cfg, token = _cfg_token()
    url = f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}"
    async with websockets.connect(url) as ws:
        if action in ("start", "stop", "toggle"):
            await ws.send(
                json.dumps(
                    {
                        "v": PROTOCOL_VERSION,
                        "type": "push_to_talk",
                        "data": {"action": action},
                    }
                )
            )
            return
        await ws.send(
            json.dumps(
                {
                    "v": PROTOCOL_VERSION,
                    "type": "push_to_talk",
                    "data": {"action": "start"},
                }
            )
        )
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None, input, "Listening... press Enter to finish speaking. "
        )
        await ws.send(
            json.dumps(
                {
                    "v": PROTOCOL_VERSION,
                    "type": "push_to_talk",
                    "data": {"action": "stop"},
                }
            )
        )


def status() -> int:
    """Query `GET /health` on the local API and print the JSON status."""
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
    """Start `vesperd.service` via `systemctl --user start`."""
    return _run_cmd(["systemctl", "--user", "start", DAEMON_UNIT])


def service_stop(stop_all: bool = False) -> int:
    """Stop `vesperd.service` (and `llama-server.service` when `stop_all=True`)."""
    units = [DAEMON_UNIT, LLM_UNIT] if stop_all else [DAEMON_UNIT]
    return _run_cmd(["systemctl", "--user", "stop", *units])


def service_restart() -> int:
    """Restart `vesperd.service` via `systemctl --user restart`."""
    return _run_cmd(["systemctl", "--user", "restart", DAEMON_UNIT])


def service_logs(lines: int | None = None, follow: bool = True) -> int:
    """Stream `vesperd.service` logs via `journalctl --user`."""
    cmd = ["journalctl", "--user", "-u", DAEMON_UNIT]
    if lines is not None:
        cmd.extend(["-n", str(lines)])
    if follow:
        cmd.append("-f")
    return _run_cmd(cmd)


def prefs_cmd(action: str, key: str | None = None, value: str | None = None) -> int:
    """List, set, or delete stored preferences via `/prefs` on the local API."""
    try:
        cfg, token = _cfg_token()
    except OSError as exc:
        print(f"vesperd token unavailable: {exc}", file=sys.stderr)
        return 1
    base = f"http://{cfg.api.host}:{cfg.api.port}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        if action == "list":
            resp = httpx.get(f"{base}/prefs", headers=headers, timeout=3)
            resp.raise_for_status()
            rows = resp.json().get("prefs", [])
            if not rows:
                print("(no preferences stored)")
                return 0
            for r in rows:
                print(
                    f"{r['key']} = {r['value']}  ({r['source']}, {r['updated_at_utc']})"
                )
            return 0
        if action == "set":
            if not key or value is None:
                print("Usage: vesperctl prefs set <key> <value>", file=sys.stderr)
                return 2
            resp = httpx.put(
                f"{base}/prefs/{key}",
                headers=headers,
                json={"value": value, "source": "settings"},
                timeout=3,
            )
            resp.raise_for_status()
            data = resp.json()
            print(f"Set {data['key']} = {data['value']} ({data['source']})")
            return 0
        if action == "delete":
            if not key:
                print("Usage: vesperctl prefs delete <key>", file=sys.stderr)
                return 2
            resp = httpx.delete(f"{base}/prefs/{key}", headers=headers, timeout=3)
            resp.raise_for_status()
            if resp.json().get("deleted"):
                print(f"Deleted preference {key!r}.")
                return 0
            print(f"Preference {key!r} not found.", file=sys.stderr)
            return 1
    except httpx.HTTPError as exc:
        print(f"prefs request failed: {exc}", file=sys.stderr)
        return 1
    return 1


async def send_ws_command(cmd_type: str, data: dict) -> None:
    """Send a single versioned protocol command frame over `/ws` and close."""
    cfg, token = _cfg_token()
    async with websockets.connect(
        f"ws://{cfg.api.host}:{cfg.api.port}/ws?token={token}"
    ) as ws:
        await ws.send(
            json.dumps({"v": PROTOCOL_VERSION, "type": cmd_type, "data": data})
        )


def secret_cmd(action: str, name: str) -> int:
    """Set, check, or delete a credential in the `"vesper"` system keyring."""
    if action == "set":
        if sys.stdin.isatty():
            value = getpass.getpass(f"Enter secret for {name!r}: ")
        else:
            value = sys.stdin.readline()
        try:
            set_secret(name, value)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"Stored secret {name!r} in system keyring ({KEYRING_SERVICE!r}).")
        return 0
    if action == "check":
        src = secret_source(name)
        if src is None:
            print(f"{name}: missing", file=sys.stderr)
            return 1
        print(f"{name}: set ({src})")
        return 0
    if action == "delete":
        if delete_secret(name):
            print(f"Deleted secret {name!r} from system keyring ({KEYRING_SERVICE!r}).")
            return 0
        print(
            f"No secret named {name!r} in system keyring ({KEYRING_SERVICE!r}).",
            file=sys.stderr,
        )
        return 1
    print(f"Unknown secret action: {action!r}", file=sys.stderr)
    return 1


def voiceprint_cmd(action: str) -> int:
    """Inspect (`status`) or delete (`delete`) the local `0600` speaker voiceprint file."""
    cfg = load_config()
    vp_path = cfg.speaker.voiceprint_path
    if action == "delete":
        if delete_voiceprint(vp_path):
            print(f"Deleted voiceprint at {vp_path}.")
            return 0
        print(f"No voiceprint found at {vp_path}.", file=sys.stderr)
        return 1
    if action == "status":
        if vp_path.exists():
            mode = oct(vp_path.stat().st_mode & 0o777)
            print(f"Voiceprint present at {vp_path} (mode {mode}).")
            return 0
        print(f"No voiceprint enrolled ({vp_path}).")
        return 1
    print(f"Unknown voiceprint action: {action!r}", file=sys.stderr)
    return 1


async def _collect_live_profile_counts(
    app_cfg: Any, mcp_cfg: Any
) -> tuple[dict[str, int], dict[str, int]]:
    """Build the real core registry plus enabled MCP servers and return `(visible_by_profile, unreviewed_counts)`."""
    import tempfile

    from ..backends.fake import FakeWindowManager
    from ..backends.kde.brightness import (
        has_powerdevil_brightness,
        has_system_backlight,
    )
    from ..backends.select import select_backend
    from ..bus import EventBus
    from ..db import Db
    from ..files.workingset import WorkingSet
    from ..handlers.audit import AuditLog
    from ..handlers.dispatcher import Dispatcher
    from ..handlers.files import register_file_handlers, register_undo_handler
    from ..handlers.placeholders import register_placeholders
    from ..handlers.registry import Registry
    from ..handlers.reminders import register_reminder_handlers
    from ..handlers.session import register_session_handlers
    from ..handlers.system import (
        register_calc_handlers,
        register_system_handlers,
        register_time_handlers,
    )
    from ..handlers.undo import UndoLog
    from ..handlers.windows import register_window_handlers
    from ..index.apps import AppIndex
    from ..index.bookmarks import BookmarkIndex
    from ..index.files import FileIndex
    from ..index.music import MusicIndex
    from ..index.recents import RecentIndex
    from ..index.store import EntityStore
    from ..mcp import McpHost
    from ..prompts import Prompts
    from ..sched.prefs import Prefs
    from ..sched.runner import JobRunner
    from ..sched.store import JobStore
    from ..session_ids import SessionIds
    from ..state import StateMachine

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        db = Db(tp / "vesper.db")
        await db.open()
        bus = EventBus()
        sm = StateMachine(bus)
        prompts = Prompts(bus, sm)
        sessions = SessionIds()
        prefs = Prefs(db)
        job_store = JobStore(db)

        async def _noop(_j: Any, _l: Any) -> None:
            return None

        job_runner = JobRunner(job_store, bus, app_cfg.scheduler, notifier=_noop)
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
                db, roots=[], deny_paths=[], deny_names=[], xbel_path=tp / "none"
            ),
        )

        async def _fake_runner(*_a: Any, **_kw: Any) -> tuple[int, str, str]:
            return 0, "", ""

        backlight_ok = has_system_backlight() or has_powerdevil_brightness()
        _d, backends = select_backend(
            override=app_cfg.desktop.override,
            env_desktop="KDE",
            runner=_fake_runner,
            has_backlight=backlight_ok,
            windows=FakeWindowManager([]),
        )
        reg = Registry()
        undo = UndoLog(db)
        disp = Dispatcher(reg, prompts, bus, AuditLog(db), undo)
        register_time_handlers(reg)
        register_calc_handlers(reg)
        register_placeholders(
            reg,
            skip_add=True,
            skip_search_files=app_cfg.features.files,
            skip_set_reminder=app_cfg.features.scheduler,
        )
        register_session_handlers(reg, sessions)
        if app_cfg.features.system_handlers:
            register_system_handlers(reg, backends, store, app_cfg)
        if app_cfg.features.windows:
            register_window_handlers(reg, backends)
        if app_cfg.features.files:
            register_file_handlers(
                reg, store, ws, app_cfg, backends, trash_dir=tp / "Trash"
            )
            register_undo_handler(reg, disp, undo)
        if app_cfg.features.scheduler:
            register_reminder_handlers(reg, prefs, job_store, job_runner)
        reg.apply_backend(backends)

        unreviewed: dict[str, int] = {}
        host = McpHost(mcp_cfg, reg)
        try:
            for sname in mcp_cfg.enabled_servers():
                with contextlib.suppress(Exception):
                    await host.ensure(sname, apply_immediately=True)
            for row in host.status():
                unreviewed[row["name"]] = int(row.get("unreviewed", 0))
            return reg.visible_counts_by_profile(), unreviewed
        finally:
            await host.close_all()
            await db.close()


def mcp_cmd(action: str, name: str | None = None) -> int:
    """Manage and inspect MCP servers configured in `~/.config/vesper/mcp.toml`."""
    from ..config import load_config
    from ..handlers.registry import Registry
    from ..mcp import DEFAULT_MCP_CONFIG_PATH, McpHost, load_mcp_config, run_doctor

    cfg, _digest = load_mcp_config(DEFAULT_MCP_CONFIG_PATH)
    if action == "list":
        if not cfg.servers:
            print(
                f"No MCP servers configured ({DEFAULT_MCP_CONFIG_PATH.expanduser()})."
            )
            return 0

        async def _list_rows() -> list[dict[str, Any]]:
            reg = Registry()
            host = McpHost(cfg, reg)
            try:
                for sname in cfg.enabled_servers():
                    with contextlib.suppress(Exception):
                        await host.ensure(sname, apply_immediately=True)
                return host.status()
            finally:
                await host.close_all()

        for row in asyncio.run(_list_rows()):
            reasons = row.get("hidden_reasons") or {}
            reason_str = (
                " (" + ", ".join(f"{k}:{v}" for k, v in sorted(reasons.items())) + ")"
                if reasons
                else ""
            )
            print(
                f"{row['name']:16} state={row['state']:9} "
                f"tools={row['tools']} visible={row['visible']} "
                f"hidden={row['hidden']}{reason_str} "
                f"unreviewed={row['unreviewed']}"
            )
        return 0
    if action == "test":
        if not name or name not in cfg.servers:
            print(f"Unknown MCP server: {name!r}", file=sys.stderr)
            return 2

        async def _probe() -> int:
            reg = Registry()
            host = McpHost(cfg, reg)
            try:
                await host.ensure(name, apply_immediately=True)
                st = next(r for r in host.status() if r["name"] == name)
                print(
                    f"OK {name}: {st['tools']} tool(s), {st['unreviewed']} unreviewed"
                )
                for h in reg.all():
                    print(
                        f"  {h.id:36} model={reg.model_name(h):32} "
                        f"risk={h.risk:11} read_only={h.read_only!s:5} "
                        f"visible={h.agent_visible}"
                    )
                return 0
            finally:
                await host.close_all()

        return asyncio.run(_probe())
    if action == "doctor":
        app_cfg = load_config()
        visible_by_profile, unreviewed_counts = asyncio.run(
            _collect_live_profile_counts(app_cfg, cfg)
        )
        for prof, count in sorted(visible_by_profile.items()):
            print(
                f"profile={prof:12} visible_tools={count} (budget={app_cfg.models.local.tool_budget})"
            )
        issues = run_doctor(
            cfg,
            tool_budget=app_cfg.models.local.tool_budget,
            visible_by_profile=visible_by_profile,
            unreviewed_counts=unreviewed_counts,
        )
        if not issues:
            print("mcp doctor: OK (no issues found)")
            return 0
        for issue in issues:
            print(
                f"{issue.level.upper():5} [{issue.server}] {issue.code}: {issue.message}"
            )
        return 1 if any(i.level == "error" for i in issues) else 0
    if action == "reload":
        # Validates mcp.toml on disk; live daemon applies changes at next session boundary.
        print(
            f"Validated {len(cfg.servers)} server(s) in {DEFAULT_MCP_CONFIG_PATH.expanduser()}. "
            "Restart or start a new session for changes to apply."
        )
        return 0
    print(f"Unknown mcp action: {action!r}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    """Parse `vesperctl` CLI arguments and dispatch the selected subcommand."""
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
    sec = sub.add_parser("secret", help="manage secrets in the system keyring")
    sec.add_argument("action", choices=["set", "check", "delete"])
    sec.add_argument("name", help="secret name, e.g. sarvam or llm")
    pr = sub.add_parser("prefs", help="manage stored preferences on vesperd")
    pr.add_argument("action", choices=["list", "set", "delete"])
    pr.add_argument("key", nargs="?", default=None)
    pr.add_argument("value", nargs="?", default=None)
    ack_p = sub.add_parser("ack", help="acknowledge a fired reminder")
    ack_p.add_argument("job_id", nargs="?", default=None)
    snz_p = sub.add_parser("snooze", help="snooze a fired reminder")
    snz_p.add_argument("minutes", type=int, nargs="?", default=10)
    snz_p.add_argument("--job-id", default=None)
    cm_p = sub.add_parser("command-mode", help="start or stop a command session")
    cm_p.add_argument("action", choices=["start", "stop"])
    vp_p = sub.add_parser("voiceprint", help="manage local speaker voiceprint")
    vp_p.add_argument("action", choices=["delete", "status"])
    mcp_p = sub.add_parser("mcp", help="inspect and test MCP servers (mcp.toml)")
    mcp_p.add_argument("action", choices=["list", "test", "reload", "doctor"])
    mcp_p.add_argument("name", nargs="?", default=None)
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
    if a.cmd == "secret":
        return secret_cmd(a.action, a.name)
    if a.cmd == "prefs":
        return prefs_cmd(a.action, a.key, a.value)
    if a.cmd == "ack":
        asyncio.run(send_ws_command("ack_reminder", {"job_id": a.job_id}))
        return 0
    if a.cmd == "snooze":
        asyncio.run(
            send_ws_command("snooze", {"job_id": a.job_id, "minutes": a.minutes})
        )
        return 0
    if a.cmd == "command-mode":
        cmd_t = (
            "start_command_session" if a.action == "start" else "end_command_session"
        )
        asyncio.run(send_ws_command(cmd_t, {}))
        return 0
    if a.cmd == "voiceprint":
        return voiceprint_cmd(a.action)
    if a.cmd == "mcp":
        return mcp_cmd(a.action, a.name)
    return status()


if __name__ == "__main__":
    sys.exit(main())
