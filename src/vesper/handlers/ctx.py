import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..bus import EventBus
from ..trace import Trace


@dataclass
class Turn:
    """Mutable per-turn context shared across router, dispatcher, and agent."""

    id: str
    session_id: str = ""
    profile: str = "core"
    source: str = "typed"
    utterance: str = ""
    saw_untrusted: bool = False
    last_summary: str = ""
    trace: Trace | None = None
    audio_pcm: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.session_id:
            self.session_id = self.id


class HandlerContext:
    """Passed as the first argument (`ctx`) to every handler's `run(ctx, **args)`."""

    def __init__(
        self,
        *,
        turn: Turn,
        prompts: Any,
        bus: EventBus,
        clock: Callable[[], datetime] | None = None,
        handler: Any = None,
        confirm_s: float = 15.0,
        select_s: float = 15.0,
        ask_s: float = 15.0,
    ):
        self.turn = turn
        self.prompts = prompts
        self.bus = bus
        self._clock = clock
        self.handler = handler
        self._confirm_s = confirm_s
        self._select_s = select_s
        self._ask_s = ask_s
        self._timeout_cm: asyncio.Timeout | None = None

    def bind_timeout(self, cm: asyncio.Timeout) -> None:
        self._timeout_cm = cm

    def now(self) -> datetime:
        return self._clock() if self._clock is not None else datetime.now().astimezone()

    async def confirm(
        self,
        text: str,
        *,
        risk: str | None = None,
        expires_s: float | None = None,
    ) -> bool:
        use_risk = risk or (self.handler.risk if self.handler is not None else "safe")
        ans = await self.prompts.open(
            "confirm",
            self.turn.id,
            text,
            expires_s=self._confirm_s if expires_s is None else expires_s,
            risk=use_risk,
            timeout_cm=self._timeout_cm,
        )
        return ans is True

    async def select(
        self,
        text: str,
        options: list[dict[str, Any]],
        *,
        expires_s: float | None = None,
    ) -> Any:
        return await self.prompts.open(
            "select",
            self.turn.id,
            text,
            options=options,
            expires_s=self._select_s if expires_s is None else expires_s,
            timeout_cm=self._timeout_cm,
        )

    async def ask(
        self,
        question: str,
        *,
        expires_s: float | None = None,
    ) -> str | None:
        return await self.prompts.open(
            "ask",
            self.turn.id,
            question,
            expires_s=self._ask_s if expires_s is None else expires_s,
            timeout_cm=self._timeout_cm,
        )
