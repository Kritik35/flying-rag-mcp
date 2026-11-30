"""Select the accepted Acer Codex profile while preserving every other section."""
import argparse
import json
import os
import re
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON = "C:/RAG_Acer/runtimes/fr-um-004c-20261130/env-B/Scripts/python.exe"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("transport", choices=("stdio", "http"))
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    path = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    original = path.read_bytes()
    text = original.decode("utf-8-sig")
    cfg = tomllib.loads(text)
    section = cfg["mcp_servers"]["flying-rag"]
    stdio = {"command": str(Path(PYTHON)), "args": [str(ROOT / "main.py")]}
    http = {"startup_timeout_sec": 90, "tool_timeout_sec": 120,
            "url": "http://127.0.0.1:18091/mcp",
            "http_headers_helper": str(ROOT / "deploy/codex_headers.cmd")}
    wanted = http if args.transport == "http" else stdio
    if section == wanted:
        return
    if args.check or section not in (stdio, http):
        raise SystemExit("Profile differs from the expected Acer configuration")
    pattern = r"(?ms)^\[mcp_servers\.flying-rag\][^\n]*\n.*?(?=^\[|\Z)"
    lines = ["[mcp_servers.flying-rag]"] + [k + " = " + json.dumps(v) for k, v in wanted.items()]
    output, count = re.subn(pattern, lambda _: "\n".join(lines) + "\n\n", text)
    cfg["mcp_servers"]["flying-rag"] = wanted
    if count != 1 or tomllib.loads(output) != cfg:
        raise SystemExit("Unexpected TOML structure")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(output.encode("utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf8"))
        temporary = Path(f.name)
    try:
        if path.read_bytes() != original:
            raise SystemExit("Concurrent config update")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
