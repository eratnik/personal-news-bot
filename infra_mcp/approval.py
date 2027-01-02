"""Forced SSH command for the separate owner-approval key."""
import fcntl
import json
import os
import re
import sys
import time

if __name__ == "__main__":
    import importlib.util
    sys.path.insert(0, "/storage/.ssh")
    spec = importlib.util.spec_from_file_location("device", "/storage/.ssh/infra-device.py")
    device = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(device)
else:
    import device


def authorize(request):
    if not isinstance(request, dict) or set(request) != {"request_id", "plan", "expires"}:
        raise ValueError("Invalid approval")
    request_id = request["request_id"]
    expires = request["expires"]
    if (not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id)
            or type(expires) is not int or not time.time() < expires <= time.time() + 300):
        raise ValueError("Invalid request or expiry")
    device.validate(request["plan"])
    payload = json.dumps(request, separators=(",", ":")).encode()
    if len(payload) > 4096:
        raise ValueError("Approval too large")
    fd = os.open(device.APPROVAL, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        os.unlink(device.APPROVAL)
        raise
    return {"status": "authorized", "request_id": request_id}


def main():
    os.umask(0o077)
    command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    if not re.fullmatch(r"approve-[0-9a-f]{2,2048}", command):
        raise SystemExit(126)
    with open("/storage/.ssh/infra.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        print(json.dumps(authorize(json.loads(bytes.fromhex(command[8:])))))


if __name__ == "__main__":
    main()
