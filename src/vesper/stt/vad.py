"""Voice Activity Detection (WebRTC VAD + Silero ONNX VAD) for 80 ms 16 kHz frames (Phase 2 Guide §10.1)."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

import numpy as np

from ..ort import ort_options

SAMPLE_RATE = 16000


@dataclass(frozen=True)
class VadEvent:
    kind: Literal["speech_start", "speech_end"]
    sample_offset: int = 0


class Vad(Protocol):
    hangover_ms: float

    def feed(self, frame: np.ndarray) -> list[VadEvent]: ...
    def reset(self) -> None: ...


def _to_int16_1d(frame: np.ndarray | bytes | bytearray | memoryview) -> np.ndarray:
    if isinstance(frame, (bytes, bytearray, memoryview)):
        return np.frombuffer(frame, dtype=np.int16)
    arr = np.asarray(frame, dtype=np.int16)
    return arr.reshape(-1)


class _VadHysteresis:
    """Turns per-chunk speech booleans into debounced `speech_start` / `speech_end` events."""

    def __init__(
        self,
        *,
        hangover_ms: float = 300.0,
        min_speech_ms: float = 80.0,
    ) -> None:
        self.hangover_ms = float(hangover_ms)
        self.min_speech_ms = float(min_speech_ms)
        self.reset()

    def reset(self) -> None:
        self.in_speech = False
        self._speech_ms = 0.0
        self._silence_ms = 0.0
        self._samples_seen = 0

    def step(self, is_speech: bool, chunk_samples: int) -> VadEvent | None:
        chunk_ms = (chunk_samples / SAMPLE_RATE) * 1000.0
        self._samples_seen += chunk_samples
        if not self.in_speech:
            if is_speech:
                self._speech_ms += chunk_ms
                if self._speech_ms >= self.min_speech_ms:
                    self.in_speech = True
                    self._silence_ms = 0.0
                    return VadEvent("speech_start", sample_offset=self._samples_seen)
            else:
                self._speech_ms = 0.0
            return None

        if is_speech:
            self._silence_ms = 0.0
            return None

        self._silence_ms += chunk_ms
        if self._silence_ms >= self.hangover_ms:
            self.in_speech = False
            self._speech_ms = 0.0
            self._silence_ms = 0.0
            return VadEvent("speech_end", sample_offset=self._samples_seen)
        return None


class WebRtcVad:
    """WebRTC VAD splitting each 80 ms (1280-sample) frame into four 20 ms (320-sample) pieces."""

    def __init__(
        self,
        *,
        aggressiveness: int = 2,
        hangover_ms: float = 300.0,
        min_speech_ms: float = 80.0,
    ) -> None:
        import webrtcvad

        self._vad = webrtcvad.Vad(aggressiveness)
        self.hangover_ms = float(hangover_ms)
        self._hyst = _VadHysteresis(
            hangover_ms=hangover_ms, min_speech_ms=min_speech_ms
        )
        self._buf = np.zeros(0, dtype=np.int16)

    def reset(self) -> None:
        self._hyst.reset()
        self._buf = np.zeros(0, dtype=np.int16)

    def feed(self, frame: np.ndarray) -> list[VadEvent]:
        pcm = _to_int16_1d(frame)
        if pcm.size == 0:
            return []
        self._buf = np.concatenate((self._buf, pcm)) if self._buf.size else pcm
        events: list[VadEvent] = []
        chunk_len = 320  # 20 ms at 16 kHz
        pos = 0
        while pos + chunk_len <= self._buf.size:
            piece = self._buf[pos : pos + chunk_len]
            pos += chunk_len
            speaking = bool(self._vad.is_speech(piece.tobytes(), SAMPLE_RATE))
            ev = self._hyst.step(speaking, chunk_len)
            if ev is not None:
                events.append(ev)
        self._buf = self._buf[pos:]
        return events


class SileroVad:
    """Silero ONNX VAD buffering 80 ms frames into 32 ms (512-sample) 16 kHz chunks."""

    def __init__(
        self,
        model_path: Path | str,
        *,
        threshold: float = 0.5,
        hangover_ms: float = 300.0,
        min_speech_ms: float = 96.0,
    ) -> None:
        from onnxruntime import InferenceSession

        p = Path(model_path).expanduser()
        if not p.exists():
            raise FileNotFoundError(f"Silero VAD model not found: {p}")
        self._ort_session = InferenceSession(
            str(p), sess_options=ort_options(), providers=["CPUExecutionProvider"]
        )
        self._input_names = {i.name for i in self._ort_session.get_inputs()}
        self._is_v5 = "state" in self._input_names
        self.threshold = float(threshold)
        self.hangover_ms = float(hangover_ms)
        self._hyst = _VadHysteresis(
            hangover_ms=hangover_ms, min_speech_ms=min_speech_ms
        )
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)
        self.reset()

    def reset(self) -> None:
        self._hyst.reset()
        self._buf = np.zeros(0, dtype=np.float32)
        self._context = np.zeros((1, 64), dtype=np.float32)
        if self._is_v5:
            self._state = np.zeros((2, 1, 128), dtype=np.float32)
        else:
            self._h = np.zeros((2, 1, 64), dtype=np.float32)
            self._c = np.zeros((2, 1, 64), dtype=np.float32)

    def _prob(self, chunk_f32: np.ndarray) -> float:
        x = chunk_f32.reshape(1, 512)
        if self._is_v5:
            inp = np.concatenate((self._context, x), axis=1)
            out, self._state = self._ort_session.run(
                None, {"input": inp, "state": self._state, "sr": self._sr}
            )
            self._context = x[:, -64:]
            return float(np.asarray(out).reshape(-1)[0])
        out, self._h, self._c = self._ort_session.run(
            None, {"input": x, "h": self._h, "c": self._c, "sr": self._sr}
        )
        return float(np.asarray(out).reshape(-1)[0])

    def feed(self, frame: np.ndarray) -> list[VadEvent]:
        pcm = _to_int16_1d(frame)
        if pcm.size == 0:
            return []
        f32 = pcm.astype(np.float32) / 32768.0
        self._buf = np.concatenate((self._buf, f32)) if self._buf.size else f32
        events: list[VadEvent] = []
        chunk_len = 512  # 32 ms at 16 kHz
        pos = 0
        while pos + chunk_len <= self._buf.size:
            piece = self._buf[pos : pos + chunk_len]
            pos += chunk_len
            prob = self._prob(piece)
            ev = self._hyst.step(prob >= self.threshold, chunk_len)
            if ev is not None:
                events.append(ev)
        self._buf = self._buf[pos:]
        return events


class EnergyVad:
    """Lightweight RMS-energy VAD useful for deterministic tests without external binaries."""

    def __init__(
        self,
        *,
        rms_threshold: float = 500.0,
        hangover_ms: float = 300.0,
        min_speech_ms: float = 80.0,
    ) -> None:
        self.rms_threshold = float(rms_threshold)
        self.hangover_ms = float(hangover_ms)
        self._hyst = _VadHysteresis(
            hangover_ms=hangover_ms, min_speech_ms=min_speech_ms
        )

    def reset(self) -> None:
        self._hyst.reset()

    def feed(self, frame: np.ndarray) -> list[VadEvent]:
        pcm = _to_int16_1d(frame)
        if pcm.size == 0:
            return []
        rms = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2)))
        ev = self._hyst.step(rms >= self.rms_threshold, pcm.size)
        return [ev] if ev is not None else []
