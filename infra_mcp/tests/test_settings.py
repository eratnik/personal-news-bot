import asyncio
from unittest.mock import Mock
import pytest
import control
import device
import settings_kodi as cfg

RAW = b'<advancedsettings><!--keep--><video><audiodelayrange>5</audiodelayrange></video></advancedsettings>'


@pytest.fixture
def local(tmp_path, monkeypatch):
    path = tmp_path.resolve() / "advancedsettings.xml"
    monkeypatch.setattr(cfg, "FILE", path)
    monkeypatch.setattr(cfg, "BACKUPS", path.parent / "backups")
    path.write_bytes(RAW)
    async def transport(plan, key_file="control_ed25519", prefix="infra-"):
        if key_file == "approval_ed25519":
            return {"status": "authorized", "request_id": plan["request_id"]}
        return device.execute(plan.get("plan", plan))
    monkeypatch.setattr(control, "remote", transport)
    monkeypatch.setattr(device, "restart", Mock(return_value=True))
    return control.Queue("configure", tmp_path)


def propose(q):
    return asyncio.run(q.propose("configure","audiodelayrange",20))


@pytest.mark.parametrize("outcome", ["applied","rolled_back","restored_unhealthy","stale","conflict"])
def test_full_flow(local, outcome):
    job = propose(local)
    assert job["plan"]["before"] == 5 and cfg.FILE.read_bytes() == RAW
    if outcome == "stale":
        cfg.FILE.write_bytes(RAW+b" ")
    if outcome == "conflict":
        def external():
            cfg.FILE.write_bytes(RAW+b" ")
            return False
        device.restart.side_effect = external
    if outcome in ("rolled_back","restored_unhealthy"):
        device.restart.side_effect = [TimeoutError(),outcome=="rolled_back"]
    control.startup({"mode":"configure","decision":"approve-"+job["id"]},local.root)
    assert local.show(job["id"])["status"] == outcome
    if outcome != "stale":
        assert next(cfg.BACKUPS.iterdir()).read_bytes() == RAW
    if outcome == "applied":
        assert b">20<" in cfg.FILE.read_bytes() and b"<!--keep-->" in cfg.FILE.read_bytes()
    elif outcome in ("stale","conflict"):
        assert cfg.FILE.read_bytes() == RAW+b" "
    else:
        assert cfg.FILE.read_bytes() == RAW


def test_new_file_rollback(local):
    cfg.FILE.unlink()
    job = propose(local)
    device.restart.side_effect = [False, True]
    assert asyncio.run(local.decide(job["id"], True))["status"] == "rolled_back"
    assert not cfg.FILE.exists()


def test_invalid(local):
    for key,value in [("path",5),("subsdelayrange",True),("subsdelayrange",61)]:
        with pytest.raises(ValueError):
            asyncio.run(local.propose("configure", key, value))
    for raw in [b"<!DOCTYPE x><advancedsettings/>", b"<x/>",
                b"<advancedsettings><video/><video/></advancedsettings>"]:
        cfg.FILE.write_bytes(raw)
        with pytest.raises(ValueError):
            propose(local)
    device.restart.assert_not_called()


def test_downgrade(local):
    job = propose(local)
    local.mode = "operate"
    with pytest.raises(ValueError):
        asyncio.run(local.decide(job["id"],True))
    assert cfg.FILE.read_bytes() == RAW
