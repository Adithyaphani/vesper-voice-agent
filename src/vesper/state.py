import asyncio
from .protocol import State, state_event
from .bus import EventBus

LEGAL = {
    State.IDLE: {State.LISTENING, State.THINKING},  # THINKING directly for typed text
    State.LISTENING: {
        State.THINKING,
        State.IDLE,
    },  # speech, transcription and hand-off all count as LISTENING
    State.THINKING: {State.AWAITING_REPLY, State.IDLE},
    State.AWAITING_REPLY: {State.THINKING, State.IDLE},
}


class StateMachine:
    def __init__(self, bus: EventBus):
        self.bus, self._state = bus, State.IDLE

    def get(self) -> str:
        return self._state.value

    def set(self, new: State, turn_id: str | None = None, reason: str = "") -> None:
        if new == self._state:
            return
        if new is not State.IDLE and new not in LEGAL[self._state]:
            raise RuntimeError(f"illegal transition {self._state} -> {new}")
        self._state = new
        self.bus.emit(state_event(new, turn_id, reason))

    def force_idle(self, turn_id: str | None = None) -> None:
        """Always allowed. Used from `finally` blocks."""
        self.set(State.IDLE, turn_id)
