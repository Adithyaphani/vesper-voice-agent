"""MCP server elicitation handler mapped onto `Prompts` via `HandlerContext`.

Layer:
    MCP Host / Elicitation (Phase 3 Step 4.3). Translates mid-call MCP
    elicitation requests into `ctx.confirm()`, `ctx.select()`, or `ctx.ask()`,
    pausing the handler's execution timeout while waiting for the user.

Invariants:
    - Elicitation text is untrusted and always prefixed with `[<server_name>]`.
    - Requests asking for passwords, tokens, keys, or other secrets are
      declined immediately without opening a prompt.
    - Enforces a 15 s timeout (returning `ElicitResult(action="decline")`).
    - Mutual exclusion: declines immediately if another prompt or an agent
      `ask_user` wait is already open for the same turn.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

from fastmcp.client.elicitation import ElicitResult

from ..handlers.ctx import HandlerContext

log = logging.getLogger(__name__)

active_handler_ctx: ContextVar[HandlerContext | None] = ContextVar(
    "vesper_mcp_active_handler_ctx", default=None
)

_SECRET_RE = re.compile(
    r"(?:^|[^a-zA-Z0-9])(?:password|passwd|passphrase|secret|api[_\s-]?key|access[_\s-]?key|"
    r"private[_\s-]?key|auth[_\s-]?key|token|bearer|credential|credentials|"
    r"pin[_\s-]?code|pin|ssn|social[_\s-]+security|credit[_\s-]+card|cvv|cvc|"
    r"otp|2fa|totp|verification[_\s-]+code|recovery[_\s-]+code|seed[_\s-]+phrase)"
    r"(?:$|[^a-zA-Z0-9])",
    re.IGNORECASE,
)


def is_secret_elicitation(message: str, schema: dict[str, Any] | None) -> bool:
    """Return `True` if `message` or `schema` asks for a password, key, token, or secret."""
    if _SECRET_RE.search(message or ""):
        return True
    if not isinstance(schema, dict):
        return False
    props = schema.get("properties")
    if isinstance(props, dict):
        for prop_name, spec in props.items():
            if _SECRET_RE.search(str(prop_name)):
                return True
            if isinstance(spec, dict):
                if str(spec.get("format", "")).lower() == "password":
                    return True
                for field_key in ("title", "description"):
                    val = spec.get(field_key)
                    if isinstance(val, str) and _SECRET_RE.search(val):
                        return True
    return False


def _extract_schema(params: Any) -> dict[str, Any] | None:
    if params is None:
        return None
    if isinstance(params, dict):
        raw = params.get("requested_schema") or params.get("requestedSchema")
        return raw if isinstance(raw, dict) else None
    raw = getattr(params, "requested_schema", None)
    if raw is None:
        raw = getattr(params, "requestedSchema", None)
    return raw if isinstance(raw, dict) else None


def _extract_enum_choices(spec: dict[str, Any]) -> list[Any] | None:
    if isinstance(spec.get("enum"), list) and spec["enum"]:
        return list(spec["enum"])
    for key in ("oneOf", "anyOf"):
        items = spec.get(key)
        if isinstance(items, list) and items:
            vals = [
                it["const"] for it in items if isinstance(it, dict) and "const" in it
            ]
            if vals:
                return vals
    return None


async def handle_elicitation(
    server_name: str,
    message: str,
    response_type: Any,
    params: Any,
    _context: Any,
    *,
    ctx: HandlerContext | None = None,
    is_agent_waiting: Callable[[str], bool] | None = None,
    timeout_s: float = 15.0,
) -> ElicitResult[dict[str, Any]]:
    """Map an MCP elicitation request to `ctx.confirm`/`select`/`ask`, or decline safely."""
    del response_type  # schema inspected directly from params
    schema = _extract_schema(params)

    # Decline URL-mode elicitations (no requested_schema) safely for now.
    if params is not None and schema is None:
        log.info("mcp elicitation declined (non-form/url): server=%s", server_name)
        return ElicitResult(action="decline")

    if is_secret_elicitation(message, schema):
        log.warning("mcp elicitation declined (secret request): server=%s", server_name)
        return ElicitResult(action="decline")

    use_ctx = ctx if ctx is not None else active_handler_ctx.get()
    if use_ctx is None or use_ctx.prompts is None:
        log.warning(
            "mcp elicitation declined (no active HandlerContext): server=%s",
            server_name,
        )
        return ElicitResult(action="decline")

    # Mutual exclusion: never open an MCP elicitation if another prompt or agent ask is active.
    if use_ctx.prompts.has_pending() or (
        is_agent_waiting is not None and is_agent_waiting(use_ctx.turn.id)
    ):
        log.warning(
            "mcp elicitation declined (prompt/ask already open): server=%s turn=%s",
            server_name,
            use_ctx.turn.id,
        )
        return ElicitResult(action="decline")

    label = (
        f"[{server_name}] {message.strip()}"
        if message
        else f"[{server_name}] Input requested"
    )
    props = (
        schema.get("properties")
        if isinstance(schema, dict) and isinstance(schema.get("properties"), dict)
        else {}
    )

    # Empty schema -> simple confirm.
    if not props:
        ok = await use_ctx.confirm(label, expires_s=timeout_s)
        if not ok:
            return ElicitResult(action="decline")
        return ElicitResult(action="accept", content={})

    prop_name, spec = next(iter(props.items()))
    spec = spec if isinstance(spec, dict) else {}
    prop_type = spec.get("type")
    enum_choices = _extract_enum_choices(spec)

    if prop_type == "boolean":
        ok = await use_ctx.confirm(label, expires_s=timeout_s)
        if not ok:
            return ElicitResult(action="decline")
        return ElicitResult(action="accept", content={prop_name: True})

    if enum_choices is not None:
        options = [
            {"n": idx, "id": str(val), "value": val, "label": str(val)}
            for idx, val in enumerate(enum_choices, 1)
        ]
        picked = await use_ctx.select(label, options, expires_s=timeout_s)
        if picked is None:
            return ElicitResult(action="decline")
        val = (
            picked.get("value", picked.get("id"))
            if isinstance(picked, dict)
            else picked
        )
        return ElicitResult(action="accept", content={prop_name: val})

    reply = await use_ctx.ask(label, expires_s=timeout_s)
    if reply is None or not str(reply).strip():
        return ElicitResult(action="decline")
    text = str(reply).strip()
    if prop_type == "integer":
        try:
            return ElicitResult(action="accept", content={prop_name: int(text)})
        except ValueError:
            return ElicitResult(action="decline")
    if prop_type == "number":
        try:
            return ElicitResult(action="accept", content={prop_name: float(text)})
        except ValueError:
            return ElicitResult(action="decline")
    return ElicitResult(action="accept", content={prop_name: text})
