import asyncio
import ipaddress
import logging
import os
import secrets
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, WebSocketException, status
from pydantic import ValidationError

from vesper.bus import EventBus
from vesper.state import StateMachine
from vesper.supervisor import Supervisor

from .config import Config
from .protocol import Command, CommandType, Event, EventType, State, error

log = logging.getLogger(__name__)


def ensure_loopback(host: str) -> None:
    """Refuse to bind the local API to any non-loopback address."""
    if host == "localhost":
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    raise ValueError(f"Refusing to bind local API to non-loopback host {host!r}")


def make_token(path: Path) -> str:
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    return token


def build_app(
    cfg: Config,
    bus: EventBus,
    state: StateMachine,
    supervisor: Supervisor,
    token: str,
    on_ptt,
    on_cancel: Callable[[], None] | None = None,
) -> FastAPI:
    ensure_loopback(cfg.api.host)
    app = FastAPI(title="vesper", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    async def health():
        return {"ok": True, "state": state.get(), "seq": bus.last_seq}

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        origin = sock.headers.get("origin")
        if origin and origin not in cfg.api.allowed_origins:
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION)
        if not secrets.compare_digest(sock.query_params.get("token", ""), token):
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION)
        await sock.accept()

        since = sock.query_params.get("since")
        queue, backlog = bus.subscribe(
            int(since) if since and since.isdigit() else None
        )
        sender = asyncio.create_task(_send(sock, queue, backlog, state, bus))
        try:
            async for text in sock.iter_text():
                try:
                    cmd = Command.model_validate_json(text)
                except ValidationError:
                    log.warning("rejected invalid client command")
                    if not queue.full():
                        queue.put_nowait(
                            error(
                                None,
                                "invalid_command",
                                "Invalid command payload.",
                                recoverable=True,
                            )
                        )
                    continue
                _handle(cmd, state, supervisor, on_ptt, on_cancel)
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("client error")  # a bad client must never hurt the daemon
        finally:
            sender.cancel()
            bus.unsubscribe(queue)

    return app


"""
Run it with uvicorn programmatically (so the daemon owns the event loop):
config = uvicorn.Config(app, host=cfg.api.host, port=cfg.api.port, log_level="warning")
server = uvicorn.Server(config)
await server.serve()          # as one task among the daemon's tasks
"""


async def _send(
    sock: WebSocket,
    queue: asyncio.Queue[Event],
    backlog: list[Event],
    state: StateMachine,
    bus: EventBus,
):
    # Always start with current state so a client can resynchronise
    await sock.send_text(
        Event(
            type=EventType.STATE,
            seq=bus.last_seq,
            data={"state": state.get(), "reason": "snapshot", "snapshot": True},
        ).model_dump_json()
    )
    for ev in backlog:
        await sock.send_text(ev.model_dump_json())
    while True:
        await sock.send_text((await queue.get()).model_dump_json())


def _handle(
    cmd: Command,
    state: StateMachine,
    supervisor: Supervisor,
    on_ptt,
    on_cancel: Callable[[], None] | None = None,
) -> None:
    if cmd.type is CommandType.SUBMIT_TEXT:
        text = cmd.data.get("text", "")
        if state.get() == State.AWAITING_REPLY.value:
            supervisor.reply(text)  # a typed line answers the pending question
        else:
            source = cmd.data.get("source", "typed")
            if source not in ("typed", "eval"):
                source = "typed"
            supervisor.start_text_turn(text, source=source)
    elif cmd.type is CommandType.CANCEL_TURN:
        supervisor.cancel()
        if on_cancel is not None:
            on_cancel()
    elif cmd.type is CommandType.PUSH_TO_TALK:
        on_ptt(cmd.data.get("action", "toggle"))  # "start", "stop" or "toggle"
