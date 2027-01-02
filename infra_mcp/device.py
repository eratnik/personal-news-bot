"""Standalone forced command on LibreELEC, never invoked on the HA host."""
import json
import os
import re
import subprocess
import time
import sys
if __name__ == "__main__":
    sys.path.insert(0, "/storage/.ssh")
import settings_kodi as settings

ACTIONS = {"operate": ("restart_kodi", "reboot_pi")}
ACTIONS["configure"] = ACTIONS["operate"] + ("configure",)
RESULTS = {"applied", "stale", "unchanged", "restored_unhealthy", "conflict",
           "backup_blocked", "rolled_back", "active", "reboot_requested", "failed", "busy"}


def plan_for(action, setting="", value=0):
    if action == "configure":
        settings.check(setting, value)
        return dict(action=action, setting=setting, value=value)
    if action not in ACTIONS["operate"] or setting or value:
        raise ValueError("Invalid operation")
    return {"action": action}


def validate(plan):
    if plan["action"] == "configure":
        settings.check(plan["setting"], plan["value"])
        before = plan["before"]
        if (set(plan) != {"action","setting","value","before","revision"}
                or before is not None and (type(before) is not int or not 0 <= before <= 9999)
                or not re.fullmatch("absent|[0-9a-f]{64}", plan["revision"])):
            raise ValueError("Invalid preview")
        return
    if plan_for(plan["action"]) != plan:
        raise ValueError("Unexpected fields")


def system(*args):
    return subprocess.run(["/usr/bin/systemctl", *args], timeout=25,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def restart():
    if not system("restart", "kodi.service"):
        return False
    time.sleep(3)
    return system("is-active", "--quiet", "kodi.service")


def execute(plan):
    if plan["action"] == "preview" and set(plan) == {"action","setting","value"}:
        return settings.prepare(plan["setting"], plan["value"])[0]
    validate(plan)
    if plan["action"] == "configure":
        return {"status": settings.apply(plan, restart)}
    if plan["action"] == "restart_kodi":
        return {"status": "active" if restart() else "failed"}
    return {"status": "reboot_requested" if system("--no-block", "reboot") else "failed"}


APPROVAL = "/storage/.ssh/infra-approval.json"


def require_approval(request_id, plan):
    """Consume an owner-created, exact plan approval before a write operation."""
    if plan.get("action") == "preview":
        return
    validate(plan)
    import stat
    fd = os.open(APPROVAL, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise PermissionError("Unsafe approval file")
        raw = os.read(fd, 4097)
        if len(raw) > 4096:
            raise PermissionError("Approval too large")
        authorization = json.loads(raw)
        expiry = authorization.get("expires")
        if (set(authorization) != {"expires", "plan", "request_id"} or type(expiry) is not int
                or not time.time() < expiry <= time.time()+300
                or authorization.get("request_id") != request_id
                or authorization.get("plan") != plan):
            raise PermissionError("Approval invalid")
        current = os.stat(APPROVAL, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            raise PermissionError("Approval changed")
        os.unlink(APPROVAL)
    finally:
        os.close(fd)


if __name__ == "__main__":
    import fcntl
    os.umask(0o077)
    cmd = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    if not re.fullmatch("infra-[0-9a-f]{2,1024}", cmd):
        raise SystemExit(126)
    with open("/storage/.ssh/infra.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('{"status":"busy"}')
            raise SystemExit()
        request = json.loads(bytes.fromhex(cmd[6:]))
        if set(request) == {"action", "setting", "value"} and request["action"] == "preview":
            plan = request
        elif set(request) == {"request_id", "plan"} and re.fullmatch(r"[0-9a-f]{32}", request["request_id"]):
            plan = request["plan"]
            require_approval(request["request_id"], plan)
        else:
            raise ValueError("Invalid request")
        print(json.dumps(execute(plan)))
