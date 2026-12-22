"""Convert discovered MCP tools into `Handler` entries for `Registry.sync_mcp`.

Layer:
    MCP Host / Registry Sync. Enforces unreviewed MCP defaults (ignoring
    server `readOnlyHint`), hides tools with undeclared url/path-like
    arguments, and constructs permissive Pydantic argument models from MCP
    JSON Schema.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field, create_model

from ..handlers.registry import Handler, Registry, _is_forbidden_agent_arg
from ..handlers.result import Result
from .config import McpConfig, ToolRule

_JSON_TYPE_MAP: dict[str, type[Any]] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list[Any],
    "object": dict[str, Any],
}


def _tool_field(tool: Any, attr: str, default: Any = None) -> Any:
    if isinstance(tool, dict):
        return tool.get(attr, default)
    return getattr(tool, attr, default)


def _input_schema_for(tool: Any) -> dict[str, Any]:
    schema = _tool_field(tool, "input_schema")
    if schema is None:
        schema = _tool_field(tool, "inputSchema")
    return dict(schema) if isinstance(schema, dict) else {}


def _build_args_model(model_name: str, schema: dict[str, Any]) -> type[BaseModel]:
    props = (
        schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    )
    required = set(schema.get("required") or ())
    fields: dict[str, tuple[Any, Any]] = {}
    for prop_name, spec in props.items():
        if not isinstance(spec, dict):
            spec = {}
        jtype = spec.get("type")
        if isinstance(jtype, list):
            non_null = [t for t in jtype if t != "null"]
            py_type = _JSON_TYPE_MAP.get(non_null[0], Any) if non_null else Any
        else:
            py_type = _JSON_TYPE_MAP.get(jtype, Any)
        desc = spec.get("description")
        if prop_name in required:
            fields[prop_name] = (
                py_type,
                Field(..., description=desc) if desc else ...,
            )
        else:
            default = spec.get("default", None)
            opt_type = py_type | None if default is None else py_type
            fields[prop_name] = (
                opt_type,
                Field(default=default, description=desc) if desc else default,
            )
    return create_model(f"McpArgs_{model_name}", **fields)


_URL_PROP_RE = re.compile(
    r"(?:^|_)(?:url|uri|href|link|endpoint|address)(?:$|_)", re.IGNORECASE
)
_PATH_PROP_RE = re.compile(
    r"(?:^|_)(?:path|file|filename|dir|directory|folder|cwd)(?:$|_)", re.IGNORECASE
)


def _is_sensitive_mcp_prop(arg_name: str, spec: Any) -> bool:
    if _is_forbidden_agent_arg(arg_name, Any):
        return True
    if _URL_PROP_RE.search(arg_name) or _PATH_PROP_RE.search(arg_name):
        return True
    return bool(
        isinstance(spec, dict) and spec.get("format") in ("uri", "uri-reference")
    )


def _has_undeclared_sensitive_arg(
    schema: dict[str, Any], rule: ToolRule | None
) -> bool:
    props = (
        schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    )
    declared = set(rule.args.keys()) if rule is not None else set()
    for arg_name, spec in props.items():
        if arg_name in declared:
            continue
        if _is_sensitive_mcp_prop(arg_name, spec):
            return True
    return False


@dataclass
class SyncSummary:
    """Per-server tool visibility and review summary produced by `build_mcp_handlers`."""

    total: int = 0
    visible: int = 0
    hidden: int = 0
    unreviewed: int = 0
    hidden_reasons: dict[str, int] = field(default_factory=dict)


def build_mcp_handlers(
    server_name: str,
    tools: Sequence[Any],
    cfg: McpConfig,
    call_fn: Callable[[str, str, dict[str, Any], Any], Awaitable[Result]],
) -> tuple[list[Handler], SyncSummary]:
    """Build `Handler` instances for discovered tools on `server_name`.

    Returns `(handlers, summary)`. Unreviewed tools always default to
    `risk="destructive"`, `read_only=False`, `untrusted_output=True`, and
    exclude `"background"`. Server `readOnlyHint` is intentionally ignored.
    """
    srv = cfg.servers[server_name]
    default_mode = cfg.effective_tools_default(server_name)
    timeout_s = cfg.effective_call_timeout_s(server_name)
    handlers: list[Handler] = []
    unreviewed = 0
    reasons: Counter[str] = Counter()

    for tool in tools:
        tool_name = str(_tool_field(tool, "name", "")).strip()
        if not tool_name:
            continue
        desc = str(_tool_field(tool, "description", "") or "")
        schema = _input_schema_for(tool)
        rule = cfg.tool_rule_for(server_name, tool_name)

        hid = f"mcp.{server_name}.{tool_name}"
        mname = (
            rule.model_name
            if rule is not None and rule.model_name
            else hid.replace(".", "_")
        )

        hidden_reason: str | None = None
        if rule is None:
            unreviewed += 1
            risk = "destructive"
            read_only = False
            visible = default_mode == "confirm"
            if not visible:
                hidden_reason = f"tools_default={default_mode}"
            profiles = tuple(p for p in srv.profiles if p != "background")
            untrusted_output = True
        else:
            risk = rule.risk
            read_only = rule.read_only
            visible = rule.visible
            if not visible:
                hidden_reason = "rule:visible=false"
            profiles = tuple(
                rule.profiles if rule.profiles is not None else srv.profiles
            )
            untrusted_output = rule.untrusted_output

        # Any tool with an undeclared url-like or path-like arg stays hidden until Step 3 rule declares it.
        if _has_undeclared_sensitive_arg(schema, rule):
            visible = False
            hidden_reason = "undeclared_sensitive_arg"

        # ADR 0007: browser-profile servers with url arguments must declare a `domains` allowlist.
        if (
            "browser" in profiles
            and rule is not None
            and any(kind == "url" for kind in rule.args.values())
            and not rule.domains
        ):
            visible = False
            hidden_reason = "browser_missing_domains"

        if not visible and hidden_reason is not None:
            reasons[hidden_reason] += 1

        args_model = _build_args_model(mname, schema)

        async def _run(
            ctx: Any,
            _srv: str = server_name,
            _tool: str = tool_name,
            **kwargs: Any,
        ) -> Result:
            from .elicitation import active_handler_ctx

            tok = active_handler_ctx.set(ctx)
            try:
                return await call_fn(_srv, _tool, kwargs, ctx.turn)
            finally:
                active_handler_ctx.reset(tok)

        handlers.append(
            Handler(
                id=hid,
                risk=risk,
                read_only=read_only,
                untrusted_output=untrusted_output,
                source="mcp",
                server=server_name,
                tool_name=tool_name,
                profiles=profiles,
                agent_visible=visible,
                model_name=mname,
                description=desc,
                args_model=args_model,
                timeout_s=timeout_s,
                typed_args=dict(rule.args) if rule is not None else {},
                url_domains=tuple(rule.domains) if rule is not None else (),
                path_roots=tuple(rule.roots) if rule is not None else (),
                run=_run,
            )
        )
    visible_count = sum(1 for h in handlers if h.agent_visible)
    summary = SyncSummary(
        total=len(handlers),
        visible=visible_count,
        hidden=len(handlers) - visible_count,
        unreviewed=unreviewed,
        hidden_reasons=dict(reasons),
    )
    return handlers, summary


def sync_mcp_tools(
    registry: Registry,
    server_name: str,
    tools: Sequence[Any],
    cfg: McpConfig,
    call_fn: Callable[[str, str, dict[str, Any], Any], Awaitable[Result]],
) -> tuple[list[Handler], SyncSummary]:
    """Build and register MCP handlers for `server_name` via `registry.sync_mcp()`."""
    handlers, summary = build_mcp_handlers(server_name, tools, cfg, call_fn)
    registry.sync_mcp(server_name, handlers)
    return handlers, summary
