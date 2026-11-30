"""Start the Acer read-only service after the embedding server becomes ready."""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = Path(os.environ["LOCALAPPDATA"]) / "FlyingRAG/persistent_mcp"
PORT = 18091


def main():
    sys.path.insert(0, str(ROOT))
    from rag_server.security import verify_owner_only_acl

    token = STATE / f"flyingrag_mcp_{PORT}.token.json"
    if not verify_owner_only_acl(token)["ok"]:
        raise RuntimeError("Credential file missing or unprotected")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(75):
        try:
            with opener.open("http://127.0.0.1:8089/health", timeout=2) as res:
                if json.load(res).get("status") == "ok":
                    break
        except OSError:
            pass
        time.sleep(2)
    else:
        raise RuntimeError("Hybrid C startup timed out")
    logs = STATE / "logs"
    logs.mkdir(exist_ok=True)
    log = logs / f"persistent_mcp_{PORT}.stderr.log"
    # The service owns the singleton lock and the startup log rotation.
    exe = Path(sys.executable).with_name("python.exe")
    fmt = (ROOT / "deploy/persistent-format.txt").read_text(encoding="ascii").strip()
    if fmt not in {"S1", "compact"}:
        raise ValueError("Unsupported production response format")
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("PYTHON", "M5_", "FLYING_RAG_"))}
    return subprocess.call([
        str(exe), "-IB", str(ROOT / "rag_server/persistent_service.py"),
        "--port", str(PORT), "--sdk-mode", "P2",
        "--format", fmt, "--max-active", "1", "--max-queue", "2",
        "--config", "C:/RAG_Acer/configs/config.yaml", "--readonly-lancedb",
        "--state-dir", str(STATE), "--log-file", str(log),
    ], cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
       stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)


if __name__ == "__main__":
    raise SystemExit(main())
