"""MCP server registry + tool bridge.

Server configs are stored as JSON in the app_settings table under
"mcp_servers". Each entry:

    {
        "name": "filesystem",
        "transport": "stdio" | "http",
        "enabled": true,
        "command": "npx",          # stdio only
        "args": ["-y", "..."],     # stdio only
        "env": {"KEY": "val"},     # stdio only, optional
        "url": "http://...",       # http only
    }

Connections are opened per chat request (stdio servers are spawned on
demand and shut down when the request finishes).
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import time
import urllib.parse
from contextlib import asynccontextmanager
from typing import Any

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

from ..settings_store import get_app_setting, set_app_setting

log = logging.getLogger(__name__)

SETTINGS_KEY = "mcp_servers"
CALL_TIMEOUT = 60.0
LIST_TIMEOUT = 20.0
MAX_RESULT_CHARS = 8000


def load_servers() -> list[dict]:
    raw = get_app_setting(SETTINGS_KEY)
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def save_servers(servers: list[dict]) -> None:
    set_app_setting(SETTINGS_KEY, json.dumps(servers))


def upsert_server(server: dict) -> None:
    servers = load_servers()
    servers = [s for s in servers if s.get("name") != server["name"]]
    servers.append(server)
    save_servers(servers)


def delete_server(name: str) -> bool:
    servers = load_servers()
    kept = [s for s in servers if s.get("name") != name]
    if len(kept) == len(servers):
        return False
    save_servers(kept)
    return True


def enabled_servers() -> list[dict]:
    return [s for s in load_servers() if s.get("enabled", True)]


@asynccontextmanager
async def _connect(server: dict):
    """Yield a connected ClientSession for one MCP server."""
    if server.get("transport") == "http":
        url = server.get("url", "")
        headers = dict(server.get("headers") or {})
        token = await oauth_access_token(server["name"])
        if token:
            headers["Authorization"] = f"Bearer {token}"
        async with streamablehttp_client(url, headers=headers or None) as (read, write, _sid):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout=LIST_TIMEOUT)
                yield session
    else:
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (server.get("env") or {}).items()})
        params = StdioServerParameters(
            command=server.get("command", ""),
            args=list(server.get("args") or []),
            env=env if (server.get("env") or env) else None,
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout=LIST_TIMEOUT)
                yield session


def _tool_to_openai(server_name: str, tool) -> dict:
    return {
        "type": "function",
        "function": {
            "name": f"{server_name}__{tool.name}",
            "description": tool.description or "",
            "parameters": tool.inputSchema or {"type": "object", "properties": {}},
        },
    }


async def openai_tools() -> list[dict]:
    """OpenAI-format tool defs for every enabled server. Errors are logged
    and skipped so one bad server doesn't break chat."""
    tools: list[dict] = []
    for server in enabled_servers():
        try:
            async with _connect(server) as session:
                result = await asyncio.wait_for(session.list_tools(), timeout=LIST_TIMEOUT)
            for t in result.tools:
                tools.append(_tool_to_openai(server["name"], t))
        except Exception as exc:  # noqa: BLE001
            log.warning("MCP server %r tool listing failed: %s", server.get("name"), exc)
    return tools


async def list_tools_live() -> list[dict]:
    """Full tool listing for the settings UI."""
    out = []
    for server in load_servers():
        entry = {"server": server.get("name"), "enabled": server.get("enabled", True), "tools": [], "error": None}
        if not entry["enabled"]:
            out.append(entry)
            continue
        try:
            async with _connect(server) as session:
                result = await asyncio.wait_for(session.list_tools(), timeout=LIST_TIMEOUT)
            entry["tools"] = [
                {"name": t.name, "description": t.description or "", "inputSchema": t.inputSchema or {}}
                for t in result.tools
            ]
        except Exception as exc:  # noqa: BLE001
            entry["error"] = str(exc)
        out.append(entry)
    return out


def _split_tool_name(full: str) -> tuple[str, str]:
    """'server__tool' -> (server, tool). Falls back to first server."""
    if "__" in full:
        server, tool = full.split("__", 1)
        return server, tool
    servers = enabled_servers()
    return (servers[0]["name"] if servers else ""), full


async def call_tool(full_name: str, arguments: dict[str, Any]) -> dict:
    """Execute a tool call. Returns {ok, content, error}."""
    server_name, tool_name = _split_tool_name(full_name)
    server = next((s for s in load_servers() if s.get("name") == server_name), None)
    if server is None:
        return {"ok": False, "content": "", "error": f"Unknown MCP server: {server_name}"}
    try:
        async with _connect(server) as session:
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
            return {"ok": False, "content": content[:MAX_RESULT_CHARS], "error": content[:MAX_RESULT_CHARS] or "tool error"}
        return {"ok": True, "content": content[:MAX_RESULT_CHARS], "error": None}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "content": "", "error": str(exc)}


# ---------- OAuth 2.1 (auth code + PKCE, with DCR) ----------
#
# Used for MCP servers that act as OAuth protected resources (e.g.
# picoclaw-browser behind Keycloak). Flow:
#   1. GET /.well-known/oauth-protected-resource -> authorization server
#   2. GET {as}/.well-known/openid-configuration -> endpoints
#   3. POST registration_endpoint (DCR) -> client_id  (stored per server)
#   4. Browser -> authorization_endpoint (PKCE) -> /mcp/oauth/callback
#   5. Token exchange -> tokens stored in app_settings
#   6. MCP calls send Authorization: Bearer <access_token>, refreshed
#      automatically via the refresh token.

OAUTH_KEY_PREFIX = "mcp_oauth_"
OAUTH_TIMEOUT = 30.0


def _oauth_store_key(name: str) -> str:
    return f"{OAUTH_KEY_PREFIX}{name}"


def _pending_key(name: str) -> str:
    return f"{OAUTH_KEY_PREFIX}{name}__pending"


def load_oauth(name: str) -> dict | None:
    raw = get_app_setting(_oauth_store_key(name))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def save_oauth(name: str, data: dict) -> None:
    set_app_setting(_oauth_store_key(name), json.dumps(data))


def clear_oauth(name: str) -> None:
    set_app_setting(_oauth_store_key(name), "")


def oauth_status(name: str) -> dict:
    data = load_oauth(name)
    if not data:
        return {"connected": False}
    return {
        "connected": True,
        "expires_at": data.get("expires_at"),
        "client_id": data.get("client_id"),
    }


async def _discover_authorization_server(mcp_url: str) -> tuple[str, dict]:
    """Return (issuer, openid-config dict) for the MCP server's auth server."""
    parsed = urllib.parse.urlparse(mcp_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    async with httpx.AsyncClient(timeout=OAUTH_TIMEOUT, follow_redirects=True) as client:
        # Protected-resource metadata (RFC 9728). Try resource-scoped path first.
        for path in (
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-protected-resource",
        ):
            try:
                resp = await client.get(origin + path)
                if resp.status_code == 200:
                    meta = resp.json()
                    servers = meta.get("authorization_servers") or []
                    if servers:
                        issuer = servers[0].rstrip("/")
                        oidc = await client.get(
                            issuer + "/.well-known/openid-configuration"
                        )
                        oidc.raise_for_status()
                        return issuer, oidc.json()
            except Exception:
                continue
        raise RuntimeError(
            "No OAuth authorization server found — server may not require auth"
        )


async def _register_client(
    client: httpx.AsyncClient, oidc: dict, redirect_uri: str
) -> tuple[str, str | None]:
    """Dynamic client registration (RFC 7591). Returns (client_id, secret?)."""
    reg_ep = oidc.get("registration_endpoint")
    if not reg_ep:
        raise RuntimeError("AS does not support dynamic client registration")
    resp = await client.post(
        reg_ep,
        json={
            "client_name": "Prism",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"DCR failed: {resp.status_code} {resp.text[:200]}")
    data = resp.json()
    return data["client_id"], data.get("client_secret")


async def oauth_begin(server: dict, prism_origin: str) -> str:
    """Start the auth-code+PKCE flow. Returns the URL to open in a browser."""
    name = server["name"]
    mcp_url = server["url"]
    redirect_uri = prism_origin.rstrip("/") + "/mcp/oauth/callback"

    issuer, oidc = await _discover_authorization_server(mcp_url)
    auth_ep = oidc["authorization_endpoint"]
    token_ep = oidc["token_endpoint"]

    stored = load_oauth(name) or {}
    client_id = stored.get("client_id")
    client_secret = stored.get("client_secret")

    async with httpx.AsyncClient(timeout=OAUTH_TIMEOUT, follow_redirects=True) as client:
        if not client_id:
            client_id, client_secret = await _register_client(client, oidc, redirect_uri)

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
    pending = json.loads(raw)
    if pending.get("state") != state:
        raise RuntimeError("OAuth state mismatch")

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

    async with httpx.AsyncClient(timeout=OAUTH_TIMEOUT) as client:
        resp = await client.post(pending["token_endpoint"], data=data)
        if resp.status_code != 200:
            raise RuntimeError(f"Token exchange failed: {resp.status_code} {resp.text[:200]}")
        tok = resp.json()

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
        return data["access_token"]
    refresh = data.get("refresh_token")
    if not refresh:
        return None
    try:
        async with httpx.AsyncClient(timeout=OAUTH_TIMEOUT) as client:
            resp = await client.post(
                data["token_endpoint"],
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                    "client_id": data["client_id"],
                    **({"client_secret": data["client_secret"]} if data.get("client_secret") else {}),
                },
            )
        if resp.status_code != 200:
            log.warning("OAuth refresh failed for %s: %s", server_name, resp.status_code)
            return None
        tok = resp.json()
        data["access_token"] = tok["access_token"]
        if tok.get("refresh_token"):
            data["refresh_token"] = tok["refresh_token"]
        data["expires_at"] = time.time() + int(tok.get("expires_in", 300))
        save_oauth(server_name, data)
        return data["access_token"]
    except Exception as exc:  # noqa: BLE001
        log.warning("OAuth refresh error for %s: %s", server_name, exc)
        return None
