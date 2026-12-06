import inspect
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_args, get_origin

from pydantic import BaseModel

from .result import Result

log = logging.getLogger(__name__)

VALID_RISKS = ("safe", "reversible", "destructive", "privileged")
MODEL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

_FORBIDDEN_AGENT_ARG_NAMES = frozenset(
    {
        "path",
        "paths",
        "filepath",
        "file_path",
        "dirpath",
        "dir_path",
        "folder_path",
        "src",
        "dst",
        "source_path",
        "dest_path",
        "target_path",
        "command",
        "cmd",
        "shell",
        "shell_command",
        "argv",
        "url",
        "uri",
        "address",
        "email",
        "email_address",
        "ip",
        "host",
        "hostname",
    }
)
_FORBIDDEN_AGENT_ARG_SUFFIXES = (
    "_path",
    "_paths",
    "_url",
    "_uri",
    "_address",
    "_cmd",
    "_command",
)


def _is_path_annotation(ann: Any) -> bool:
    if ann is None or ann is inspect.Parameter.empty:
        return False
    if isinstance(ann, type) and issubclass(ann, (Path, os.PathLike)):
        return True
    origin = get_origin(ann)
    if origin is not None:
        return any(_is_path_annotation(arg) for arg in get_args(ann))
    return False


def _is_forbidden_agent_arg(name: str, ann: Any) -> bool:
    low = name.lower()
    if low in _FORBIDDEN_AGENT_ARG_NAMES or low.endswith(_FORBIDDEN_AGENT_ARG_SUFFIXES):
        return True
    return _is_path_annotation(ann)


def _extract_handler_args(h: "Handler") -> list[tuple[str, Any]]:
    if h.args_model is not None:
        return [
            (name, field.annotation)
            for name, field in h.args_model.model_fields.items()
        ]
    sig = inspect.signature(h.run)
    params = list(sig.parameters.values())
    # First positional argument of run(ctx, **args) is ctx.
    if params and params[0].kind in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ):
        params = params[1:]
    return [
        (p.name, p.annotation)
        for p in params
        if p.kind
        not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    ]


@dataclass
class Handler:
    id: str  # "volume.up"; MCP later: "mcp.<server>.<tool>"
    risk: str  # safe | reversible | destructive | privileged
    run: Callable[..., Awaitable[Result]]  # run(ctx, **args)
    description: str = ""
    args_model: type[BaseModel] | None = None
    source: str = "python"  # python | mcp
    profiles: tuple[str, ...] = ("core",)
    read_only: bool = False  # changes nothing. NOT the same as safe
    untrusted_output: bool = False
    server: str | None = None
    tool_name: str | None = None
    undo: Callable[..., Awaitable[Result]] | None = None
    timeout_s: float = 5.0
    agent_visible: bool = True
    model_name: str | None = None  # tool name the model sees; default = id "." -> "_"
    describe: Callable[[dict[str, Any]], str | Awaitable[str]] | None = None
    needs: tuple[str, ...] = ()  # required desktop adapter names (Step 5)


class Registry:
    """Single source of truth for all handlers shared by the router and the agent."""

    def __init__(self) -> None:
        self._by_id: dict[str, Handler] = {}
        self._by_model_name: dict[str, Handler] = {}

    @staticmethod
    def model_name(h: Handler) -> str:
        return h.model_name or h.id.replace(".", "_")

    def register(self, h: Handler) -> Handler:
        if h.risk not in VALID_RISKS:
            raise ValueError(f"invalid risk {h.risk!r} for handler {h.id!r}")
        if h.read_only and h.risk != "safe":
            raise ValueError(
                f"handler {h.id!r} cannot be read_only=True with risk={h.risk!r}"
            )
        if h.id in self._by_id:
            raise ValueError(f"duplicate handler id {h.id!r}")

        mname = self.model_name(h)
        if not MODEL_NAME_RE.match(mname):
            raise ValueError(
                f"invalid model tool name {mname!r} for handler {h.id!r}; "
                "must match [a-zA-Z0-9_-]{1,64}"
            )
        if mname in self._by_model_name:
            other = self._by_model_name[mname].id
            raise ValueError(
                f"model tool name collision {mname!r} between {h.id!r} and {other!r}"
            )

        if h.agent_visible:
            for arg_name, ann in _extract_handler_args(h):
                if _is_forbidden_agent_arg(arg_name, ann):
                    raise ValueError(
                        f"agent_visible handler {h.id!r} may not accept path/command/address "
                        f"argument {arg_name!r}; set agent_visible=False or pass an entity ID"
                    )

        if not h.description:
            h.description = inspect.getdoc(h.run) or ""

        self._by_id[h.id] = h
        self._by_model_name[mname] = h
        return h

    def handler(self, id: str, risk: str, **kw: Any) -> Callable[[Any], Any]:
        """Decorator registering an async function `fn(ctx, **args) -> Result`."""

        def wrap(
            fn: Callable[..., Awaitable[Result]],
        ) -> Callable[..., Awaitable[Result]]:
            self.register(
                Handler(
                    id=id,
                    risk=risk,
                    run=fn,
                    description=kw.pop("description", inspect.getdoc(fn) or ""),
                    **kw,
                )
            )
            return fn

        return wrap

    def get(self, tool_id: str) -> Handler | None:
        return self._by_id.get(tool_id)

    def by_model_name(self, name: str) -> Handler | None:
        return self._by_model_name.get(name)

    def all(self) -> list[Handler]:
        return list(self._by_id.values())

    def for_profile(self, profile: str) -> list[Handler]:
        return [h for h in self._by_id.values() if profile in h.profiles]

    def agent_tools_for_profile(self, profile: str) -> list[Handler]:
        return [
            h for h in self._by_id.values() if profile in h.profiles and h.agent_visible
        ]

    def apply_backend(self, backends: Any) -> list[str]:
        """Replace handlers whose `needs` adapter is missing with a friendly stub and hide from agent."""
        missing_handlers: list[str] = []
        logged_caps: set[str] = set()

        async def _unsupported(_ctx: Any, **_args: Any) -> Result:
            return Result.error_("That isn't supported on this desktop yet.")

        for h in self._by_id.values():
            missing = [need for need in h.needs if not backends.has(need)]
            if not missing:
                continue
            h.run = _unsupported
            h.agent_visible = False
            missing_handlers.append(h.id)
            for cap in missing:
                if cap not in logged_caps:
                    logged_caps.add(cap)
                    log.warning(
                        "capability_missing: adapter %r unavailable on desktop %r",
                        cap,
                        getattr(backends, "desktop", None),
                        extra={
                            "data": {
                                "event": "capability_missing",
                                "adapter": cap,
                                "desktop": getattr(backends, "desktop", None),
                            }
                        },
                    )
        return missing_handlers
