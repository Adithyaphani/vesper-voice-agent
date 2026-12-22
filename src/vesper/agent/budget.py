"""Tool-budget gate for agent turns (Phase 3 Step 3.5).

Layer:
    Agent / Budget Gate. Compares the live visible tool count for a profile
    (including MCP tools and `ask_user`) against `[models.<name>].tool_budget`
    and produces a clear spoken/user-facing error rather than silently
    dropping tools.
"""

from __future__ import annotations

from ..config import Config


def get_tool_budget(cfg: Config, model: str = "local") -> int:
    """Return the configured `tool_budget` for `model` (default `"local"`)."""
    entry = getattr(cfg.models, model, None)
    if entry is None:
        return cfg.models.local.tool_budget
    return int(entry.tool_budget)


def budget_ok(cfg: Config, n_visible: int, model: str = "local") -> bool:
    """Return `True` when `n_visible` is within the configured `tool_budget`."""
    return n_visible <= get_tool_budget(cfg, model=model)


def budget_error_message(n_visible: int, budget: int, *, profile: str = "core") -> str:
    """Build a short speakable error explaining that the tool list exceeds budget."""
    return (
        f"I cannot run this turn because the {profile} profile has {n_visible} visible "
        f"tools, which exceeds the model tool budget of {budget}. Disable or hide some "
        f"tools before trying again."
    )
