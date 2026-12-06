import json
from dataclasses import dataclass
from typing import Any


@dataclass
class Inverse:
    """How to undo a reversible handler call; persisted in undo_log."""

    handler_id: str
    args: dict[str, Any]


@dataclass
class Result:
    ok: bool
    summary: str = ""  # short and speakable; the empty-answer fallback speaks it
    data: Any = None  # raw result for the agent (JSON-able, truncated when sent)
    error: str | None = None
    inverse: Inverse | None = None

    @staticmethod
    def error_(msg: str) -> "Result":
        return Result(False, summary=msg, error=msg)

    def for_model(self, limit: int = 4000) -> str:
        body = self.error or (
            json.dumps(self.data, default=str) if self.data is not None else ""
        )
        if body and body != self.summary:
            text = f"{self.summary}\n{body}" if self.summary else body
        else:
            text = self.summary
        return text[:limit]
