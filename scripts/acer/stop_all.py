from pathlib import Path
import psutil, sys
p = psutil.Process(int(sys.argv[1]))
allowed = {Path("C:/AI/release") / v / "bin/llama-server.exe" for v in ("v1", "v2_rc")}
image = Path(p.exe()).resolve()
if image not in allowed:
    sys.exit("Listener image is outside the approved releases")
if not any(c.status == psutil.CONN_LISTEN and c.laddr == ("127.0.0.1", 8089) and c.pid == p.pid for c in psutil.net_connections(kind="tcp")):
    sys.exit("Listener changed during verification")
print(str(image), p.pid)
if sys.argv[2] == "stop":
    p.terminate()
    p.wait(timeout=20)
