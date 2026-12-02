import tomllib
from pathlib import Path

from pydantic import BaseModel, Field


class Timeouts(BaseModel):
    no_speech_s: float = 8.0  # nobody speaks after the cue
    follow_up_s: float = 15.0  # waiting for a reply to ask_user
    hard_cap_s: float = 30.0  # longest single utterance
    turn_s: float = 90.0  # whole turn, agent included


class Wakeword(BaseModel):
    model: Path = Path("~/.local/share/vesper/hey_vesper.onnx")
    threshold: float = 0.5
    debounce_s: float = 2.0
    slow_ms: float = 65.0
    fast_ms: float = 50.0
    save_clips: bool = True
    log_dir: Path = Path("~/.local/state/vesper/wake")
    cue_wav: Path = Path("~/.local/share/vesper/cue.wav")
    near_miss_threshold: float = 0.3
    near_miss_interval_s: float = 10.0
    max_clips: int = 300


class Llm(BaseModel):
    base_url: str = "http://127.0.0.1:8080/v1"
    model: str = "qwen3.5-9b"  # the name llama-server reports; verify with /v1/models
    temperature: float = 0.2
    request_timeout_s: float = 60.0


class Api(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8765
    token_file: Path = Path("~/.local/state/vesper/token")
    allowed_origins: list[str] = Field(
        default_factory=lambda: ["http://127.0.0.1:8765"]
    )


class Config(BaseModel):
    timeouts: Timeouts = Timeouts()
    wakeword: Wakeword = Wakeword()
    llm: Llm = Llm()
    api: Api = Api()
    device_index: int = -1
    state_dir: Path = Path("~/.local/state/vesper")


def load_config(path: Path | None = None) -> Config:
    path = path or Path("~/.config/vesper/config.toml").expanduser()
    raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    cfg = Config(**raw)
    for section in (cfg, cfg.wakeword, cfg.api):
        for name, value in section:
            if isinstance(value, Path):
                setattr(section, name, value.expanduser())
    return cfg
