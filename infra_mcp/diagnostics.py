import asyncio
import logging
import time
from types import MappingProxyType

HOST = "192.168.1.35"
LIMIT = 4096
TIMEOUT = 8
CHECKS = MappingProxyType({
    "system": "grep '^VERSION_ID=' /etc/os-release && uptime && cat /proc/loadavg",
    "memory": "grep -E '^(MemTotal|MemAvailable|SwapFree|SwapTotal):' /proc/meminfo",
    "storage": "df -Pk /storage",
    "temperature": "cat /sys/class/thermal/thermal_zone0/temp",
    "kodi": "systemctl show kodi.service -p ActiveState -p SubState -p NRestarts -p Result",
    "kodi_errors": """test -r /storage/.kodi/temp/kodi.log && tail -n 500 /storage/.kodi/temp/kodi.log | awk '{s=tolower($0);e+=(s~/error/);w+=(s~/warning/);f+=(s~/fatal/)} END {print "lines",NR,"error",e+0,"warning",w+0,"fatal",f+0}'""",
})
LOG = logging.getLogger("infra.audit")
SLOTS = asyncio.Semaphore(2)


def argv(check):
    return ["/usr/bin/ssh", "-F", "/dev/null", "-nT", "-i", "/config/id_ed25519",
            "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oIdentityAgent=none",
            "-oPreferredAuthentications=publickey", "-oStrictHostKeyChecking=yes",
            "-oUserKnownHostsFile=/config/known_hosts", "-oGlobalKnownHostsFile=/dev/null",
            "-oUpdateHostKeys=no", "-oClearAllForwardings=yes", "-oForwardAgent=no",
            "-oConnectTimeout=4", "root@" + HOST, CHECKS[check]]


async def run(check):
    args = argv(check)
    start = time.monotonic()
    status = "cancelled"
    LOG.info("start host=%s check=%s", HOST, check)
    try:
        async with asyncio.timeout(TIMEOUT), SLOTS:
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=LIMIT)
            try:
                try:
                    data = await proc.stdout.readexactly(LIMIT + 1)
                except asyncio.IncompleteReadError as eof:
                    data = eof.partial
                if len(data) > LIMIT:
                    status = "output_limit"
                elif await proc.wait():
                    status = "ssh_or_command_failed"
                else:
                    status = "ok"
                    return {"status": status, "output": data.decode(errors="replace")}
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.communicate()
    except TimeoutError:
        status = "timeout"
    except OSError:
        status = "unavailable"
    finally:
        LOG.info("end host=%s check=%s status=%s ms=%d", HOST, check, status,
                 1000 * (time.monotonic() - start))
    return {"status": status}
