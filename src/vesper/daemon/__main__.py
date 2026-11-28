# src/vesper/daemon/__main__.py  (first version)
import asyncio

import uvicorn

from ..api import build_app, make_token
from ..bus import EventBus
from ..config import load_config
from ..logging import setup_logging
from ..state import StateMachine
from ..supervisor import Supervisor


async def main():
    cfg = load_config()
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(str(cfg.state_dir / "daemon.jsonl"))
    bus = EventBus()
    state = StateMachine(bus)
    from tests.fakes import FakeBackend  # temporary; replaced in step 7

    sup = Supervisor(cfg, bus, state, FakeBackend())
    token = make_token(cfg.api.token_file)
    app = build_app(cfg, bus, state, sup, token, on_ptt=lambda c: None)
    await uvicorn.Server(
        uvicorn.Config(app, host=cfg.api.host, port=cfg.api.port, log_level="warning")
    ).serve()


asyncio.run(main())
