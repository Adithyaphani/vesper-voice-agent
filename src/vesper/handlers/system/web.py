"""Web URL, search, and site-alias handlers with strict URL safety (Phase 2 Guide §5.3)."""

import ipaddress
import re
from urllib.parse import quote_plus, urlparse

from pydantic import BaseModel, Field

from ...backends.base import Backends
from ...config import Config
from ...index.store import EntityStore
from ..ctx import HandlerContext
from ..registry import Handler, Registry
from ..result import Result

_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_HOST_RE = re.compile(r"^[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$")


def validate_safe_url(raw: str) -> str:
    """Validate and normalize a public http(s) URL; reject localhost, IPs, private ranges, and non-http schemes."""
    s = raw.strip()
    if not s:
        raise ValueError("URL is empty")
    if _SCHEME_RE.match(s):
        parsed = urlparse(s)
        if parsed.scheme.lower() not in ("http", "https"):
            raise ValueError(f"scheme {parsed.scheme!r} is not allowed")
        url = s
    else:
        url = f"https://{s}"
        parsed = urlparse(url)

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("missing host")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("local addresses are not allowed")

    # Reject any raw IPv4 or IPv6 address literal (loopback, private, link-local, or public).
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("IP addresses are not allowed")

    if not _HOST_RE.match(host):
        raise ValueError(f"invalid host {host!r}")
    return url


class OpenUrlArgs(BaseModel):
    url: str


class WebSearchArgs(BaseModel):
    query: str = Field(description="Search query text.")


class OpenSiteArgs(BaseModel):
    name: str = Field(description="Configured site alias or bookmark name.")


def register_web_handlers(
    registry: Registry, backends: Backends, store: EntityStore, cfg: Config
) -> None:
    async def web_open_url(ctx: HandlerContext, url: str) -> Result:
        """Open a validated public http(s) URL in the default browser (router-only)."""
        assert backends.apps is not None
        try:
            safe_url = validate_safe_url(url)
        except ValueError as exc:
            return Result.error_(f"Refused unsafe URL: {exc}.")
        await backends.apps.open_url(safe_url)
        host = urlparse(safe_url).hostname or safe_url
        return Result(ok=True, summary=f"Opened {host}.", data={"url": safe_url})

    async def web_search(ctx: HandlerContext, query: str) -> Result:
        """Search the web using the configured search engine."""
        assert backends.apps is not None
        q = query.strip()
        if not q:
            return Result.error_("What should I search for?")
        url = cfg.desktop.search_url.format(q=quote_plus(q))
        try:
            safe_url = validate_safe_url(url)
        except ValueError as exc:
            return Result.error_(f"Invalid search URL configured: {exc}.")
        await backends.apps.open_url(safe_url)
        return Result(ok=True, summary=f"Searched for {q}.", data={"url": safe_url})

    async def web_open_site(ctx: HandlerContext, name: str) -> Result:
        """Open a site from configured aliases or browser bookmarks."""
        assert backends.apps is not None
        key = name.strip().lower()
        aliases = {k.lower(): v for k, v in cfg.aliases.sites.items()}
        raw_url = aliases.get(key)
        label = name.strip()
        if raw_url is None:
            hits = await store.search("bookmark", name, limit=1)
            if hits and hits[0].score >= 85.0:
                raw_url = hits[0].entity.extra.get("url")
                label = hits[0].entity.name
        if not raw_url:
            return Result.error_(f"I don't know a site named {name!r}.")
        try:
            safe_url = validate_safe_url(raw_url)
        except ValueError as exc:
            return Result.error_(f"Refused unsafe URL: {exc}.")
        await backends.apps.open_url(safe_url)
        return Result(ok=True, summary=f"Opened {label}.", data={"url": safe_url})

    # Router-only (`agent_visible=False`): the LLM must never write raw addresses.
    registry.register(
        Handler(
            id="web.open_url",
            risk="safe",
            read_only=False,
            agent_visible=False,
            args_model=OpenUrlArgs,
            needs=("apps",),
            run=web_open_url,
        )
    )
    registry.register(
        Handler(
            id="web.search",
            risk="safe",
            read_only=False,
            agent_visible=True,
            args_model=WebSearchArgs,
            needs=("apps",),
            run=web_search,
        )
    )
    registry.register(
        Handler(
            id="web.open_site",
            risk="safe",
            read_only=False,
            agent_visible=True,
            args_model=OpenSiteArgs,
            needs=("apps",),
            run=web_open_site,
        )
    )
