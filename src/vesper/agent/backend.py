from collections.abc import AsyncIterator
from typing import Any, Protocol

from ..protocol import Event


class AgentBackend(Protocol):
    def run(
        self,
        turn_id: str,
        user_text: str,
        *,
        session_id: str | None = None,
        turn: Any = None,
    ) -> AsyncIterator[Event]: ...

    def resume(
        self,
        turn_id: str,
        reply: str | None,
        *,
        session_id: str | None = None,
    ) -> AsyncIterator[Event]:
        """reply is None when the user did not answer in time."""
        ...

    async def pending_question(self, thread_id: str) -> str | None: ...
