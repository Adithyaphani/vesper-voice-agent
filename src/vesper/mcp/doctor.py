"""`vesperctl mcp doctor` checks for `mcp.toml` configuration and runtime hygiene.

Checks flagged:
    - Bare or missing commands (e.g. bare `"npx"` instead of an absolute path)
    - Unpinned `npx` / `uvx` packages
    - Configured static loopback port already in use
    - Servers bound to `0.0.0.0` (non-loopback)
    - Missing `keyring:` secret entries
    - Total unreviewed tool count above `tool_budget`
"""

from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from ..secrets import get_secret
from .config import McpConfig

_NPM_PINNED_RE = re.compile(r"^(@[^/]+/)?[^@]+@.+$")
_PYPI_PINNED_RE = re.compile(r"^[A-Za-z0-9._-]+==.+$")


@dataclass(frozen=True)
class DoctorIssue:
    """Single finding emitted by `run_doctor()`."""

    level: str  # "error" | "warn"
    server: str
    code: str
    message: str


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _is_unpinned_npx(args: list[str]) -> str | None:
    for arg in args:
        if arg.startswith("-"):
            continue
        if not _NPM_PINNED_RE.match(arg):
            return arg
        return None
    return None


def _is_unpinned_uvx(args: list[str]) -> str | None:
    for arg in args:
        if arg.startswith("-"):
            continue
        if not _PYPI_PINNED_RE.match(arg):
            return arg
        return None
    return None


def run_doctor(
    cfg: McpConfig,
    *,
    tool_budget: int = 58,
    visible_by_profile: dict[str, int] | None = None,
    unreviewed_counts: dict[str, int] | None = None,
) -> list[DoctorIssue]:
    """Inspect `cfg` and return all detected configuration/runtime issues."""
    issues: list[DoctorIssue] = []
    unreviewed_total = 0

    for name, srv in cfg.servers.items():
        if not srv.enabled:
            continue
        if srv.command:
            p = Path(srv.command)
            if not p.is_absolute():
                issues.append(
                    DoctorIssue(
                        "error",
                        name,
                        "bare_command",
                        f"command {srv.command!r} is not an absolute path",
                    )
                )
            elif not (p.exists() and os.access(p, os.X_OK)):
                issues.append(
                    DoctorIssue(
                        "error",
                        name,
                        "missing_command",
                        f"command {srv.command!r} does not exist or is not executable",
                    )
                )
            base = p.name
            if base == "npx":
                pkg = _is_unpinned_npx(srv.args)
                if pkg is not None:
                    issues.append(
                        DoctorIssue(
                            "warn",
                            name,
                            "unpinned_package",
                            f"npx package {pkg!r} is not pinned to a version",
                        )
                    )
            elif base == "uvx":
                pkg = _is_unpinned_uvx(srv.args)
                if pkg is not None:
                    issues.append(
                        DoctorIssue(
                            "warn",
                            name,
                            "unpinned_package",
                            f"uvx package {pkg!r} is not pinned with ==",
                        )
                    )
        if any(a == "0.0.0.0" for a in srv.args) or (
            srv.url and urlparse(srv.url).hostname == "0.0.0.0"
        ):
            issues.append(
                DoctorIssue(
                    "error",
                    name,
                    "binds_all_interfaces",
                    "server binds 0.0.0.0; use 127.0.0.1 only",
                )
            )
        if (
            srv.transport == "http"
            and srv.launch == "child"
            and isinstance(srv.port, int)
            and _port_in_use(srv.port)
        ):
            issues.append(
                DoctorIssue(
                    "warn",
                    name,
                    "port_in_use",
                    f"configured port {srv.port} is already in use",
                )
            )
        for env_key, env_val in srv.env.items():
            if env_val.startswith("keyring:"):
                ref = env_val.removeprefix("keyring:").strip()
                secret_name = ref.split("/", 1)[1] if "/" in ref else ref
                try:
                    get_secret(secret_name)
                except RuntimeError:
                    issues.append(
                        DoctorIssue(
                            "error",
                            name,
                            "missing_secret",
                            f"keyring secret for {env_key} ({secret_name!r}) is missing",
                        )
                    )
        for pattern, rule in srv.tools.items():
            rule_profiles = rule.profiles if rule.profiles is not None else srv.profiles
            if (
                "browser" in rule_profiles
                and any(kind == "url" for kind in rule.args.values())
                and not rule.domains
            ):
                issues.append(
                    DoctorIssue(
                        "error",
                        name,
                        "browser_missing_domains",
                        f"browser-profile tool rule {pattern!r} declares a url argument "
                        "without a domains allowlist (ADR 0007); matching tools stay hidden",
                    )
                )
        if unreviewed_counts:
            unreviewed_total += int(unreviewed_counts.get(name, 0))

    if visible_by_profile:
        for prof, total in sorted(visible_by_profile.items()):
            if total > tool_budget:
                issues.append(
                    DoctorIssue(
                        "warn",
                        f"profile:{prof}",
                        "profile_over_budget",
                        f"profile {prof!r} has {total} visible tools, exceeding tool_budget={tool_budget}",
                    )
                )
    if unreviewed_counts and unreviewed_total > tool_budget:
        issues.append(
            DoctorIssue(
                "warn",
                "*",
                "unreviewed_over_budget",
                f"{unreviewed_total} unreviewed MCP tools exceed tool_budget={tool_budget}",
            )
        )
    return issues
