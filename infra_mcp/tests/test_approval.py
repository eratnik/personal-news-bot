import json, os, time
import pytest
import device

pytestmark = pytest.mark.skipif(os.name != 'posix' or os.geteuid() != 0, reason='requires Linux root')

def test_approval_is_bound_and_consumed(tmp_path, monkeypatch):
    p = tmp_path / 'permit'
    monkeypatch.setattr(device, 'APPROVAL', str(p))
    plan = {'action': 'restart_kodi'}
    device.require_approval("a"*32, {'action': 'preview'})
    with pytest.raises(FileNotFoundError): device.require_approval("a"*32, plan)
    def make(plan_value=plan, expiry=None):
        p.write_text(json.dumps({'plan':plan_value,'expires': expiry or int(time.time())+60, 'request_id':'a'*32}))
        p.chmod(0o600)
    make({'action':'reboot_pi'})
    with pytest.raises(PermissionError): device.require_approval("a"*32, plan)
    make(expiry=int(time.time())-1)
    with pytest.raises(PermissionError): device.require_approval("a"*32, plan)
    make(); p.chmod(0o644)
    with pytest.raises(PermissionError): device.require_approval("a"*32, plan)
    make(); device.require_approval("a"*32, plan)
    assert not p.exists()
    with pytest.raises(FileNotFoundError): device.require_approval("a"*32, plan)
    other = tmp_path / 'other'; other.write_text('{}'); p.symlink_to(other)
    with pytest.raises(OSError): device.require_approval("a"*32, plan)


def test_ha_approval_to_device_end_to_end(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import Mock
    import approval
    import control

    approval_file = tmp_path / 'permit'
    monkeypatch.setattr(device, 'APPROVAL', str(approval_file))
    run_action = Mock(return_value={'status': 'active'})
    async def ssh_simulator(payload, key_file='control_ed25519', prefix='infra-'):
        if key_file == 'approval_ed25519' and prefix == 'approve-':
            return approval.authorize(payload)
        assert key_file == 'control_ed25519' and prefix == 'infra-'
        device.require_approval(payload['request_id'], payload['plan'])
        return run_action(payload['plan'])
    monkeypatch.setattr(control, 'remote', ssh_simulator)
    q = control.Queue('operate', tmp_path)
    job = asyncio.run(q.propose('restart_kodi'))
    run_action.assert_not_called()
    control.startup({'mode': 'operate', 'decision': 'approve-' + job['id']}, tmp_path)
    assert q.show(job['id'])['status'] == 'active'
    control.startup({'mode': 'operate', 'decision': 'approve-' + job['id']}, tmp_path)
    run_action.assert_called_once_with({'action': 'restart_kodi'})
    assert not approval_file.exists()
    with pytest.raises(ValueError):
        asyncio.run(q.decide(job['id'], True))
    with pytest.raises(FileNotFoundError):
        device.require_approval(job['id'], job['plan'])


def test_authorization_requires_valid_bound_request(tmp_path, monkeypatch):
    import approval
    approval_file = tmp_path / 'permit'
    monkeypatch.setattr(device, 'APPROVAL', str(approval_file))
    payload = {'request_id': 'a' * 32, 'plan': {'action': 'restart_kodi'},
               'expires': int(time.time()) + 60}
    assert approval.authorize(payload)['status'] == 'authorized'
    with pytest.raises(FileExistsError):
        approval.authorize(payload)
    with pytest.raises(PermissionError):
        device.require_approval('b' * 32, payload['plan'])
    with pytest.raises(PermissionError):
        device.require_approval('a' * 32, {'action': 'reboot_pi'})
    device.require_approval('a' * 32, payload['plan'])
    with pytest.raises(ValueError):
        approval.authorize(dict(payload, expires=int(time.time()) - 1))
