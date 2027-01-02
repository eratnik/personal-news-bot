import json
import logging
import re
import secrets
from pathlib import Path

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.datastructures import Headers
from starlette.responses import Response

import diagnostics as pi
import control


class StrictMCP(FastMCP):
    def __init__(self, *args, **kwargs):
        self.allowed = set()
        self.fields = {}
        super().__init__(*args, **kwargs)

    async def call_tool(self, name, arguments):
        fields = self.fields.get(name, {})
        if (name not in self.allowed and name not in self.fields or
                set(arguments) != set(fields) or
                any(type(arguments[k]) is not t for k, t in fields.items())):
            pi.LOG.warning("tool denied")
            raise ValueError("Unknown tool or unexpected arguments")
        return await super().call_tool(name, arguments)


def register(server, prefix, checks, runner):
    def make_tool(check):
        async def diagnose() -> dict:
            return await runner(check)
        return diagnose

    for check, description in checks.items():
        server.allowed.add(prefix + "_" + check)
        server.add_tool(make_tool(check), name=prefix + "_" + check,
                        description=description,
                        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))


def create_app(token, mode="read", root=control.DATA):
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
        raise ValueError("Configure a random URL-safe token (43–128 characters)")
    server = StrictMCP("Home Infra", host="0.0.0.0", stateless_http=True, json_response=True)
    register(server, "libreelec", {
        "system": "LibreELEC version, uptime and load",
        "memory": "Available RAM and swap in kB",
        "temperature": "Thermal zone 0 in millidegrees Celsius",
        "storage": "Space on /storage in KiB",
        "kodi": "Kodi service state and restart count",
        "kodi_errors": "Keyword counts in last 500 Kodi log lines, no raw logs",
    }, pi.run)
    control.attach(server, mode, root)
    app = server.streamable_http_app()
    expected = b"Bearer " + token.encode()

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            auth = headers.getlist("authorization")
            if len(auth) != 1 or not secrets.compare_digest(auth[0].encode("latin1"), expected):
                pi.LOG.warning("auth denied")
                return await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            if "origin" in headers or scope["query_string"]:
                return await Response(status_code=403)(scope, receive, send)
            if scope["method"] != "POST" or scope["path"] != "/mcp":
                return await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
            length = headers.get("content-length", "")
            if not re.fullmatch("[0-9]{1,5}", length) or int(length) > 16384 or "transfer-encoding" in headers:
                return await Response(status_code=413)(scope, receive, send)
        await app(scope, receive, send)
    return guarded


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(message)s")
    pi.LOG.setLevel(logging.INFO)
    options = json.loads(Path("/data/options.json").read_text())
    application = create_app(options.get("token"), options.get("mode", "read"))
    control.startup(options)
    uvicorn.run(application, host="0.0.0.0", port=8765, access_log=False,
                proxy_headers=False, ws="none", limit_concurrency=16)
