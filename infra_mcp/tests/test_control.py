import asyncio
from unittest.mock import AsyncMock
import pytest
import control
import device


def test_decisions(tmp_path, monkeypatch):
    async def dispatch(payload, key_file="control_ed25519", prefix="infra-"):
        if key_file == "approval_ed25519":
            return {"status": "authorized", "request_id": payload["request_id"]}
        return {"status": "active"}
    send = AsyncMock(side_effect=dispatch)
    monkeypatch.setattr(control, "remote", send)
    q = control.Queue("operate", tmp_path)
    run = asyncio.run
    for action in ("shell", "configure", "restart_kodi; reboot"):
        with pytest.raises(ValueError):
            run(q.propose(action))
    for decision in ("reject", "expire", "stop", "approve"):
        key = run(q.propose("restart_kodi"))["id"]
        if decision == "reject":
            run(q.decide(key, False))
        if decision == "expire":
            with q.db:
                q.db.execute("UPDATE jobs SET expires=0 WHERE id=?", (key,))
        if decision == "stop":
            (tmp_path / "STOP").touch()
        if decision == "approve":
            assert run(q.decide(key, True))["status"] == "active"
        with pytest.raises(ValueError):
            run(q.decide(key, True))
        (tmp_path / "STOP").unlink(missing_ok=True)
    assert send.await_count == 2
    assert send.await_args.args[0]["plan"] == {"action": "restart_kodi"}


def test_device(monkeypatch):
    calls = []
    monkeypatch.setattr(device, "system", lambda *args: calls.append(args) or True)
    monkeypatch.setattr(device.time, "sleep", lambda _: None)
    for action in device.ACTIONS["operate"]:
        device.execute({"action": action})
    assert calls == [("restart","kodi.service"),("is-active","--quiet","kodi.service"),("--no-block","reboot")]
    with pytest.raises(ValueError):
        device.execute({"action":"reboot_pi","extra":1})


def test_supervisor_restart(tmp_path, monkeypatch):
    async def dispatch(payload, key_file="control_ed25519", prefix="infra-"):
        if key_file == "approval_ed25519":
            return {"status": "authorized", "request_id": payload["request_id"]}
        return {"status": "reboot_requested"}
    send = AsyncMock(side_effect=dispatch)
    monkeypatch.setattr(control, "remote", send)
    q = control.Queue("operate", tmp_path)
    key = asyncio.run(q.propose("reboot_pi"))["id"]
    options = dict(mode="read", decision="approve-"+key)
    control.startup(options, tmp_path)
    send.assert_not_awaited()
    options["mode"] = "operate"
    control.startup(options, tmp_path)
    control.startup(options, tmp_path)
    assert send.await_count == 2
    assert q.show(key)["status"] == "reboot_requested"


def test_api(tmp_path):
    import secrets
    from starlette.testclient import TestClient
    from app import create_app
    token = secrets.token_urlsafe(32)
    with TestClient(create_app(token, "operate", tmp_path)) as client:
        client.headers.update({"Authorization":"Bearer "+token,
                               "Accept":"application/json, text/event-stream"})
        def call(name, **args):
            return client.post("/mcp", json={"jsonrpc":"2.0","id":1,"method":"tools/call",
                "params":{"name":name,"arguments":args}}).json()["result"]
        assert call("approve", id="abc")["isError"]
        assert call("propose_operation", action="restart_kodi",host="bad")["isError"]
        import json
        job = json.loads(call("propose_operation", action="restart_kodi")["content"][0]["text"])
        assert job["status"] == "pending"
        assert not call("request_status",request_id=job["id"])["isError"]
