"""Tests for Step 12.2 speaker verification spike: voiceprint privacy, CLI, and dispatcher hook."""

from __future__ import annotations

import logging
import stat
from pathlib import Path

import numpy as np
import pytest

from vesper.audio.speaker import SpeakerVerifier, delete_voiceprint, extract_fbank
from vesper.bus import EventBus
from vesper.clients import ctl
from vesper.config import Config
from vesper.db import Db
from vesper.handlers.audit import AuditLog
from vesper.handlers.ctx import HandlerContext, Turn
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.registry import Handler, Registry
from vesper.handlers.result import Result
from vesper.handlers.undo import UndoLog
from vesper.prompts import Prompts
from vesper.protocol import State
from vesper.state import StateMachine

CAMPPLUS_MODEL = Path(
    "models/speaker/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
)
WESPEAKER_MODEL = Path("models/speaker/wespeaker_en_voxceleb_resnet34_LM.onnx")


def _tone_pcm(freq: float, dur_s: float = 2.0, sr: int = 16000) -> np.ndarray:
    t = np.arange(int(dur_s * sr), dtype=np.float32) / sr
    sig = 0.5 * np.sin(2.0 * np.pi * freq * t) + 0.25 * np.sin(
        2.0 * np.pi * (2.0 * freq) * t
    )
    return (sig * 32767.0).astype(np.int16)


def test_extract_fbank_shapes_and_normalization():
    pcm = _tone_pcm(150.0, dur_s=2.0)
    f1 = extract_fbank(pcm, normalize_samples=True, apply_cmn=True)
    f2 = extract_fbank(pcm, normalize_samples=False, apply_cmn=True)
    assert f1.ndim == 2 and f1.shape[1] == 80
    assert f1.shape == f2.shape
    assert f1.dtype == np.float32
    assert np.all(np.isfinite(f1))
    assert abs(float(f1.mean())) < 1e-4


def test_turn_repr_hides_biometric_audio():
    pcm = _tone_pcm(150.0, dur_s=1.0)
    turn = Turn(id="t1", source="voice", utterance="delete all", audio_pcm=pcm)
    text = repr(turn)
    assert "audio_pcm" not in text


def test_default_flags_stay_off():
    cfg = Config()
    assert cfg.features.input_injection is False
    assert cfg.features.speaker_verify is False


async def test_dispatcher_speaker_verify_hook_gated_on_flag(tmp_path: Path):
    db = Db(tmp_path / "vesper.db")
    await db.open()
    try:
        bus = EventBus()
        state = StateMachine(bus)

        async def _confirm_yes(_turn_id: str) -> str:
            return "yes"

        prompts = Prompts(bus, state, listen_reply=_confirm_yes)
        reg = Registry()
        ran: list[str] = []

        async def _run_safe(_ctx: HandlerContext) -> Result:
            ran.append("safe")
            return Result(ok=True, summary="safe ok")

        async def _run_dest(_ctx: HandlerContext) -> Result:
            ran.append("destructive")
            return Result(ok=True, summary="dest ok")

        reg.register(
            Handler(id="test.safe", risk="safe", read_only=True, run=_run_safe)
        )
        reg.register(
            Handler(
                id="test.dest",
                risk="destructive",
                read_only=False,
                run=_run_dest,
                describe=lambda _a: "run destructive test",
            )
        )

        verify_calls: list[str] = []
        allow = {"val": False}

        async def _fake_verify(turn: Turn) -> bool:
            verify_calls.append(turn.id)
            return allow["val"]

        # 1) Flag OFF (default): verifier is NEVER called, destructive still prompts & runs
        disp_off = Dispatcher(
            reg,
            prompts,
            bus,
            AuditLog(db),
            UndoLog(db),
            verify_speaker=_fake_verify,
            speaker_verify_enabled=False,
        )
        t1 = Turn(id="t-off", source="voice", utterance="do destructive")
        state.set(State.THINKING, t1.id, reason="test")
        res1 = await disp_off.call("test.dest", {}, t1)
        state.set(State.IDLE, t1.id, reason="test_done")
        assert res1.ok is True
        assert verify_calls == []
        assert ran == ["destructive"]

        # 2) Flag ON: safe handler does NOT call verifier
        disp_on = Dispatcher(
            reg,
            prompts,
            bus,
            AuditLog(db),
            UndoLog(db),
            verify_speaker=_fake_verify,
            speaker_verify_enabled=True,
        )
        t2 = Turn(id="t-safe", source="voice", utterance="do safe")
        res2 = await disp_on.call("test.safe", {}, t2)
        assert res2.ok is True
        assert verify_calls == []

        # 3) Flag ON + verifier returns False: destructive is refused BEFORE confirmation
        t3 = Turn(id="t-deny", source="voice", utterance="do destructive")
        res3 = await disp_on.call("test.dest", {}, t3)
        assert res3.ok is False
        assert "speaker not verified" in res3.summary
        assert verify_calls == ["t-deny"]
        assert ran == ["destructive", "safe"]

        # 4) Flag ON + verifier returns True: proceeds to confirm + execute
        allow["val"] = True
        t4 = Turn(id="t-allow", source="voice", utterance="do destructive")
        state.set(State.THINKING, t4.id, reason="test")
        res4 = await disp_on.call("test.dest", {}, t4)
        state.set(State.IDLE, t4.id, reason="test_done")
        assert res4.ok is True
        assert verify_calls == ["t-deny", "t-allow"]
        assert ran == ["destructive", "safe", "destructive"]
    finally:
        await db.close()


def test_vesperctl_voiceprint_delete_and_status(tmp_path: Path, monkeypatch, capsys):
    vp = tmp_path / "voiceprint.npz"
    vp.write_bytes(b"dummy")
    vp.chmod(0o600)

    cfg = Config()
    cfg.speaker.voiceprint_path = vp
    monkeypatch.setattr(ctl, "load_config", lambda: cfg)

    assert ctl.main(["voiceprint", "status"]) == 0
    assert "0o600" in capsys.readouterr().out

    assert ctl.main(["voiceprint", "delete"]) == 0
    assert not vp.exists()
    assert "Deleted voiceprint" in capsys.readouterr().out

    # Second delete reports not found
    assert ctl.main(["voiceprint", "delete"]) == 1
    assert "No voiceprint found" in capsys.readouterr().err


@pytest.mark.skipif(
    not CAMPPLUS_MODEL.exists(), reason="CAM++ ONNX model not downloaded"
)
async def test_speaker_verifier_onnx_enroll_verify_privacy_and_delete(
    tmp_path: Path, caplog
):
    vp = tmp_path / "voiceprint.npz"
    verifier = SpeakerVerifier(CAMPPLUS_MODEL, vp, threshold=0.55, min_audio_s=1.0)
    assert verifier.output_dim == 512

    # Not enrolled yet -> fail closed
    clip = _tone_pcm(140.0, dur_s=2.0)
    pre = verifier.verify_pcm(clip)
    assert pre.ok is False and pre.reason == "not_enrolled"

    # Enroll stores ONLY averaged embedding with 0o600 permissions
    with caplog.at_level(logging.DEBUG, logger="vesper.audio.speaker"):
        saved = verifier.enroll([clip, _tone_pcm(142.0, dur_s=2.0)])
    assert saved == vp
    assert stat.S_IMODE(vp.stat().st_mode) == 0o600
    with np.load(vp, allow_pickle=False) as data:
        assert set(data.files) == {"embedding", "model_name", "num_clips"}
        emb = data["embedding"]
        assert emb.shape == (512,)
        assert abs(float(np.linalg.norm(emb)) - 1.0) < 1e-4

    # Verify same signal succeeds; short audio fails; typed turn bypasses
    res = verifier.verify_pcm(clip)
    assert res.ok is True and res.score > 0.9

    short_res = verifier.verify_pcm(_tone_pcm(140.0, dur_s=0.2))
    assert short_res.ok is False and short_res.reason == "audio_too_short"

    voice_turn_ok = Turn(id="v1", source="voice", audio_pcm=clip)
    assert await verifier.verify_turn(voice_turn_ok) is True

    voice_turn_missing = Turn(id="v2", source="voice", audio_pcm=None)
    assert await verifier.verify_turn(voice_turn_missing) is False

    typed_turn = Turn(id="t1", source="typed", audio_pcm=None)
    assert await verifier.verify_turn(typed_turn) is True

    # Ensure no raw embedding vector values were logged
    joined_logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "embedding" not in joined_logs.lower()

    assert delete_voiceprint(vp) is True
    assert delete_voiceprint(vp) is False


@pytest.mark.skipif(
    not WESPEAKER_MODEL.exists(), reason="WeSpeaker ONNX model not downloaded"
)
def test_wespeaker_onnx_smoke(tmp_path: Path):
    verifier = SpeakerVerifier(WESPEAKER_MODEL, tmp_path / "vp.npz")
    assert verifier.output_dim == 256
    emb = verifier.embed(_tone_pcm(160.0, dur_s=2.0))
    assert emb.shape == (256,)
    assert abs(float(np.linalg.norm(emb)) - 1.0) < 1e-4
