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
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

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
        headers = server.get("headers") or None
        async with streamablehttp_client(url, headers=headers) as (read, write, _sid):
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
            parts.append(text if text is not None else str(item))
        content = "\n".join(parts)
        if result.isError:
            return {"ok": False, "content": content[:MAX_RESULT_CHARS], "error": content[:MAX_RESULT_CHARS] or "tool error"}
        return {"ok": True, "content": content[:MAX_RESULT_CHARS], "error": None}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "content": "", "error": str(exc)}
