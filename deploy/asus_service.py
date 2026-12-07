"""Start, stop and inspect the canonical ASUS FlyingRAG installation."""
import argparse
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

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / "local"
STATE = LOCAL / "p2-state"
RUNTIME = LOCAL / "runtime"
EXE = RUNTIME / "p2/Scripts/python.exe"
RELEASE = "b9470c60bb7437e93b327bdfcf5d6ed33916ae72"  # the checkout must descend from it
PORT = 38093
EXPECTED = {"python": "3.12.16", "sqlite": "3.54.1", "mcp": "2.3.0", "lancedb": "0.39.0"}
CONFIG = ROOT / "config.yaml"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def verify_source():
    import platform
    import sqlite3
    from importlib.metadata import version

    revision = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    require(subprocess.run(["git", "-C", str(ROOT), "merge-base", "--is-ancestor", RELEASE, revision]).returncode == 0,
            "The checkout must descend from the qualified release")
    require(subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", "HEAD", "--",
                            "deploy", "main.py", "config_loader.py", "indexer.py", "rag_server",
                            "storage", "watcher", "parsers", "embedder", "chunker"]).returncode == 0,
            "Uncommitted production source changes")
    cfg = yaml.safe_load(CONFIG.read_bytes())
    for key, name in (("metadata_db", "metadata.db"), ("lancedb_path", "lancedb")):
        require((ROOT / cfg["storage"][key]).resolve() == (ROOT / "data" / name).resolve(),
                "Unexpected data path")
    runtime = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
               "mcp": version("mcp"), "lancedb": version("lancedb")}
    launchers = {EXE.resolve(), EXE.with_name("pythonw.exe").resolve()}
    require(runtime == EXPECTED and Path(sys.executable).resolve() in launchers
            and Path(sys.base_prefix).resolve() == (RUNTIME / "python").resolve(),
            "Unexpected runtime")
    return {"revision": revision, "runtime": runtime}

def _token():
    return json.loads((STATE / f"flyingrag_mcp_{PORT}.token.json").read_bytes())["token"]


def owner():
    """The P2 process named by the singleton record, if it is still alive.

    HTTP can be gone while the process is not: on 2026-12-06 a failed accept
    closed the listening socket and P2 ran on for a day with its watcher and
    indexer, refusing every connection. Health alone took that for "stopped".
    """
    meta = STATE / f"flyingrag_mcp_{PORT}.meta.json"
    try:
        pid = int(json.loads(meta.read_text(encoding="utf-8"))["pid"])
        process = psutil.Process(pid)
        argv = process.cmdline()
    except (OSError, ValueError, KeyError, psutil.Error):
        return None
    if "rag_server.persistent_service" not in argv or str(STATE) not in argv:
        return None
    return process


def health():
    h = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
    try:
        h.request("GET", "/health", headers={"Authorization": "Bearer " + _token()})
        rsp = h.getresponse()
        if rsp.status == 503:
            return None
        require(rsp.status == 200, "P2 authentication failed")
        value = json.loads(rsp.read())
    except (ConnectionRefusedError, ConnectionResetError, TimeoutError, OSError):
        return None
    finally:
        h.close()
    process = psutil.Process(value["pid"])
    require(Path(process.cwd()).resolve() == ROOT and Path(process.exe()).resolve() == RUNTIME / "python/python.exe" and str(STATE) in process.cmdline(), "Listener belongs to another installation")
    require(value["mode"] == "P2" and not value["mutations_allowed"] and value["runtime"] == EXPECTED and value["watcher_active"], "Unexpected service mode")
    return value


def status():
    value = health()
    if value:
        return value
    process = owner()
    if process is not None:
        return {"status": "listener_down", "pid": process.pid,
                "hint": "P2 is running but not accepting connections; run restart"}
    return None

def start():
    revision = verify_source()["revision"]
    running = health()
    if running:
        return running
    if owner() is not None:
        stop()  # alive without a listener: restart it
    stop = STATE / ("graceful-" + uuid.uuid4().hex + ".stop")
    args = [str(EXE), "-B", "-m", "rag_server.persistent_service", "--port", str(PORT),
            "--config", str(CONFIG), "--state-dir", str(STATE), "--stop-file", str(stop),
            "--readonly-lancedb", "--watch-folders", "--sdk-mode", "P2", "--format", "compact",
            "--max-active", "1", "--max-queue", "2", "--log-file", str(STATE / "service.log")]
    env = {k:v for k,v in os.environ.items() if not k.startswith("FLYING_RAG_") and k not in ("PYTHONPATH","PYTHONHOME")}
    env.update(FLYING_RAG_CONFIG=str(CONFIG), OPENBLAS_NUM_THREADS="1", RAYON_NUM_THREADS="2",
               TOKIO_WORKER_THREADS="2", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    with (STATE / "launcher.log").open("ab") as log:
        proc = subprocess.Popen(args, cwd=ROOT, env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    for _ in range(120):
        require(proc.poll() is None, "P2 exited; inspect launcher.log")
        if running := health():
            return {**running, "revision": revision}
        time.sleep(0.5)
    stop.touch()
    raise RuntimeError("P2 startup timed out")

def _stop_marker(process):
    argv = process.cmdline()
    marker = Path(argv[argv.index("--stop-file") + 1])
    require(marker.parent == STATE and marker.name.startswith("graceful-"), "Unexpected stop marker")
    return marker


def stop(wait=120):
    value = health()
    process = owner()
    if value:
        require(not value["active_workers"] and not value["admitted"], "FlyingRAG has a request in flight")
        process = psutil.Process(value["pid"])
    if process is None:
        return {"stopped": True}
    marker = _stop_marker(process)
    marker.touch()
    try:
        # The watcher aborts a running indexer on stop; its document is
        # committed whole or not at all and is reconciled at the next start.
        process.wait(wait)
        forced = False
    except psutil.TimeoutExpired:
        for child in process.children(recursive=True):
            try:
                child.kill()
            except psutil.Error:
                pass
        process.kill()
        process.wait(30)
        forced = True
    marker.unlink(missing_ok=True)
    return {"stopped": True, "pid": process.pid, "forced": forced}

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start","stop","status","restart","verify","watchdog"])
    action = parser.parse_args().action
    if action == "restart":
        stop()
        value = start()
    elif action == "watchdog":
        # For a scheduled check: restart only a P2 that lost its listener.
        current = status()
        value = start() if current and current.get("status") == "listener_down" else current
    else:
        value = {"start":start,"stop":stop,"status":status,"verify":verify_source}[action]()
    print(json.dumps(value))
