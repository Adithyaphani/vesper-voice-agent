from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from vesper.audio.wake import RESULT_KEY, load_model

MODEL = Path("~/.local/share/vesper/hey_vesper.onnx").expanduser()
POSITIVES_DIR = Path("fixtures/wake/positives")
HAS_POSITIVES = POSITIVES_DIR.is_dir() and any(POSITIVES_DIR.glob("*.wav"))

pytestmark = [
    pytest.mark.audio,
    pytest.mark.skipif(not MODEL.exists(), reason="no wake model installed"),
    pytest.mark.skipif(not HAS_POSITIVES, reason="no wake positive fixtures present"),
]


def test_recorded_positive_scores_above_threshold():
    model = load_model(MODEL)
    clip = min(POSITIVES_DIR.glob("*.wav"))
    audio, sr = sf.read(clip, dtype="int16")
    assert sr == 16000
    audio = np.pad(audio, (max(0, 32000 - len(audio)), 0))[-32000:]
    assert model.predict(audio)[RESULT_KEY] >= 0.5
