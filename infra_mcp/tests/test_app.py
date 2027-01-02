import asyncio
import sys
import secrets
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from starlette.testclient import TestClient

import diagnostics as pi
from app import create_app


def test_manifest():
    config = yaml.safe_load(open("config.yaml", encoding="utf8"))
    assert config["ports"] == {"8765/tcp": None}
    assert config["map"] == [{"type": "addon_config", "read_only": True}]
    assert not config.get("host_network") and not config.get("homeassistant_api")


@pytest.mark.parametrize("token", [None, "", "short", " " * 50])
def test_bad_token(token):
    with pytest.raises(ValueError):
        create_app(token)


def test_protocol(monkeypatch):
    runner = AsyncMock(return_value={"status": "ok", "output": "active"})
    monkeypatch.setattr(pi, "run", runner)
    token = secrets.token_urlsafe(32)
    with TestClient(create_app(token)) as client:
        assert client.post("/mcp").status_code == 401
        client.headers.update({"Authorization": "Bearer " + token,
                               "Accept": "application/json, text/event-stream"})
        assert client.post("/mcp", headers={"Origin": "https://example.org"}).status_code == 403
        assert client.post("/mcp", content=b"a"*16385).status_code == 413

        def rpc(method, **params):
            return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1,
                                             "method": method, "params": params}).json()
        assert "result" in rpc("initialize", protocolVersion="2025-06-18",
                               capabilities={}, clientInfo={"name": "test", "version": "1"})
        tools = rpc("tools/list")["result"]["tools"]
        assert {t["name"] for t in tools} == {"libreelec_" + k for k in pi.CHECKS}
        assert all(t["annotations"]["readOnlyHint"] for t in tools)
        for name in ("shell", "libreelec_kodi"):
            result = rpc("tools/call", name=name, arguments={"command": "reboot"})
            assert "error" in result or result["result"]["isError"]
        runner.assert_not_awaited()
        assert not rpc("tools/call", name="libreelec_kodi", arguments={})["result"]["isError"]
        runner.assert_awaited_once_with("kodi")


def test_fixed_target():
    with pytest.raises(KeyError):
        pi.argv("system; reboot")
    assert pi.argv("system")[-2] == "root@192.168.1.35"
    assert "-oStrictHostKeyChecking=yes" in pi.argv("system")


@pytest.mark.parametrize("code,status", [
    ("print(42)", "ok"), ("exit(1)", "ssh_or_command_failed"),
    ("print('x'*5000)", "output_limit"), ("import time;time.sleep(5)", "timeout")])
def test_process(monkeypatch, code, status):
    monkeypatch.setattr(pi, "argv", lambda check: [sys.executable, "-c", code])
    monkeypatch.setattr(pi, "TIMEOUT", 1)
    assert asyncio.run(pi.run("system"))["status"] == status

def test_guard():
    import shlex
    from pathlib import Path
    lines = Path("ssh-guard.sh").read_text().splitlines()
    assert lines[4:-2] == [
        "  " + shlex.quote(cmd) + ") exec /bin/sh -c " + shlex.quote(cmd) + " ;;"
        for cmd in pi.CHECKS.values()
    ]
    assert lines[-2:] == ["  *) exit 126 ;;", "esac"]
