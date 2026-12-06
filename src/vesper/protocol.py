from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

PROTOCOL_VERSION = 2


class State(StrEnum):
    IDLE = "IDLE"
    LISTENING = "LISTENING"
    THINKING = "THINKING"
    AWAITING_REPLY = "AWAITING_REPLY"
    COMMAND_SESSION = "COMMAND_SESSION"
    CONVERSATION = "CONVERSATION"  # never entered unless features.conversation is on


class EventType(StrEnum):
    # Names follow Design v2.0.6 + Phase 2 Guide v2.0.6 protocol table.
    STATE = "state_changed"  # data: {state, reason}
    WAKE = "wake_detected"  # data: {score, threshold, source: "wake"|"ptt"|"hotkey"}
    PARTIAL = "transcript_partial"  # data: {text, source: "cloud"|"local"}
    FINAL = "transcript_final"  # data: {text, source}
    ROUTE_DECISION = "route_decision"  # data: {tier, intent, confidence}
    TOKEN = "token"  # data: {text}  streaming answer text
    TOOL_STARTED = "tool_started"  # data: {tool, args_summary}
    TOOL_FINISHED = "tool_finished"  # data: {tool, ok, result_summary}
    ASK_USER = "ask_user"  # data: {prompt_id?, question, timeout}
    CANDIDATES = "candidates"  # data: {prompt_id, items, text, expires_s}
    CONFIRM_REQUEST = "confirm_request"  # data: {prompt_id, text, risk, expires_s}
    PROMPT_CLOSED = "prompt_closed"  # data: {prompt_id, outcome}
    ACTION_DONE = "action_done"  # data: {summary, undo_id}
    REMINDER_FIRED = "reminder_fired"  # data: {job_id, text, late}
    ANSWER = "answer"  # data: {text}
    ERROR = "error"  # data: {code, message, recoverable}
    HEALTH = "health"  # data: {component, status}
    TRACE = "trace"  # data: {marks: {name: ms}, meta: {...}}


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
    PUSH_TO_TALK = "push_to_talk"  # data: {action: "start"|"stop"|"toggle"}
    CANCEL_TURN = "cancel_turn"  # abandon the current turn
    CONFIRM = "confirm"  # data: {prompt_id?}
    DENY = "deny"  # data: {prompt_id?}
    SELECT_CANDIDATE = "select_candidate"  # data: {prompt_id?, n?, id?}
    UNDO = "undo"  # undo the latest reversible action in the current session
    ACK_REMINDER = "ack_reminder"  # data: {job_id?}
    SNOOZE = "snooze"  # data: {job_id?, minutes}
    NEW_SESSION = "new_session"  # start a fresh conversation session
    START_COMMAND_SESSION = "start_command_session"
    END_COMMAND_SESSION = "end_command_session"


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


def route_decision(
    turn_id: str | None, tier: int, intent: str | None, confidence: float
) -> Event:
    return Event(
        type=EventType.ROUTE_DECISION,
        turn_id=turn_id,
        data={"tier": tier, "intent": intent, "confidence": confidence},
    )


def confirm_request(
    turn_id: str | None,
    prompt_id: str,
    text: str,
    risk: str,
    expires_s: float,
) -> Event:
    return Event(
        type=EventType.CONFIRM_REQUEST,
        turn_id=turn_id,
        data={
            "prompt_id": prompt_id,
            "text": text,
            "risk": risk,
            "expires_s": expires_s,
        },
    )


def candidates_event(
    turn_id: str | None,
    prompt_id: str,
    items: list[dict[str, Any]],
    text: str,
    expires_s: float,
) -> Event:
    return Event(
        type=EventType.CANDIDATES,
        turn_id=turn_id,
        data={
            "prompt_id": prompt_id,
            "items": items,
            "text": text,
            "expires_s": expires_s,
        },
    )


def prompt_closed(turn_id: str | None, prompt_id: str, outcome: str) -> Event:
    return Event(
        type=EventType.PROMPT_CLOSED,
        turn_id=turn_id,
        data={"prompt_id": prompt_id, "outcome": outcome},
    )


def action_done(turn_id: str | None, summary: str, undo_id: int | None = None) -> Event:
    return Event(
        type=EventType.ACTION_DONE,
        turn_id=turn_id,
        data={"summary": summary, "undo_id": undo_id},
    )


def reminder_fired(job_id: str, text: str, late: bool = False) -> Event:
    return Event(
        type=EventType.REMINDER_FIRED,
        turn_id=None,
        data={"job_id": job_id, "text": text, "late": late},
    )
