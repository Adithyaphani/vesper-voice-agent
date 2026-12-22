"""MCP host, configuration model, registry sync, and diagnostics (Phase 3 Step 2).

Layer:
    MCP Host (`src/vesper/mcp/`). Connects external stdio/HTTP MCP servers
    configured in `~/.config/vesper/mcp.toml` to the shared `Registry` and
    `Dispatcher`. Nothing in `src/vesper/agent/` imports or talks to MCP.

Boundaries:
    - Unreviewed MCP tools default to `risk="destructive"`, `read_only=False`,
      `untrusted_output=True`, and never enter `background` or the router.
    - Sampling requests are refused (`sampling_handler=None`).
    - Discovered tool changes (`mcp_tools_changed`) apply only at session
      boundaries so mid-session `llama.cpp` prompt caches remain warm.

References:
    - Phase 3 Guide v2.0.7 (§2), Implementation Plan v2.0.7 (MCP host).
"""

from .config import (
    DEFAULT_MCP_CONFIG_PATH,
    ArgKind,
    McpConfig,
    McpDefaults,
    ServerConfig,
    ToolRule,
    load_mcp_config,
    mask_env,
    resolve_env,
    save_mcp_config,
)
from .doctor import DoctorIssue, run_doctor
from .elicitation import active_handler_ctx, handle_elicitation, is_secret_elicitation
from .host import McpHost
from .procs import ProcessSupervisor
from .sync import sync_mcp_tools

__all__ = [
    "DEFAULT_MCP_CONFIG_PATH",
    "ArgKind",
    "DoctorIssue",
    "McpConfig",
    "McpDefaults",
    "McpHost",
    "ProcessSupervisor",
    "ServerConfig",
    "ToolRule",
    "active_handler_ctx",
    "handle_elicitation",
    "is_secret_elicitation",
    "load_mcp_config",
    "mask_env",
    "resolve_env",
    "run_doctor",
    "save_mcp_config",
    "sync_mcp_tools",
]
