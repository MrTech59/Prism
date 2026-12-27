"""MCP server registry + tool bridge.

Server configs are stored as JSON in the app_settings table under
"mcp_servers". Each entry:

    {
        "name": "filesystem",
        "transport": "stdio" | "http",
        "enabled": true,
        "command": "npx",          # stdio only
        "args": ["-y", "..."],     # stdio only
        "env": {"KEY": "val"},     # stdio only, optional (redacted from APIs)
        "url": "http://...",       # http only
        "headers": {"Authorization": "Bearer ..."},  # optional, redacted
        "allow_local_network": false,  # explicit admin opt-in for private/loopback
        "tool_permissions": {"tool_name": "read" | "write" | "blocked"}
    }

Security model:
- All configuration changes are admin-only (router).
- Ordinary users have no MCP access until an admin grants per-user,
  per-server read or write permission via ``mcp_permissions``.
- Tool-level access defaults to "write" unless the MCP tool declares
  ``readOnlyHint`` or the admin sets an explicit ``tool_permissions`` entry.
  A user with "read" access can only invoke tools classified "read".
- Credentials in env/headers/OAuth tokens are never returned by APIs and
  are redacted from errors/logs. Stdio servers get a minimal environment,
  not the Prism process environment.
- HTTP URLs are validated against SSRF/cloud-metadata/private-network
  destinations unless the server explicitly opted in for local networks.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from contextlib import asynccontextmanager
from typing import Any

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

from ..security import redact_exception, redact_text, validate_outbound_url
from ..settings_store import get_app_setting, set_app_setting

log = logging.getLogger(__name__)

SETTINGS_KEY = "mcp_servers"
PERMISSIONS_KEY = "mcp_permissions"
CALL_TIMEOUT = 60.0
LIST_TIMEOUT = 20.0
MAX_RESULT_CHARS = 8000
NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
TOOL_ACCESS = ("read", "write", "blocked")
_ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "TMPDIR", "TMP", "TEMP",
    "SystemRoot", "SYSTEMROOT", "PATHEXT", "ComSpec", "USERPROFILE",
    "APPDATA", "LOCALAPPDATA",
)
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

def load_servers() -> list[dict]:
    raw = get_app_setting(SETTINGS_KEY)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    for s in data:
        if not isinstance(s, dict):
            continue
        entry = dict(s)
        # Legacy rows saved before allow_local_network existed keep their
        # previously configured destinations until an admin re-saves them.
        if "allow_local_network" not in entry:
            entry["_legacy_local_allowed"] = True
        out.append(entry)
    return out


def save_servers(servers: list[dict]) -> None:
    clean = []
    for s in servers:
        item = {k: v for k, v in s.items() if not k.startswith("_")}
        clean.append(item)
    set_app_setting(SETTINGS_KEY, json.dumps(clean))


def _allow_private(server: dict) -> bool:
    if "allow_local_network" in server:
        return bool(server.get("allow_local_network"))
    return bool(server.get("_legacy_local_allowed"))


def validate_server_config(server: dict) -> None:
    """Validate an MCP server config; raises ValueError."""
    if not isinstance(server, dict):
        raise ValueError("Invalid server configuration")
    name = str(server.get("name") or "")
    if not NAME_RE.fullmatch(name):
        raise ValueError("Name must be 1-64 chars: letters, digits, _ or -")
    transport = server.get("transport")
    if transport not in ("stdio", "http"):
        raise ValueError("transport must be 'stdio' or 'http'")
    tool_perms = server.get("tool_permissions") or {}
    if not isinstance(tool_perms, dict):
        raise ValueError("tool_permissions must be an object")
    if len(tool_perms) > 200:
        raise ValueError("Too many tool permission entries")
    for tool, access in tool_perms.items():
        if not isinstance(tool, str) or not tool or len(tool) > 200:
            raise ValueError("Invalid tool permission key")
        if access not in TOOL_ACCESS:
            raise ValueError("Tool permission must be 'read', 'write' or 'blocked'")
    if transport == "http":
        url = server.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("http transport requires 'url'")
        validate_outbound_url(url.strip(), allow_private=_allow_private(server))
        headers = server.get("headers") or {}
        if not isinstance(headers, dict) or len(headers) > 100:
            raise ValueError("headers must be an object with at most 100 entries")
        for k, v in headers.items():
            if not isinstance(k, str) or not _HEADER_NAME_RE.fullmatch(k):
                raise ValueError("Invalid header name")
            if not isinstance(v, str) or "\r" in v or "\n" in v:
                raise ValueError("Invalid header value")
    else:
        command = server.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("stdio transport requires 'command'")
        if "\x00" in command or "\n" in command or "\r" in command:
            raise ValueError("Invalid command")
        args = server.get("args") or []
        if (not isinstance(args, list) or len(args) > 100
                or any(not isinstance(a, str) for a in args)):
            raise ValueError("args must be a list of at most 100 strings")
        env = server.get("env") or {}
        if not isinstance(env, dict) or len(env) > 100:
            raise ValueError("env must be an object with at most 100 entries")
        for k, v in env.items():
            if not isinstance(k, str) or not _ENV_NAME_RE.fullmatch(k):
                raise ValueError("Invalid env variable name")
            if not isinstance(v, str) or "\x00" in v:
                raise ValueError("Invalid env value")


def upsert_server(server: dict) -> None:
    candidate = {k: v for k, v in server.items() if not k.startswith("_")}
    candidate.setdefault("allow_local_network", False)
    validate_server_config(candidate)
    servers = [s for s in load_servers() if s.get("name") != candidate["name"]]
    servers.append(candidate)
    save_servers(servers)


def delete_server(name: str) -> bool:
    servers = load_servers()
    kept = [s for s in servers if s.get("name") != name]
    if len(kept) == len(servers):
        return False
    save_servers(kept)
    clear_oauth(name)
    # remove per-user grants referencing the deleted server
    perms = load_permissions()
    changed = False
    for uid, grants in perms.items():
        if name in grants:
            grants.pop(name, None)
            changed = True
    if changed:
        save_permissions(perms)
    return True


def enabled_servers() -> list[dict]:
    return [s for s in load_servers() if s.get("enabled", True)]


def public_server_view(server: dict) -> dict:
    """Return a server config with all credential material removed."""
    out = {k: v for k, v in server.items() if not k.startswith("_")}
    env = out.pop("env", None) or {}
    headers = out.pop("headers", None) or {}
    out["has_env"] = bool(env)
    out["env_keys"] = sorted(str(k) for k in env.keys())
    out["has_headers"] = bool(headers)
    out["header_names"] = sorted(str(k) for k in headers.keys())
    return out


def list_servers_public() -> list[dict]:
    return [public_server_view(s) for s in load_servers()]


# ---------------------------------------------------------------------------
# Per-user permissions + tool access policy
# ---------------------------------------------------------------------------

def load_permissions() -> dict[str, dict[str, str]]:
    raw = get_app_setting(PERMISSIONS_KEY)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for uid, grants in data.items():
        if not isinstance(grants, dict):
            continue
        clean = {str(s): a for s, a in grants.items() if a in ("read", "write")}
        if clean:
            out[str(uid)] = clean
    return out


def save_permissions(perms: dict[str, dict[str, str]]) -> None:
    set_app_setting(PERMISSIONS_KEY, json.dumps(perms))


def get_user_permissions(user_id: int) -> dict[str, str]:
    return dict(load_permissions().get(str(user_id), {}))


def set_user_permissions(user_id: int, grants: dict[str, str]) -> dict[str, str]:
    """Admin-only operation (enforced by router): replace a user's grants."""
    server_names = {s.get("name") for s in load_servers()}
    clean: dict[str, str] = {}
    for server_name, access in (grants or {}).items():
        if access in ("none", "", None):
            continue
        if access not in ("read", "write"):
            raise ValueError("access must be 'read', 'write' or 'none'")
        if server_name not in server_names:
            raise ValueError(f"Unknown MCP server: {server_name}")
        clean[server_name] = access
    perms = load_permissions()
    if clean:
        perms[str(user_id)] = clean
    else:
        perms.pop(str(user_id), None)
    save_permissions(perms)
    return clean


def server_access_for_user(user: dict | None, server_name: str) -> str | None:
    if not user or not user.get("role"):
        return None
    if user.get("role") == "admin":
        return "write"
    uid = user.get("id")
    if uid is None:
        return None
    return get_user_permissions(int(uid)).get(server_name)


def _annotation_is_read_only(tool) -> bool:
    try:
        ann = getattr(tool, "annotations", None)
        if ann is None:
            return False
        ro = getattr(ann, "readOnlyHint", None)
        if ro is None and isinstance(ann, dict):
            ro = ann.get("readOnlyHint")
        return ro is True
    except Exception:  # noqa: BLE001
        return False


def tool_required_access(server: dict, tool_name: str, tool=None) -> str:
    explicit = (server.get("tool_permissions") or {}).get(tool_name)
    if explicit in TOOL_ACCESS:
        return explicit
    if tool is not None and _annotation_is_read_only(tool):
        return "read"
    # Conservative default: anything not explicitly/annotations read-only is write.
    return "write"


def _tool_allowed(server: dict, tool_name: str, user: dict, tool=None) -> tuple[bool, str]:
    grant = server_access_for_user(user, server.get("name", ""))
    if grant is None:
        return False, "MCP server is not permitted for this user"
    required = tool_required_access(server, tool_name, tool)
    if required == "blocked":
        return False, "This MCP tool is blocked by administrator policy"
    if grant == "write":
        return True, "write"
    if required == "read":
        return True, "read"
    return False, "Administrator approval (write access) is required for this tool"


# ---------------------------------------------------------------------------
# Secret handling
# ---------------------------------------------------------------------------

def _oauth_secrets(name: str) -> list[str]:
    vals: list[str] = []
    try:
        for key in (f"mcp_oauth_{name}", f"mcp_oauth_{name}__pending"):
            raw = get_app_setting(key)
            if raw:
                data = json.loads(raw)
                for field in ("access_token", "refresh_token", "client_secret", "verifier"):
                    v = data.get(field)
                    if isinstance(v, str) and v:
                        vals.append(v)
    except Exception:  # noqa: BLE001
        pass
    return vals


def _secrets_for(server: dict) -> list[str]:
    vals: list[str] = []
    vals.extend(str(v) for v in (server.get("env") or {}).values() if v)
    vals.extend(str(v) for v in (server.get("headers") or {}).values() if v)
    vals.extend(_oauth_secrets(str(server.get("name", ""))))
    try:
        url = server.get("url") or ""
        pw = urllib.parse.urlsplit(url).password
        if pw:
            vals.append(pw)
    except Exception:  # noqa: BLE001
        pass
    return [v for v in vals if v]


def _safe_error(exc: BaseException, server: dict | None = None,
                fallback: str = "MCP operation failed") -> str:
    secrets_list = _secrets_for(server) if server else []
    return redact_exception(exc, secrets_list, fallback=fallback)


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------

def _minimal_stdio_env(server: dict) -> dict[str, str]:
    env = {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}
    env.update({str(k): str(v) for k, v in (server.get("env") or {}).items()})
    return env


@asynccontextmanager
async def _connect(server: dict):
    """Yield a connected ClientSession for one MCP server."""
    validate_server_config(server)
    if server.get("transport") == "http":
        url = server.get("url", "")
        validate_outbound_url(url, allow_private=_allow_private(server))
        headers = dict(server.get("headers") or {})
        token = await oauth_access_token(server["name"])
        if token:
            headers["Authorization"] = f"Bearer {token}"
        async with streamablehttp_client(url, headers=headers or None) as (read, write, _sid):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout=LIST_TIMEOUT)
                yield session
    else:
        env = _minimal_stdio_env(server)
        params = StdioServerParameters(
            command=server.get("command", ""),
            args=list(server.get("args") or []),
            env=env,
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout=LIST_TIMEOUT)
                yield session


def _tool_to_openai(server: dict, tool, user: dict | None = None) -> dict | None:
    name = f"{server['name']}__{tool.name}"
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": tool.description or "",
            "parameters": tool.inputSchema or {"type": "object", "properties": {}},
        },
    }


async def openai_tools(user: dict | None = None) -> list[dict]:
    """OpenAI-format tool defs for servers/tools this user may invoke."""
    if not user or not user.get("role"):
        return []
    tools: list[dict] = []
    for server in enabled_servers():
        grant = server_access_for_user(user, server.get("name", ""))
        if grant is None:
            continue
        try:
            async with _connect(server) as session:
                result = await asyncio.wait_for(session.list_tools(), timeout=LIST_TIMEOUT)
            for t in result.tools:
                required = tool_required_access(server, t.name, t)
                if required == "blocked":
                    continue
                if grant == "read" and required != "read":
                    continue
                tools.append(_tool_to_openai(server, t, user))
        except Exception as exc:  # noqa: BLE001
            log.warning("MCP server %r tool listing failed: %s",
                        server.get("name"), _safe_error(exc, server))
    return tools


async def list_tools_live() -> list[dict]:
    """Full tool listing for the admin settings UI (secrets never included)."""
    out = []
    for server in load_servers():
        entry = {"server": server.get("name"), "enabled": server.get("enabled", True),
                 "tools": [], "error": None}
        if not entry["enabled"]:
            out.append(entry)
            continue
        try:
            async with _connect(server) as session:
                result = await asyncio.wait_for(session.list_tools(), timeout=LIST_TIMEOUT)
            entry["tools"] = [
                {"name": t.name, "description": t.description or "",
                 "inputSchema": t.inputSchema or {},
                 "access": tool_required_access(server, t.name, t)}
                for t in result.tools
            ]
        except Exception as exc:  # noqa: BLE001
            msg = _safe_error(exc, server)
            log.warning("MCP server %r tool listing failed: %s", server.get("name"), msg)
            entry["error"] = msg
        out.append(entry)
    return out


def _split_tool_name(full: str) -> tuple[str, str]:
    """'server__tool' -> (server, tool). No ambiguous fallback."""
    if not isinstance(full, str) or "__" not in full or len(full) > 300:
        return "", ""
    server, tool = full.split("__", 1)
    return server.strip(), tool.strip()


async def _check_tool_access_in_session(server: dict, session, tool_name: str,
                                        user: dict) -> tuple[bool, str]:
    try:
        result = await asyncio.wait_for(session.list_tools(), timeout=LIST_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        return False, _safe_error(exc, server, "Could not verify tool permissions")
    tool = next((t for t in result.tools if t.name == tool_name), None)
    if tool is None:
        return False, "Unknown MCP tool"
    ok, detail = _tool_allowed(server, tool_name, user, tool)
    return ok, detail


async def call_tool(full_name: str, arguments: dict[str, Any],
                    user: dict | None = None) -> dict:
    """Execute a tool call. Returns {ok, content, error[, code]}."""
    server_name, tool_name = _split_tool_name(full_name)
    if not server_name or not tool_name:
        return {"ok": False, "content": "", "error": "Invalid MCP tool name",
                "code": "forbidden"}
    server = next((s for s in load_servers() if s.get("name") == server_name), None)
    if server is None:
        return {"ok": False, "content": "", "error": f"Unknown MCP server: {server_name}",
                "code": "unknown_server"}
    if not server.get("enabled", True):
        return {"ok": False, "content": "", "error": "MCP server is disabled",
                "code": "disabled"}
    if not isinstance(arguments, dict):
        return {"ok": False, "content": "", "error": "Tool arguments must be an object"}

    # --- authorization (server-side, before any connection) ---
    if not user or not user.get("role"):
        return {"ok": False, "content": "", "error": "Authentication required",
                "code": "forbidden"}
    grant = server_access_for_user(user, server_name)
    if grant is None:
        return {"ok": False, "content": "", "error": "MCP server is not permitted for this user",
                "code": "forbidden"}
    explicit = (server.get("tool_permissions") or {}).get(tool_name)
    if explicit == "blocked":
        return {"ok": False, "content": "", "error": "This MCP tool is blocked by administrator policy",
                "code": "forbidden"}
    if grant == "read" and explicit != "read":
        # Must inspect tool annotations inside the session before allowing.
        pass

    try:
        async with _connect(server) as session:
            if grant == "read":
                ok, detail = await _check_tool_access_in_session(server, session, tool_name, user)
                if not ok:
                    return {"ok": False, "content": "", "error": detail, "code": "forbidden"}
            result = await asyncio.wait_for(
                session.call_tool(tool_name, arguments or {}), timeout=CALL_TIMEOUT
            )
        parts = []
        for item in result.content or []:
            text = getattr(item, "text", None)
            if text is not None:
                parts.append(text)
            elif getattr(item, "type", None) == "image":
                parts.append(f"[image: {getattr(item, 'mimeType', 'image')}]")
            else:
                parts.append(str(item))
        content = "\n".join(parts)
        if result.isError:
            msg = redact_text(content[:MAX_RESULT_CHARS], _secrets_for(server)) or "tool error"
            return {"ok": False, "content": msg, "error": msg}
        return {"ok": True, "content": content[:MAX_RESULT_CHARS], "error": None}
    except ValueError as exc:
        return {"ok": False, "content": "", "error": _safe_error(exc, server)}
    except Exception as exc:  # noqa: BLE001
        msg = _safe_error(exc, server)
        log.warning("MCP tool %s call failed: %s", full_name, msg)
        return {"ok": False, "content": "", "error": msg}


# ---------- OAuth 2.1 (auth code + PKCE, with DCR) ----------
#
# Used for MCP servers that act as OAuth protected resources. Tokens are
# stored in app_settings per server, never returned by APIs and redacted
# from logs/errors. Discovery/token endpoints are SSRF-validated.

OAUTH_KEY_PREFIX = "mcp_oauth_"
OAUTH_TIMEOUT = 30.0
OAUTH_PENDING_TTL = 600.0  # seconds


def _oauth_store_key(name: str) -> str:
    return f"{OAUTH_KEY_PREFIX}{name}"


def _pending_key(name: str) -> str:
    return f"{OAUTH_KEY_PREFIX}{name}__pending"


def load_oauth(name: str) -> dict | None:
    raw = get_app_setting(_oauth_store_key(name))
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def save_oauth(name: str, data: dict) -> None:
    set_app_setting(_oauth_store_key(name), json.dumps(data))


def clear_oauth(name: str) -> None:
    set_app_setting(_oauth_store_key(name), "")
    set_app_setting(_pending_key(name), "")


def oauth_status(name: str) -> dict:
    data = load_oauth(name)
    if not data:
        return {"connected": False}
    return {
        "connected": True,
        "expires_at": data.get("expires_at"),
        "client_id": data.get("client_id"),
    }


async def _safe_http_request(client: httpx.AsyncClient, method: str, url: str,
                             allow_private: bool, **kwargs) -> httpx.Response:
    """Validate URL (and any redirects) against SSRF before each request."""
    current = url
    for _ in range(4):
        validate_outbound_url(current, allow_private=allow_private)
        resp = await client.request(method, current, follow_redirects=False, **kwargs)
        if resp.status_code in (301, 302, 303, 307, 308) and method.upper() in ("GET", "HEAD"):
            location = resp.headers.get("location")
            if location:
                current = urllib.parse.urljoin(current, location)
                continue
        return resp
    raise RuntimeError("Too many redirects")


def _validate_oidc_endpoints(oidc: dict, allow_private: bool) -> None:
    if not isinstance(oidc, dict):
        raise RuntimeError("Invalid OAuth metadata")
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        value = oidc.get(key)
        if value:
            validate_outbound_url(str(value), allow_private=allow_private)
    required = ("authorization_endpoint", "token_endpoint")
    if any(not oidc.get(k) for k in required):
        raise RuntimeError("Authorization server metadata is incomplete")


async def _discover_authorization_server(mcp_url: str, allow_private: bool = False) -> tuple[str, dict]:
    """Return (issuer, openid-config dict) for the MCP server's auth server."""
    validate_outbound_url(mcp_url, allow_private=allow_private)
    parsed = urllib.parse.urlparse(mcp_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    async with httpx.AsyncClient(timeout=OAUTH_TIMEOUT, follow_redirects=False) as client:
        for path in (
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-protected-resource",
        ):
            try:
                resp = await _safe_http_request(client, "GET", origin + path, allow_private)
                if resp.status_code == 200:
                    meta = resp.json()
                    servers = meta.get("authorization_servers") or []
                    if servers:
                        issuer = str(servers[0]).rstrip("/")
                        validate_outbound_url(issuer, allow_private=allow_private)
                        oidc_resp = await _safe_http_request(
                            client, "GET", issuer + "/.well-known/openid-configuration",
                            allow_private,
                        )
                        oidc_resp.raise_for_status()
                        oidc = oidc_resp.json()
                        _validate_oidc_endpoints(oidc, allow_private)
                        return issuer, oidc
            except Exception:  # noqa: BLE001 - try the next well-known path
                continue
        raise RuntimeError(
            "No OAuth authorization server found — server may not require auth"
        )


async def _register_client(
    client: httpx.AsyncClient, oidc: dict, redirect_uri: str, allow_private: bool = False
) -> tuple[str, str | None]:
    """Dynamic client registration (RFC 7591). Returns (client_id, secret?)."""
    reg_ep = str(oidc.get("registration_endpoint") or "")
    if not reg_ep:
        raise RuntimeError("AS does not support dynamic client registration")
    validate_outbound_url(reg_ep, allow_private=allow_private)
    resp = await _safe_http_request(
        client, "POST", reg_ep, allow_private,
        json={
            "client_name": "Prism",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"DCR failed with HTTP {resp.status_code}")
    data = resp.json()
    if not data.get("client_id"):
        raise RuntimeError("DCR returned no client_id")
    return str(data["client_id"]), data.get("client_secret")


async def oauth_begin(server: dict, prism_origin: str) -> str:
    """Start the auth-code+PKCE flow. Returns the URL to open in a browser."""
    validate_server_config(server)
    name = server["name"]
    mcp_url = server["url"]
    allow_private = _allow_private(server)
    redirect_uri = prism_origin.rstrip("/") + "/mcp/oauth/callback"

    issuer, oidc = await _discover_authorization_server(mcp_url, allow_private)
    auth_ep = str(oidc["authorization_endpoint"])
    token_ep = str(oidc["token_endpoint"])
    validate_outbound_url(auth_ep, allow_private=allow_private)
    validate_outbound_url(token_ep, allow_private=allow_private)

    stored = load_oauth(name) or {}
    client_id = stored.get("client_id")
    client_secret = stored.get("client_secret")

    async with httpx.AsyncClient(timeout=OAUTH_TIMEOUT, follow_redirects=False) as client:
        if not client_id:
            client_id, client_secret = await _register_client(client, oidc, redirect_uri, allow_private)

    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    state = secrets.token_urlsafe(24)

    set_app_setting(
        _pending_key(name),
        json.dumps({
            "state": state,
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "token_endpoint": token_ep,
            "client_id": client_id,
            "client_secret": client_secret,
            "resource": mcp_url,
            "created_at": time.time(),
        }),
    )

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": "openid profile offline_access",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": mcp_url,
    }
    return auth_ep + "?" + urllib.parse.urlencode(params)


async def oauth_complete(server_name: str, code: str, state: str) -> bool:
    """Exchange the auth code for tokens. Returns True on success."""
    raw = get_app_setting(_pending_key(server_name))
    if not raw:
        raise RuntimeError("No pending OAuth flow for this server")
    try:
        pending = json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError("No pending OAuth flow for this server") from None
    if time.time() - float(pending.get("created_at") or 0) > OAUTH_PENDING_TTL:
        set_app_setting(_pending_key(server_name), "")
        raise RuntimeError("OAuth flow expired — start again")
    expected_state = str(pending.get("state") or "")
    if not expected_state or not hmac.compare_digest(str(state or ""), expected_state):
        raise RuntimeError("OAuth state mismatch")

    server = next((s for s in load_servers() if s.get("name") == server_name), None)
    if not server:
        raise RuntimeError("MCP server no longer exists")
    allow_private = _allow_private(server)
    token_endpoint = pending["token_endpoint"]
    validate_outbound_url(token_endpoint, allow_private=allow_private)

    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": pending["redirect_uri"],
        "client_id": pending["client_id"],
        "code_verifier": pending["verifier"],
    }
    if pending.get("resource"):
        data["resource"] = pending["resource"]
    if pending.get("client_secret"):
        data["client_secret"] = pending["client_secret"]

    async with httpx.AsyncClient(timeout=OAUTH_TIMEOUT, follow_redirects=False) as client:
        resp = await _safe_http_request(client, "POST", token_endpoint, allow_private, data=data)
        if resp.status_code != 200:
            raise RuntimeError(f"Token exchange failed with HTTP {resp.status_code}")
        try:
            tok = resp.json()
        except Exception:  # noqa: BLE001
            raise RuntimeError("Token exchange returned invalid JSON") from None

    if not tok.get("access_token"):
        raise RuntimeError("Token exchange returned no access token")
    save_oauth(server_name, {
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token"),
        "expires_at": time.time() + int(tok.get("expires_in", 300)),
        "client_id": pending["client_id"],
        "client_secret": pending.get("client_secret"),
        "token_endpoint": pending["token_endpoint"],
    })
    set_app_setting(_pending_key(server_name), "")
    return True


async def oauth_access_token(server_name: str) -> str | None:
    """Return a valid access token, refreshing if needed."""
    data = load_oauth(server_name)
    if not data:
        return None
    if data.get("expires_at", 0) > time.time() + 30:
        return data.get("access_token")
    refresh = data.get("refresh_token")
    if not refresh:
        return None
    server = next((s for s in load_servers() if s.get("name") == server_name), None)
    if not server:
        return None
    allow_private = _allow_private(server)
    token_endpoint = str(data.get("token_endpoint") or "")
    try:
        validate_outbound_url(token_endpoint, allow_private=allow_private)
        async with httpx.AsyncClient(timeout=OAUTH_TIMEOUT, follow_redirects=False) as client:
            resp = await _safe_http_request(
                client, "POST", token_endpoint, allow_private,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                    "client_id": data["client_id"],
                    **({"client_secret": data["client_secret"]} if data.get("client_secret") else {}),
                },
            )
        if resp.status_code != 200:
            log.warning("OAuth refresh failed for %s: HTTP %s", server_name, resp.status_code)
            return None
        tok = resp.json()
        if not tok.get("access_token"):
            return None
        data["access_token"] = tok["access_token"]
        if tok.get("refresh_token"):
            data["refresh_token"] = tok["refresh_token"]
        data["expires_at"] = time.time() + int(tok.get("expires_in", 300))
        save_oauth(server_name, data)
        return data["access_token"]
    except Exception as exc:  # noqa: BLE001
        log.warning("OAuth refresh error for %s: %s", server_name, _safe_error(exc, server))
        return None
