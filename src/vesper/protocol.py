from enum import StrEnum
from typing import Any, Literal
from pydantic import BaseModel, Field

PROTOCOL_VERSION = 1


class State(StrEnum):
    IDLE = "IDLE"
    LISTENING = "LISTENING"
    THINKING = "THINKING"
    AWAITING_REPLY = "AWAITING_REPLY"


class EventType(StrEnum):
    # Names follow the Design's protocol table. Phase 1 uses this subset.
    STATE = "state_changed"  # data: {state, reason}
    WAKE = "wake_detected"  # data: {score, threshold, source: "wake"|"ptt"|"hotkey"}
    PARTIAL = "transcript_partial"  # data: {text, source: "cloud"|"local"}
    FINAL = "transcript_final"  # data: {text, source}
    TOKEN = "token"  # data: {text}  streaming answer text
    TOOL_STARTED = "tool_started"  # data: {tool, args_summary}
    TOOL_FINISHED = "tool_finished"  # data: {tool, ok, result_summary}
    ASK_USER = "ask_user"  # data: {question, timeout}
    ANSWER = "answer"  # data: {text}
    ERROR = "error"  # data: {code, message, recoverable}
    HEALTH = "health"  # data: {component, status}
    TRACE = (
        "trace"  # data: {marks: {name: ms}}  (new in Phase 1, not in the Design table)
    )


class Event(BaseModel):
    v: int = PROTOCOL_VERSION
    seq: int = 0  # set by the bus
    type: EventType
    turn_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class CommandType(StrEnum):
    SUBMIT_TEXT = (
        "submit_text"  # data: {text}. Typed input; while AWAITING_REPLY it is the reply
    )
    PUSH_TO_TALK = "push_to_talk"  # data: {action: "start"|"stop"}
    CANCEL_TURN = "cancel_turn"  # abandon the current turn


class Command(BaseModel):
    v: int = PROTOCOL_VERSION
    type: CommandType
    data: dict[str, Any] = Field(default_factory=dict)


def error(
    turn_id: str | None, code: str, message: str = "", recoverable: bool = True
) -> Event:
    return Event(
        type=EventType.ERROR,
        turn_id=turn_id,
        data={"code": code, "message": message, "recoverable": recoverable},
    )


def state_event(state: State, turn_id: str | None = None, reason: str = "") -> Event:
    return Event(
        type=EventType.STATE,
        turn_id=turn_id,
        data={"state": state.value, "reason": reason},
    )
