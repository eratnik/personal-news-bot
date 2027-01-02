"""Run in isolated test container with empty /data only."""
import sys
import json
import secrets
import subprocess
import time
import urllib.request
import urllib.error
from pathlib import Path

token = secrets.token_urlsafe(32)
with Path("/data/options.json").open("x") as f:
    json.dump(dict(token=token,mode="operate"),f)
p = subprocess.Popen([sys.executable,"app.py"])
try:
    req = urllib.request.Request("http://127.0.0.1:8765/mcp",
        json.dumps(dict(jsonrpc="2.0",id=1,method="tools/list",params={})).encode(),
        {"Content-Type":"application/json","Accept":"application/json, text/event-stream",
         "Authorization":"Bearer "+token})
    for i in range(150):
        try:
            with urllib.request.urlopen(req,timeout=5) as r:
                names = {t["name"] for t in json.load(r)["result"]["tools"]}
            assert "propose_operation" in names and len(names)==8
            print("Startup OK")
            break
        except urllib.error.URLError:
            time.sleep(.1)
    else:
        raise RuntimeError("Startup failed")
finally:
    p.terminate()
    p.wait(timeout=10)

