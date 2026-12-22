"""Validated `mcp.toml` configuration model, loader, secret resolver, and safe writer.

Layer:
    MCP Host / Configuration. Loaded from `~/.config/vesper/mcp.toml` using
    strict Pydantic models (`extra="forbid"`).

Invariants:
    - Unknown keys raise `ValidationError` rather than being ignored.
    - `command` (when set) must be an absolute path.
    - `browser` profile cannot share a server with `core` or `background`.
    - `background` is rejected if any tool rule is not `read_only` and `safe`.
    - `env` values prefixed with `keyring:` are resolved only at launch and
      never logged.
    - `save_mcp_config()` uses `tomlkit` to preserve comments and refuses to
      write if the file hash differs from `expected_hash`.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Literal

import tomlkit
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..config import VALID_PROFILES
from ..secrets import get_secret

DEFAULT_MCP_CONFIG_PATH = Path("~/.config/vesper/mcp.toml")
ArgKind = Literal["url", "path"]
RiskLevel = Literal["safe", "reversible", "destructive", "privileged"]
ToolsDefault = Literal["hidden", "confirm", "hints"]


class ToolRule(BaseModel):
    """Per-tool (or glob) policy override inside `[servers.<name>.tools]`."""

    model_config = ConfigDict(extra="forbid")

    risk: RiskLevel = "destructive"
    read_only: bool = False
    visible: bool = True
    profiles: list[str] | None = None
    untrusted_output: bool = True
    model_name: str | None = None
    args: dict[str, ArgKind] = Field(default_factory=dict)
    domains: list[str] = Field(default_factory=list)
    roots: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _read_only_is_safe(self) -> ToolRule:
        if self.read_only and self.risk in ("reversible", "destructive", "privileged"):
            raise ValueError(
                "a read_only tool cannot be reversible, destructive or privileged"
            )
        return self


class ServerConfig(BaseModel):
    """Single MCP server entry under `[servers.<name>]`."""

    model_config = ConfigDict(extra="forbid")

    transport: Literal["stdio", "http"]
    launch: Literal["child", "systemd", "none"] = "child"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    port: int | Literal["auto"] | None = None
    ready_timeout_s: float = 30.0
    call_timeout_s: float | None = None
    lifetime: Literal["daemon", "turn", "call"] = "daemon"
    idle_close_s: float | None = None
    max_concurrency: int = 1
    start: Literal["lazy", "eager"] = "lazy"
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    auth: dict[str, Any] | None = None
    profiles: list[str] = Field(default_factory=lambda: ["core"])
    where: str | None = None
    tools_default: ToolsDefault | None = None
    enabled: bool = True
    tools: dict[str, ToolRule] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_server(self) -> ServerConfig:
        if self.command is not None and not Path(self.command).is_absolute():
            raise ValueError(f"command must be an absolute path, got {self.command!r}")
        if self.max_concurrency < 1:
            raise ValueError(
                f"max_concurrency must be >= 1, got {self.max_concurrency}"
            )
        profs = set(self.profiles)
        unknown = profs - set(VALID_PROFILES)
        if unknown:
            raise ValueError(
                f"unknown profile(s) {sorted(unknown)}; expected subset of {VALID_PROFILES}"
            )
        if "browser" in profs and (
            "core" in profs or "workspace" in profs or "background" in profs
        ):
            raise ValueError(
                "browser-profile servers cannot also list 'core', 'workspace', or 'background'"
            )
        if "background" in profs:
            for tname, rule in self.tools.items():
                if not (rule.read_only and rule.risk == "safe"):
                    raise ValueError(
                        f"background server cannot include tool {tname!r} "
                        f"with read_only={rule.read_only}, risk={rule.risk!r}"
                    )
        return self


class McpDefaults(BaseModel):
    """Global defaults under `[defaults]` in `mcp.toml`."""

    model_config = ConfigDict(extra="forbid")

    tools_default: ToolsDefault = "confirm"
    call_timeout_s: float = 20.0


class McpConfig(BaseModel):
    """Top-level validated `mcp.toml` configuration."""

    model_config = ConfigDict(extra="forbid")

    defaults: McpDefaults = Field(default_factory=McpDefaults)
    servers: dict[str, ServerConfig] = Field(default_factory=dict)

    def enabled_servers(self) -> dict[str, ServerConfig]:
        """Return enabled servers in config order."""
        return {name: srv for name, srv in self.servers.items() if srv.enabled}

    def effective_tools_default(self, name: str) -> ToolsDefault:
        """Return the effective `tools_default` policy for server `name`."""
        srv = self.servers[name]
        return srv.tools_default or self.defaults.tools_default

    def effective_call_timeout_s(self, name: str) -> float:
        """Return the effective per-call timeout in seconds for server `name`."""
        srv = self.servers[name]
        return (
            srv.call_timeout_s
            if srv.call_timeout_s is not None
            else self.defaults.call_timeout_s
        )

    def tool_rule_for(self, server: str, tool_name: str) -> ToolRule | None:
        """Return the matching `ToolRule` (exact match first, then glob), or `None`."""
        srv = self.servers[server]
        if tool_name in srv.tools:
            return srv.tools[tool_name]
        for pattern, rule in srv.tools.items():
            if any(ch in pattern for ch in "*?[") and fnmatch.fnmatchcase(
                tool_name, pattern
            ):
                return rule
        return None

    def servers_with_lifetime(self, lifetime: str) -> list[str]:
        """Return names of servers whose `lifetime` matches `lifetime`."""
        return [name for name, srv in self.servers.items() if srv.lifetime == lifetime]


def sha256_bytes(data: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of `data`."""
    return hashlib.sha256(data).hexdigest()


def load_mcp_config(path: Path | None = None) -> tuple[McpConfig, str]:
    """Load and validate `mcp.toml`, returning `(config, sha256_hex)`.

    Returns `(McpConfig(), "")` when the file does not exist yet.
    """
    target = (path or DEFAULT_MCP_CONFIG_PATH).expanduser()
    if not target.exists():
        return McpConfig(), ""
    raw_bytes = target.read_bytes()
    data = tomllib.loads(raw_bytes.decode("utf-8"))
    return McpConfig(**data), sha256_bytes(raw_bytes)


def save_mcp_config(path: Path, doc: tomlkit.TOMLDocument, expected_hash: str) -> str:
    """Atomically write `doc` to `path`, refusing if on-disk hash changed.

    Raises:
        RuntimeError: If `path` changed on disk since `expected_hash` was read.
    """
    target = path.expanduser()
    current_hash = sha256_bytes(target.read_bytes()) if target.exists() else ""
    if current_hash != expected_hash:
        raise RuntimeError(
            f"refusing to write {target}: file hash changed on disk "
            f"(expected {expected_hash[:12] or 'missing'}, got {current_hash[:12] or 'missing'})"
        )
    rendered = tomlkit.dumps(doc).encode("utf-8")
    # Validate before replacing the file on disk.
    McpConfig(**tomllib.loads(rendered.decode("utf-8")))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mcp-", suffix=".toml", dir=target.parent)
    try:
        os.write(fd, rendered)
        os.close(fd)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return sha256_bytes(rendered)


def resolve_env(env: dict[str, str]) -> dict[str, str]:
    """Resolve `keyring:<service>/<name>` values at launch without logging secrets."""
    resolved: dict[str, str] = {}
    for key, val in env.items():
        if val.startswith("keyring:"):
            ref = val.removeprefix("keyring:").strip()
            secret_name = ref.split("/", 1)[1] if "/" in ref else ref
            resolved[key] = get_secret(secret_name)
        else:
            resolved[key] = val
    return resolved


def mask_env(env: dict[str, str]) -> dict[str, str]:
    """Return a copy of `env` safe for logging (`keyring:` references masked)."""
    return {
        k: ("keyring:***" if v.startswith("keyring:") else v) for k, v in env.items()
    }
