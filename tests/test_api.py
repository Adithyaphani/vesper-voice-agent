import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.fakes import FakeBackend
from vesper.api import build_app
from vesper.bus import EventBus
from vesper.config import Config
from vesper.state import StateMachine
from vesper.supervisor import Supervisor


def app(tmp_path):
    cfg = Config(state_dir=tmp_path)
    bus = EventBus()
    sm = StateMachine(bus)
    return TestClient(
        build_app(
            cfg, bus, sm, Supervisor(cfg, bus, sm, FakeBackend()), "tok", lambda c: None
        )
    )


def test_health(tmp_path):
    assert app(tmp_path).get("/health").json()["ok"] is True


def test_bad_token_refused(tmp_path):
    with (
        pytest.raises(WebSocketDisconnect),
        app(tmp_path).websocket_connect("/ws?token=wrong"),
    ):
        pass


def test_bad_origin_refused(tmp_path):
    with (
        pytest.raises(WebSocketDisconnect),
        app(tmp_path).websocket_connect(
            "/ws?token=tok", headers={"origin": "http://evil.example"}
        ),
    ):
        pass


def test_first_message_is_a_state_snapshot(tmp_path):
    with app(tmp_path).websocket_connect("/ws?token=tok") as ws:
        first = ws.receive_json()
        assert first["type"] == "state_changed" and first["data"]["snapshot"] is True
