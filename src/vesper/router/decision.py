from dataclasses import dataclass, field
from typing import Any


@dataclass
class RouteDecision:
    tier: int  # 0 = agent fall-through, 1 = exact grammar, 2 = semantic
    intent: str | None = None
    handler_id: str | None = None
    confidence: float = 0.0
    slots: dict[str, Any] = field(default_factory=dict)
    args: dict[str, Any] = field(default_factory=dict)
    cancelled: bool = False
    cancel_reason: str = ""

    @property
    def route_name(self) -> str:
        if self.tier == 1:
            return "exact"
        if self.tier == 2:
            return "semantic"
        return "agent"

    @staticmethod
    def agent() -> "RouteDecision":
        return RouteDecision(tier=0)
