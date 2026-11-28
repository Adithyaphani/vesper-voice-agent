from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.tools import tool
from pydantic import BaseModel

ACTION_REQUESTS = (
    "action_requests"  # the one place the payload key is defined (v1's keyError)
)
TIMEOUT_NOTE = (
    "The user did not answer. Do not call ask_user again. "
    "Continue without that detail if you can; otherwise stop and say what is missing."
)


@tool
def ask_user(question: str) -> str:
    """Ask the user one short, specific question. This is the only way to ask the user anything.
    Use only when a required detail is missing and cannot be reasonably inferred or defaulted."""
    raise RuntimeError("never executed: the middleware intercepts ask_user")


def hitl_middleware() -> HumanInTheLoopMiddleware:
    return HumanInTheLoopMiddleware(interrupt_on={"ask_user": True})


class PendingQuestion(BaseModel):
    text: str
    tool_call_id: str | None = None


def parse_interrupt(value: dict) -> PendingQuestion:
    """value is Interrupt.value. Verified shape (langchain 1.5.2):
    {"action_requests": [{"name", "args", "description"}], "review_configs": [...]}"""
    request = value[ACTION_REQUESTS][0]
    return PendingQuestion(text=request["args"]["question"])


def respond_decision(reply: str | None) -> dict:
    """`respond` returns the text to the model as the ask_user tool's normal result.
    A timeout resumes with the explicit note, never with nothing."""
    return {"type": "respond", "message": reply if reply is not None else TIMEOUT_NOTE}
