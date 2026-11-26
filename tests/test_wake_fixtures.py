import pytest, soundfile as sf, numpy as np
from pathlib import Path
from vesper.audio.wake import load_model, RESULT_KEY

MODEL = Path("~/.local/share/vesper/hey_vesper.onnx").expanduser()
pytestmark = pytest.mark.skipif(not MODEL.exists(), reason="no wake model installed")

def test_recorded_positive_scores_above_threshold():
    model = load_model(MODEL)
    clip = sorted(Path("fixtures/wake/positives").glob("*.wav"))[0]
    audio, sr = sf.read(clip, dtype="int16"); assert sr == 16000
    audio = np.pad(audio, (max(0, 32000 - len(audio)), 0)[-32000:])
    assert model.predict(audio)[RESULT_KEY] >= 0.5