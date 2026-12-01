"""Control the installed read-only FlyingRAG P2 service on this ASUS."""
import argparse
import hashlib
import http.client
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import psutil
import yaml

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / "local"
SOURCE = LOCAL / "p2-source"
STATE = LOCAL / "p2-state"
RUNTIME = LOCAL / "runtime"
EXE = RUNTIME / "p2/Scripts/python.exe"
RELEASE = "b9470c60bb7437e93b327bdfcf5d6ed33916ae72"
PORT = 38093
PARTS = "LICENSE chunker config config_loader.py embedder http_local.py indexer.py main.py parsers rag_server reindex_all.py scheduler storage structured_values validator watcher".split()

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def verify_source():
    listing = subprocess.check_output(["git", "-C", str(ROOT), "ls-tree", "-r", "-z", RELEASE, "--", *PARTS])
    names = set()
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        mode, kind, expected = meta.split()
        require(kind == b"blob" and mode in (b"100644", b"100755"), "Unexpected Git object")
        name = name.decode("utf8")
        names.add(name)
        data = (SOURCE / name).read_bytes()
        def blob(raw):
            return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest().encode()
        require(blob(data) == expected or (b"\0" not in data and blob(data.replace(b"\r\n", b"\n")) == expected), "Source mismatch: " + name)
    actual = {p.relative_to(SOURCE).as_posix() for p in SOURCE.rglob("*") if p.is_file()}
    require(names and actual == names, "Unrecognized files in the release tree")
    cfg = yaml.safe_load((STATE / "production.yaml").read_bytes())
    for key, name in (("metadata_db","metadata.db"),("lancedb_path","lancedb")):
        require(Path(cfg["storage"][key]).resolve() == (ROOT/"data"/name).resolve(), "Unexpected data path")
    require(Path(sys.base_prefix).resolve() == (RUNTIME / "python").resolve(), "Unexpected base Python")
    return len(names)

def health():
    f = STATE / f"flyingrag_mcp_{PORT}.token.json"
    h = http.client.HTTPConnection("127.0.0.1", PORT, timeout=3)
    try:
        h.request("GET", "/health", headers={"Authorization":"Bearer "+json.loads(f.read_bytes())["token"]})
        rsp = h.getresponse()
        if rsp.status == 503:
            return None
        require(rsp.status == 200, "P2 authentication failed")
        value = json.loads(rsp.read())
    except ConnectionRefusedError:
        return None
    finally:
        h.close()
    process = psutil.Process(value["pid"])
    require(Path(process.cwd()).resolve() == SOURCE and Path(process.exe()).resolve() == RUNTIME / "python/python.exe" and str(STATE) in process.cmdline(), "Listener belongs to another installation")
    require(value["mode"] == "P2" and not value["mutations_allowed"] and value["runtime"]["sqlite"] == "3.54.1", "Unexpected service mode")
    return value

def start():
    verify_source()
    running = health()
    if running:
        return running
    config = STATE / "production.yaml"
    stop = STATE / ("graceful-" + uuid.uuid4().hex + ".stop")
    args = [str(EXE), "-B", "-m", "rag_server.persistent_service", "--port", str(PORT),
            "--config", str(config), "--state-dir", str(STATE), "--stop-file", str(stop),
            "--readonly-lancedb", "--sdk-mode", "P2", "--format", "compact",
            "--max-active", "1", "--max-queue", "2", "--log-file", str(STATE / "service.log")]
    env = {k:v for k,v in os.environ.items() if not k.startswith("FLYING_RAG_") and k not in ("PYTHONPATH","PYTHONHOME")}
    env.update(FLYING_RAG_CONFIG=str(config), OPENBLAS_NUM_THREADS="1", RAYON_NUM_THREADS="2",
               TOKIO_WORKER_THREADS="2", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    with (STATE / "launcher.log").open("ab") as log:
        proc = subprocess.Popen(args, cwd=SOURCE, env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    for _ in range(120):
        require(proc.poll() is None, "P2 exited; inspect launcher.log")
        if running := health():
            return running
        time.sleep(0.5)
    stop.touch()
    raise RuntimeError("P2 startup timed out")

def stop():
    value = health()
    if not value:
        return {"stopped":True}
    require(not value["active_workers"] and not value["admitted"], "FlyingRAG has a request in flight")
    process = psutil.Process(value["pid"])
    argv = process.cmdline()
    marker = Path(argv[argv.index("--stop-file") + 1])
    require(marker.parent == STATE and marker.name.startswith("graceful-"), "Unexpected stop marker")
    marker.touch()
    process.wait(60)
    marker.unlink(missing_ok=True)
    return {"stopped":True,"pid":value["pid"]}

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start","stop","status","restart","verify"])
    action = parser.parse_args().action
    if action == "restart":
        stop()
        value = start()
    else:
        value = {"start":start,"stop":stop,"status":health,"verify":verify_source}[action]()
    print(json.dumps(value))
