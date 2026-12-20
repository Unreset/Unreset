"""Read-only Local Shell MCP probes with bounded, sanitized results."""
import json
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def response(url, headers=None, message=None):
    data = json.dumps(message).encode() if message is not None else None
    request = Request(url, headers=headers or {}, data=data)
    handlers = [NoRedirect]
    if urlsplit(url).hostname == "127.0.0.1":
        handlers.append(ProxyHandler({}))
    with build_opener(*handlers).open(request, timeout=4) as reply:
        if reply.status in (202, 204):
            return None, reply.headers
        if reply.headers.get_content_type() == "text/event-stream":
            for _ in range(24):
                line = reply.readline(262144)
                if not line or len(line) == 262144:
                    break
                if line.startswith(b"data:"):
                    value = json.loads(line[5:])
                    if isinstance(value, dict) and "id" in value:
                        return value, reply.headers
            raise ValueError("missing RPC reply")
        return json.loads(reply.read(262144)), reply.headers


def local_check(port):
    origin = f"http://127.0.0.1:{port}"
    try:
        result, _ = response(origin + "/healthz")
    except (OSError, ValueError):
        return False
    if result != {"ok": True}:
        return False
    try:
        response(origin + "/mcp", {"Content-Type": "application/json",
                                   "Accept": "application/json, text/event-stream"},
                 {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    except HTTPError as error:
        return error.code == 401 and "Bearer" in error.headers.get("WWW-Authenticate", "")
    except (OSError, ValueError):
        return False
    return False


def public_check(origin):
    endpoint = origin + "/mcp"
    try:
        response(endpoint)
    except HTTPError as error:
        if error.code not in (401, 405):
            return "fault", "unchecked"
    except (OSError, ValueError):
        return "fault", "unchecked"
    try:
        resource, _ = response(origin + "/.well-known/oauth-protected-resource/mcp")
        server, _ = response(origin + "/.well-known/oauth-authorization-server")
        found = resource.get("resource") in (origin, origin + "/", endpoint)
        found &= origin in resource.get("authorization_servers", []) and server.get("issuer") == origin
        return "healthy", "healthy" if found else "fault"
    except (OSError, ValueError, TypeError, AttributeError):
        return "healthy", "fault"


def authorized_check(url, token_path, *, worker=None):
    with Path(token_path).open(encoding="utf-8") as handle:
        token = handle.read(8193).strip()
    if not re.fullmatch(r"[A-Za-z0-9._~+/=\-]{1,8192}", token):
        raise ValueError("Invalid bearer token file")
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}

    def rpc(method, params=None, ident=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if ident is not None:
            message["id"] = ident
        reply, framing = response(url, headers, message)
        if ident is None:
            return None, framing
        if reply["id"] != ident or reply["result"].get("isError"):
            raise ValueError("Read-only MCP probe failed")
        return reply["result"], framing

    initial, framing = rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                          "clientInfo": {"name": "memory-core-health", "version": "1"}}, 1)
    headers["MCP-Protocol-Version"] = initial["protocolVersion"]
    if session := framing.get("Mcp-Session-Id"):
        headers["Mcp-Session-Id"] = session
    rpc("notifications/initialized")
    rpc("tools/call", {"name": "skill_list", "arguments": {}}, 2)
    try:
        catalogue, _ = rpc("tools/list", {}, 3)
        if not any(tool.get("name") == "remote_list" for tool in catalogue["tools"]):
            return "healthy", "unavailable" if worker else "disabled"
        result, _ = rpc("tools/call", {"name": "remote_list", "arguments": {}}, 4)
        structured = result.get("structuredContent", {})
        found = structured.get("data", structured)["machines"]
        if not isinstance(found, list) or any(row.get("status") not in ("online", "offline") for row in found):
            raise ValueError("Invalid worker status list")
        if not worker:
            if not found:
                return "healthy", "unregistered"
            online = sum(row["status"] == "online" for row in found)
            return "healthy", "healthy" if online == len(found) else "degraded" if online else "offline"
        if not any(item.get("name") == worker and item.get("status") == "online" for item in found):
            return "healthy", "offline"
        rpc("tools/call", {"name": "file_list", "arguments": {"path": ".", "machine": worker, "max_entries": 1}}, 5)
        return "healthy", "healthy"
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "healthy", "read_failed"
