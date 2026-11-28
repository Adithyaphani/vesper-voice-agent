import asyncio
from typing import Literal

from vesper.protocol import Event, EventType


class FakeBackend:
    """Scriptable: pass behaviour="answer" | "ask" | "raise" | "hang"."""

    def __init__(self, behaviour: Literal["answer", "ask", "raise", "hang"] = "answer"):
        self.behaviour, self.resumed_with = behaviour, "unset"

    async def run(self, turn_id, user_text):
        if self.behaviour == "raise":
            raise RuntimeError("boom")
        if self.behaviour == "hang":
            await asyncio.sleep(3600)
        if self.behaviour == "ask":
            yield Event(type=EventType.ASK_USER, data={"question": "Which one?"})
            return
        yield Event(type=EventType.TOKEN, data={"text": "ok"})
        yield Event(type=EventType.ANSWER, data={"text": "ok"})

    async def resume(self, turn_id, reply):
        self.resumed_with = reply
        yield Event(type=EventType.ANSWER, data={"text": f"got {reply}"})

    async def pending_question(self, turn_id):
        return None
