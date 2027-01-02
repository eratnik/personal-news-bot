"""Fixed Kodi XML targets. Runs only in the forced-command helper."""
import hashlib
import os
from pathlib import Path
import tempfile
import time
from xml.dom import minidom

FILE = Path("/storage/.kodi/userdata/advancedsettings.xml")
BACKUPS = Path("/storage/.ssh/infra-backups")
FIELDS = ("audiodelayrange", "subsdelayrange")


def check(setting, value):
    if setting not in FIELDS or type(value) is not int or not 1 <= value <= 60:
        raise ValueError("Invalid delay range")


def child(doc, node, tag):
    matches = [n for n in node.childNodes if n.nodeType == n.ELEMENT_NODE
               and n.tagName.lower() == tag]
    if len(matches) > 1 or matches and matches[0].tagName != tag:
        raise ValueError("Ambiguous XML")
    return matches[0] if matches else node.appendChild(doc.createElement(tag))


def prepare(setting, value):
    check(setting, value)
    if FILE.is_symlink() or FILE.parent.resolve() != FILE.parent:
        raise ValueError("Unsafe path")
    exists = FILE.exists()
    raw = b"<advancedsettings/>"
    if exists:
        with FILE.open("rb") as f:
            raw = f.read(262145)
    if len(raw) > 262144 or b"<!" in raw.replace(b"<!--", b"") or b"\0" in raw:
        raise ValueError("Unsupported XML")
    raw.decode("utf8")
    doc = minidom.parseString(raw)
    root = doc.documentElement
    if root.tagName != "advancedsettings" or root.namespaceURI or doc.doctype:
        raise ValueError("Unsupported XML")
    node = child(doc, child(doc, root, "video"), setting)
    if node.hasAttributes() or any(n.nodeType != n.TEXT_NODE for n in node.childNodes):
        raise ValueError("Unsupported value")
    previous = "".join(n.data for n in node.childNodes).strip()
    if previous and (not previous.isascii() or not previous.isdigit() or len(previous)>4):
        raise ValueError("Unsupported value")
    for n in list(node.childNodes):
        node.removeChild(n)
    node.appendChild(doc.createTextNode(str(value)))
    new = doc.toxml(encoding="utf-8")
    meta = {"before": int(previous) if previous else None,
            "revision": hashlib.sha256(raw).hexdigest() if exists else "absent"}
    return meta, raw if exists else None, new


def atomic(path, data):
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def apply(plan, restart):
    meta, old, new = prepare(plan["setting"], plan["value"])
    if any(plan[k] != v for k,v in meta.items()):
        return "stale"
    if meta["before"] == plan["value"]:
        return "unchanged"
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    if BACKUPS.is_symlink() or len(list(BACKUPS.iterdir())) >= 30:
        return "backup_blocked"
    backup = BACKUPS / (str(time.time_ns()) + (".xml" if old is not None else ".absent"))
    atomic(backup, old or b"")
    if FILE.is_symlink() or (FILE.read_bytes() if FILE.exists() else None) != old:
        return "stale"
    atomic(FILE, new)
    try:
        if restart() and FILE.read_bytes() == new:
            return "applied"
    except Exception:
        pass
    if FILE.is_symlink() or FILE.read_bytes() != new:
        return "conflict"
    if old is None:
        FILE.unlink()
    else:
        atomic(FILE, old)
    try:
        if restart():
            return "rolled_back"
    except Exception:
        pass
    return "restored_unhealthy"
