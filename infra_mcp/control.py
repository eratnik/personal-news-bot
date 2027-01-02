"""Owner-only approval. No approval credential or execution endpoint in MCP."""
import argparse
import asyncio
import json
import logging
import secrets
import re
import sqlite3
import time
from pathlib import Path

import diagnostics as pi
import device

DATA = Path("/data")
LOG = logging.getLogger("infra.audit")


async def remote(plan, key_file="control_ed25519", prefix="infra-"):
    args = pi.argv("system")
    args[args.index("/config/id_ed25519")] = "/config/" + key_file
    args[-1] = prefix + json.dumps(plan, separators=(",", ":")).encode().hex()
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                               stderr=asyncio.subprocess.DEVNULL, limit=4096)
    try:
        async with asyncio.timeout(100):
            try:
                await proc.stdout.readexactly(4097)
                raise ValueError("oversized reply")
            except asyncio.IncompleteReadError as eof:
                if await proc.wait():
                    raise RuntimeError("SSH failure")
                return json.loads(eof.partial)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()


class Queue:
    def __init__(self, mode, root=DATA):
        self.mode = mode
        self.root = root
        self.db = sqlite3.connect(root / "requests.sqlite", check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY, expires INTEGER, plan TEXT, status TEXT)""")

    def check(self, action):
        if (self.root / "STOP").exists() or self.mode not in ("operate", "configure"):
            raise ValueError("Writes disabled")
        if action not in device.ACTIONS[self.mode]:
            raise ValueError("Action disabled")

    async def propose(self, action, setting="", value=0):
        self.check(action)
        plan = device.plan_for(action, setting, value)
        if setting:
            info = await remote(dict(plan, action="preview"))
            if not isinstance(info, dict) or set(info) != {"before", "revision"}:
                raise ValueError("No valid preview")
            plan.update(info)
            device.validate(plan)
        key = secrets.token_hex(16)
        now = int(time.time())
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("UPDATE jobs SET status='expired' WHERE status='pending' AND expires<=?", (now,))
            self.db.execute("DELETE FROM jobs WHERE expires<? AND status!='running'", (now-2592000,))
            if self.db.execute("SELECT count(*) FROM jobs WHERE status='pending'").fetchone()[0] >= 16:
                raise ValueError("Queue full")
            self.db.execute("INSERT INTO jobs VALUES(?,?,?,'pending')", (key, now+300, json.dumps(plan)))
        LOG.info("pending id=%s host=%s plan=%s expires=%d", key, pi.HOST, json.dumps(plan), now+300)
        return self.show(key)

    def show(self, key):
        row = self.db.execute("SELECT expires,plan,status FROM jobs WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("Unknown request")
        expires, raw, status = row
        if status == "pending" and expires <= time.time():
            status = "expired"
        return dict(id=key, host=pi.HOST, expires=expires, plan=json.loads(raw), status=status)

    async def decide(self, key, approve):
        job = self.show(key)
        plan = job["plan"]
        if approve:
            self.check(plan["action"])
            device.validate(plan)
        with self.db:
            changed = self.db.execute("""UPDATE jobs SET status=? WHERE id=? AND status='pending'
                AND expires>? AND plan=?""", ("running" if approve else "rejected", key,
                                              time.time(), json.dumps(plan)))
            if not changed.rowcount:
                raise ValueError("Expired or already decided")
        if approve:
            result = "unknown"
            try:
                self.check(plan["action"])
                authorization = {"request_id": key, "plan": plan, "expires": job["expires"]}
                acknowledged = await remote(authorization, "approval_ed25519", "approve-")
                if acknowledged != {"status": "authorized", "request_id": key}:
                    raise RuntimeError("Approval not acknowledged")
                self.check(plan["action"])
                reply = await remote({"request_id": key, "plan": plan})
                if reply["status"] in device.RESULTS:
                    result = reply["status"]
            except Exception:
                LOG.warning("Unconfirmed outcome id=%s", key)
            finally:
                with self.db:
                    self.db.execute("UPDATE jobs SET status=? WHERE id=?", (result, key))
        return self.show(key)


def attach(server, mode, root):
    if mode not in ("operate", "configure"):
        return
    q = Queue(mode, root)

    async def propose_operation(action: str) -> dict:
        """Request restart_kodi or reboot_pi. Requires separate owner approval."""
        return await q.propose(action)

    async def request_status(request_id: str) -> dict:
        """Inspect one request without executing it."""
        return q.show(request_id)

    def add(fn, fields):
        server.fields[fn.__name__] = fields
        server.add_tool(fn)
    async def propose_setting(setting: str, value: int) -> dict:
        """Preview video audiodelayrange or subsdelayrange (1-60 seconds). Approval restarts Kodi."""
        return await q.propose("configure", setting, value)

    if mode == "configure":
        add(propose_setting, {"setting": str, "value": int})
    add(propose_operation, {"action": str})
    add(request_status, {"request_id": str})


def startup(options, root=DATA):
    """Supervisor saves app options before restart. Only consume a pending exact ID."""
    decision = options.get("decision", "")
    if not decision:
        return
    if not re.fullmatch(r"(approve|reject)-[0-9a-f]{32}", decision):
        LOG.warning("Invalid decision")
        return
    verb, key = decision.split("-")
    q = Queue(options.get("mode", "read"), root)
    try:
        job = asyncio.run(q.decide(key, verb == "approve"))
        LOG.info("owner decision id=%s status=%s", key, job["status"])
    except (ValueError, KeyError):
        LOG.warning("Inactive decision id=%s", key)
    finally:
        q.db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("decision", choices=["show", "approve", "reject", "stop"])
    parser.add_argument("id", nargs="?")
    args = parser.parse_args()
    if args.decision == "stop":
        (DATA / "STOP").touch()
        raise SystemExit(0)
    mode = json.loads((DATA / "options.json").read_text()).get("mode", "read")
    q = Queue(mode)
    print(json.dumps(q.show(args.id), indent=2))
    if args.decision != "show":
        print(asyncio.run(q.decide(args.id, args.decision == "approve")))

