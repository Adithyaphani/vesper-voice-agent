# ADR 0007: MCP Typed Arguments (`url` and `path`)

- **Status:** Accepted
- **Date:** 2026-12-22
- **Context:** Phase 3 Guide v2.0.7 (§3.1–3.4, §4.1), Design v2.0.7 (Typed arguments M11)

---

## Context

Phase 2 forbids any `agent_visible=True` Python handler from accepting raw paths, URLs, commands, or addresses — Python handlers accept opaque entity IDs instead. Generic MCP tools (such as web fetchers or browser automation tools) legitimately need URL or filesystem path arguments, so they require a generic, config-driven validation route enforced inside `Dispatcher.call()`.

---

## Decision

1. **Explicit typed-argument declarations in `mcp.toml`:**
   - Each `[servers.<name>.tools.<tool>]` rule may declare `args = { <param> = "url" | "path" }`, optional `domains = [...]` (for `url` args), and optional `roots = [...]` (extra allowed roots for `path` args).
   - At registration (`src/vesper/mcp/sync.py`), any MCP tool whose JSON Schema contains a url-like property (`url|uri|href|link|endpoint|address` or `format: uri`) or path-like property (`path|file|filename|dir|directory|folder|cwd` or `format: uri-reference`) that is **not** declared in `rule.args` is registered **hidden** (`agent_visible=False`, reason `undeclared_sensitive_arg`).
2. **Dispatcher-side validation (`src/vesper/handlers/validators.py`):**
   - **`url`:** Enforces `https` (or `http` only when explicitly enabled), no credentials, no IP literals or numeric/hex hosts, no `localhost` or internal suffixes (`.local`, `.internal`, `.localhost`, `.lan`, `.home.arpa`), valid IDNA ASCII host, ports `80`/`443`, optional exact or wildcard (`*.example.com`, subdomain-only) `domains` allowlist, and timed DNS resolution checking that every returned IP is public.
   - **`path`:** Reuses Phase 2 `resolve_allowed()` (`realpath` containment inside `files.allowed_roots + rule.roots`, `deny_paths`, and `deny_names`), requiring the target to exist for `read_only` tools.
   - **Model-safe refusals:** Refusals return a generic error (`"that address is not allowed"` / `"that path is not allowed"`) without exposing internal details.
3. **One confirmation per call (merged first-visit + risk/untrusted):**
   - The first visit to a host in a session requires explicit user confirmation (`ctx.confirm`), even for an allowlisted domain; subsequent visits to that host in the same session do not re-prompt.
   - When a call needs both a first-visit domain confirmation and a risk (`destructive`) or `saw_untrusted` confirmation, `Dispatcher` merges them into a **single** prompt naming both the host and the action; a single `"yes"` approves the call and marks the host visited for the session.

---

## Explicit Security Limitation (DNS Rebinding & Redirects)

- **DNS can change between validation and connection, and a browser or HTTP client follows redirects.**
- **This validator does NOT claim to block DNS rebinding.**
- The **`domains` allowlist** is the strong control and must remain set on every `browser`-profile server (and any server accessing external URLs).
