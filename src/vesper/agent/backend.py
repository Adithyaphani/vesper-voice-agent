from collections.abc import AsyncIterator
from typing import Protocol

from ..protocol import Event


class AgentBackend(Protocol):
    def run(self, turn_id: str, user_text: str) -> AsyncIterator[Event]: ...
    def resume(self, turn_id: str, reply: str | None) -> AsyncIterator[Event]:
        """reply is None when the user did not answer in time."""
        ...

    async def pending_question(self, turn_id: str) -> str | None: ...
