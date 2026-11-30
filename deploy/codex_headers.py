"""Codex HTTP header helper for the local FlyingRAG read credential."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rag_server.security import read_token_file, verify_owner_only_acl


def main():
    path = Path(os.environ["LOCALAPPDATA"]) / "FlyingRAG/persistent_mcp/flyingrag_mcp_18091.token.json"
    if sys.stdout.isatty() or not verify_owner_only_acl(path)["ok"]:
        raise SystemExit("Requires a private credential and a piped client")
    token = read_token_file(path)["token"]
    json.dump({"Authorization": "Bearer " + token}, sys.stdout)


if __name__ == "__main__":
    main()
