"""The gateway's MCP server: an MCP server to the agents and an MCP client to each
downstream server. It holds no app logic: it authenticates, filters, forwards and logs."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx2
import mcp_types as types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .policy import Agent, Downstream, PolicyFile

log = logging.getLogger("gateway")

TOOLS_TTL_SECONDS = 60            # how long a downstream tool list is reused
RELOAD_CHECK_SECONDS = 1.0        # how often the policy file's mtime is checked
CALL_TIMEOUT_SECONDS = 300
MAX_REQUEST_BYTES = 8 * 1024 * 1024
UNSAFE_NAME = re.compile(r"[^A-Za-z0-9_]")


def bearer(headers) -> str | None:
    value = headers.get("authorization") or ""
    return value[7:].strip() if value.lower().startswith("bearer ") else None


def public_name(server: str, tool: str) -> str:
    """<server>_<tool>, letters, digits and underscores only; a tool that already
    starts with the prefix keeps its name (kb_search stays kb_search)."""
    name = UNSAFE_NAME.sub("_", tool)
    return name if name.startswith(f"{server}_") else f"{server}_{name}"


@dataclass
class ToolRoute:
    server: Downstream
    tool: types.Tool                # as the downstream server lists it


class Gateway:
    def __init__(self, policy_path: str, audit_path: str | None = None):
        self.policy_file = PolicyFile(policy_path)
        self.audit_path = audit_path
        self._checked = 0.0
        self._tools: dict[str, tuple[float, int, list[types.Tool]]] = {}   # server -> (time, policy version, tools)
        self._lock = asyncio.Lock()

    # ---- policy -------------------------------------------------------------
    def policy(self):
        now = time.monotonic()
        if now - self._checked >= RELOAD_CHECK_SECONDS:
            self._checked = now
            if self.policy_file.reload():
                self._tools.clear()
        return self.policy_file.policy

    def agent_for(self, headers) -> Agent | None:
        key = bearer(headers)
        return self.policy().agent_for_key(key) if key else None

    # ---- downstream ---------------------------------------------------------
    @contextlib.asynccontextmanager
    async def session(self, server: Downstream, employee: str | None = None):
        """One MCP session to a downstream server, with the gateway's own credential
        and, when given, the employee in the server's user header."""
        headers = {"Authorization": f"Bearer {server.credential}"}
        if employee and server.forward_user_header:
            headers[server.forward_user_header] = employee
        async with httpx2.AsyncClient(headers=headers, timeout=CALL_TIMEOUT_SECONDS) as http:
            async with streamable_http_client(server.url, http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as s:
                    await s.initialize()
                    yield s

    async def tools_of(self, server: Downstream) -> list[types.Tool]:
        version = self.policy_file.version
        hit = self._tools.get(server.name)
        if hit and hit[1] == version and time.monotonic() - hit[0] < TOOLS_TTL_SECONDS:
            return hit[2]
        async with self._lock:
            hit = self._tools.get(server.name)
            if hit and hit[1] == version and time.monotonic() - hit[0] < TOOLS_TTL_SECONDS:
                return hit[2]
            tools: list[types.Tool] = []
            async with self.session(server) as s:
                cursor = None
                while True:
                    page = await s.list_tools(params=types.PaginatedRequestParams(cursor=cursor) if cursor else None)
                    tools += page.tools
                    cursor = page.next_cursor
                    if not cursor:
                        break
            self._tools[server.name] = (time.monotonic(), version, tools)
            return tools

    async def routes(self) -> dict[str, ToolRoute]:
        """Every downstream tool under its gateway name, in a fixed order:
        servers as the policy file lists them, tools as each server lists them."""
        out: dict[str, ToolRoute] = {}
        for server in self.policy().servers.values():
            try:
                tools = await self.tools_of(server)
            except Exception:
                log.exception("cannot list tools of %s at %s; leaving them out", server.name, server.url)
                continue
            for t in tools:
                out.setdefault(public_name(server.name, t.name), ToolRoute(server, t))
        return out

    # ---- audit --------------------------------------------------------------
    def audit(self, **row) -> None:
        line = json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                           "kind": "gateway_call", **row}, ensure_ascii=False)
        print(line, file=sys.stdout, flush=True)
        if self.audit_path:
            with open(self.audit_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")


def build_server(gw: Gateway) -> Server:
    def who(ctx) -> tuple[Agent, str]:
        headers = ctx.request.headers if ctx.request is not None else {}
        agent = gw.agent_for(headers)
        if agent is None:              # the HTTP gate stops this first; kept for other transports
            raise MCPError(types.INVALID_REQUEST, "unauthorized")
        employee = (headers.get("x-kb-user") or "").strip()[:200]
        return agent, employee

    async def list_tools(ctx, params) -> types.ListToolsResult:
        agent, _ = who(ctx)
        tools = []
        for name, r in (await gw.routes()).items():
            if agent.allows(name):
                tools.append(r.tool.model_copy(update={"name": name}))
        # the list depends on who asks, so it must not be shared between callers
        return types.ListToolsResult(tools=tools, cache_scope="private")

    async def call_tool(ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
        agent, employee = who(ctx)
        name, args = params.name, params.arguments or {}
        started = time.monotonic()
        row = {"agent": agent.name, "employee": employee or None, "tool": name,
               "args_sha256": hashlib.sha256(json.dumps(args, sort_keys=True, ensure_ascii=False,
                                                        default=str).encode()).hexdigest()}
        routes = await gw.routes()
        route = routes.get(name)
        if route is None or not agent.allows(name):
            gw.audit(**row, decision="denied" if route else "unknown", outcome="error",
                     latency_ms=round((time.monotonic() - started) * 1000))
            # a tool the agent may not use answers exactly like a tool that does not exist
            raise MCPError(types.INVALID_PARAMS, f"Unknown tool: {name}")
        row["server"] = route.server.name
        try:
            async with gw.session(route.server, employee or f"agent:{agent.name}") as s:
                result = await s.call_tool(route.tool.name, args)
        except MCPError as e:
            gw.audit(**row, decision="allowed", outcome="protocol_error", error=e.error.message[:300],
                     latency_ms=round((time.monotonic() - started) * 1000))
            raise
        except Exception as e:
            log.exception("call to %s on %s failed", route.tool.name, route.server.name)
            gw.audit(**row, decision="allowed", outcome="unavailable", error=repr(e)[:300],
                     latency_ms=round((time.monotonic() - started) * 1000))
            return types.CallToolResult(content=[types.TextContent(
                type="text", text=f"server_unavailable: {route.server.name} did not answer; try again later")],
                is_error=True)
        gw.audit(**row, decision="allowed", outcome="tool_error" if result.is_error else "ok",
                 latency_ms=round((time.monotonic() - started) * 1000))
        return result

    return Server("company-mcp-gateway", version="0.1.0",
                  instructions="Company tools. Each tool is named <app>_<tool>; you see only the tools your "
                               "agent may use. Tools not marked read-only change data: ask the person first.",
                  on_list_tools=list_tools, on_call_tool=call_tool)


class AuthGate:
    """Answer HTTP 401 to a request without a known agent key, before the MCP layer."""

    def __init__(self, app, gw: Gateway):
        self.app, self.gw = app, gw

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/healthz":
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            if self.gw.agent_for(headers) is None:
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b'Bearer realm="mcp-gateway"')]})
                await send({"type": "http.response.body", "body": b'{"error": "unauthorized"}'})
                return
        await self.app(scope, receive, send)


def build_app(policy_path: str, audit_path: str | None = None, host: str = "0.0.0.0"):
    gw = Gateway(policy_path, audit_path)
    server = build_server(gw)

    async def healthz(request: Request):
        p = gw.policy()
        return JSONResponse({"ok": True, "servers": list(p.servers), "agents": len(p.agents),
                             "policy_version": gw.policy_file.version})

    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        max_request_body_size=MAX_REQUEST_BYTES,
        # Nginx terminates TLS in front of the gateway and checks the host
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host=host,
        custom_starlette_routes=[Route("/healthz", healthz, methods=["GET"])],
    )
    return AuthGate(app, gw)


def from_env():
    return (os.environ.get("GATEWAY_POLICY", "config/gateway/policy.yaml"),
            os.environ.get("GATEWAY_AUDIT_FILE") or None,
            os.environ.get("GATEWAY_HOST", "0.0.0.0"),
            int(os.environ.get("GATEWAY_PORT", "8090") or 8090))
