import asyncio
from dataclasses import dataclass
from typing import Protocol


@dataclass
class SttResult:
    text: str | None  # None means nothing usable was heard
    reason: str  # "final" | "no_speech" | "hard_cap" | "error" | "cancelled"
    source: str = "cloud"  # "local" | "cloud" | "offline"


class Stt(Protocol):
    async def transcribe(
        self,
        frames: asyncio.Queue[bytes],
        on_partial,
        preroll: list[bytes] | None = None,
    ) -> SttResult: ...
