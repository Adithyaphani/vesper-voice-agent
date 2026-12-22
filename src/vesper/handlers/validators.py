"""Shared URL and path validators for typed handler arguments (Phase 3 Step 3).

Layer:
    Handlers / Security Validators. Called by `Dispatcher.call()` for every
    argument declared as `"url"` or `"path"` in `Handler.typed_args`.

Boundaries:
    - Pure validation helpers; never opens HTTP connections or mutates files.
    - DNS can change between validation and connection, and browsers follow
      redirects; `domains` allowlists are the strong control, not DNS checks.

References:
    - Phase 3 Guide v2.0.7 (§3.2, §3.3), Design v2.0.7 (Typed arguments M11).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ..files.safety import PathDenied, resolve_allowed


class ArgRefused(Exception):
    """Raised when a typed `"url"` or `"path"` argument violates policy."""


@dataclass(frozen=True)
class UrlPolicy:
    """Validation policy for a `"url"` typed argument."""

    allow_http: bool = False
    ports: tuple[int, ...] = (80, 443)
    domains: tuple[str, ...] = ()  # empty = any public host
    blocked_suffixes: tuple[str, ...] = (
        ".local",
        ".internal",
        ".localhost",
        ".lan",
        ".home.arpa",
    )


def _domain_match(host: str, pattern: str) -> bool:
    """Match `'*.example.com'` to subdomains only (not apex) and `'example.com'` exactly."""
    host = host.lower().rstrip(".")
    pattern = pattern.lower().rstrip(".")
    if pattern.startswith("*."):
        base = pattern[2:]
        return host.endswith("." + base) and len(host) > len(base) + 1
    return host == pattern


def _is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not (
        ip.is_multicast
        or ip.is_reserved
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_private
    )


def validate_url(
    value: str,
    policy: UrlPolicy,
    resolve: Callable[[str], Sequence[str]] | None = None,
) -> str:
    """Return a normalized URL or raise `ArgRefused`.

    Args:
        value: Raw URL string from the caller.
        policy: `UrlPolicy` specifying scheme, ports, and optional domain allowlist.
        resolve: Optional `resolve(host) -> Sequence[str]` returning IP strings
            (injectable in offline tests).
    """
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or any(c in value for c in "\r\n\t\x00 ")
    ):
        raise ArgRefused("not a plain URL")
    u = urlsplit(value)
    scheme = u.scheme.lower()
    if scheme not in ("https", "http") or (scheme == "http" and not policy.allow_http):
        raise ArgRefused("scheme not allowed")
    if u.username is not None or u.password is not None or "@" in (u.netloc or ""):
        raise ArgRefused("credentials in URL")
    host = (u.hostname or "").rstrip(".").lower()
    if not host:
        raise ArgRefused("no host")
    try:
        ipaddress.ip_address(host)
        raise ArgRefused("IP address not allowed")
    except ValueError:
        pass
    if host.replace(".", "").isdigit() or host.startswith("0x"):
        raise ArgRefused("numeric host not allowed")
    if (
        host == "localhost"
        or "." not in host
        or any(host.endswith(s) for s in policy.blocked_suffixes)
    ):
        raise ArgRefused("internal name")
    try:
        host_idna = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ArgRefused("bad host name") from exc
    port = u.port or (443 if scheme == "https" else 80)
    if port not in policy.ports:
        raise ArgRefused("port not allowed")
    if policy.domains and not any(_domain_match(host_idna, p) for p in policy.domains):
        raise ArgRefused("domain not allowed")
    if resolve is not None:
        addrs = list(resolve(host_idna))
        if not addrs:
            raise ArgRefused("does not resolve")
        for a in addrs:
            try:
                ip = ipaddress.ip_address(a)
            except ValueError as exc:
                raise ArgRefused("bad resolved address") from exc
            if not _is_public(ip):
                raise ArgRefused("resolves to a non-public address")
    netloc = host_idna + (f":{u.port}" if u.port else "")
    return u._replace(scheme=scheme, netloc=netloc).geturl()


def extract_url_host(normalized_url: str) -> str:
    """Return the normalized lowercase ASCII host of a validated URL."""
    return (urlsplit(normalized_url).hostname or "").rstrip(".").lower()


async def resolve_host_async(host: str, *, timeout_s: float = 2.0) -> list[str]:
    """Resolve `host` to IP address strings via `loop.getaddrinfo` with a timeout."""
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(timeout_s):
            infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (TimeoutError, OSError) as exc:
        raise ArgRefused("does not resolve") from exc
    addrs: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and sockaddr[0] not in addrs:
            addrs.append(str(sockaddr[0]))
    if not addrs:
        raise ArgRefused("does not resolve")
    return addrs


def validate_path(
    value: str,
    roots: Sequence[str | Path],
    deny_paths: Sequence[str | Path],
    deny_names: Sequence[str],
    *,
    must_exist: bool = False,
) -> Path:
    """Validate a `"path"` typed argument via `resolve_allowed`, raising `ArgRefused`."""
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ArgRefused("invalid path")
    try:
        real = resolve_allowed(value, roots, deny_paths, deny_names)
    except PathDenied as exc:
        raise ArgRefused(str(exc)) from exc
    if must_exist and not real.exists():
        raise ArgRefused("path does not exist")
    return real
