from __future__ import annotations
"""Authenticated loopback /health, singleton lock/PID, and NTFS ACL check CLI."""

import argparse
import http.client
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rag_server.security import read_token_file, verify_owner_only_acl


def load_token(token_arg: str | None, token_file: str | None) -> str:
    if token_arg:
        return token_arg.strip()
    for var in ("FLYING_RAG_MCP_TOKEN", "M5_TOKEN"):
        tok = os.environ.get(var, "").strip()
        if tok:
            return tok
    tf = token_file or os.environ.get("FLYING_RAG_MCP_TOKEN_FILE", "").strip()
    if tf and Path(tf).exists():
        return read_token_file(Path(tf))["token"]
    raise RuntimeError("No bearer token supplied via --token, env, or --token-file.")


def check_health(
    url: str,
    token: str,
    *,
    lock_file: str | None = None,
    token_file: str | None = None,
    expected_pid: int | None = None,
    timeout: float = 5.0,
) -> dict:
    parsed = urlparse(url)
    if parsed.hostname not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError(f"Refusing non-loopback health target: {url}")
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
    try:
        conn.request(
            "GET",
            parsed.path or "/health",
            headers={
                "Host": f"{parsed.hostname}:{parsed.port or 80}",
                "Authorization": f"Bearer {token}",
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        body = json.loads(raw) if raw else {}
    finally:
        conn.close()

    res = {"http_status": resp.status, "health": body}
    if expected_pid is not None:
        hpid = body.get("pid")
        match = (hpid == expected_pid)
        if not match and isinstance(hpid, int):
            try:
                import psutil
                match = (psutil.Process(hpid).ppid() == expected_pid)
            except Exception:
                pass
        res["pid_matches_expected"] = match
    if lock_file:
        meta_path = Path(lock_file).with_suffix(".meta.json")
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
            res["lock_meta"] = meta
            res["pid_matches_lock"] = (body.get("pid") == meta.get("pid"))
        else:
            res["lock_meta"] = None
            res["pid_matches_lock"] = False
    if token_file:
        res["token_acl"] = verify_owner_only_acl(Path(token_file))
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description="Check FlyingRAG Persistent MCP /health and ownership.")
    ap.add_argument("--url", default="http://127.0.0.1:18091/health")
    ap.add_argument("--token", default=None)
    ap.add_argument("--token-file", default=None)
    ap.add_argument("--lock-file", default=None)
    ap.add_argument("--expected-pid", type=int, default=None)
    ap.add_argument("--timeout", type=float, default=5.0)
    args = ap.parse_args()

    try:
        tok = load_token(args.token, args.token_file)
        res = check_health(
            args.url,
            tok,
            lock_file=args.lock_file,
            token_file=args.token_file,
            expected_pid=args.expected_pid,
            timeout=args.timeout,
        )
    except Exception as exc:
        print(json.dumps({"http_status": 0, "error": f"{type(exc).__name__}: {exc}"}))
        return 1

    print(json.dumps(res, ensure_ascii=False, indent=2))
    ok = res["http_status"] == 200 and res["health"].get("status") == "ok"
    if args.lock_file:
        ok = ok and bool(res.get("pid_matches_lock"))
    if args.expected_pid is not None:
        ok = ok and bool(res.get("pid_matches_expected"))
    if args.token_file:
        ok = ok and bool(res.get("token_acl", {}).get("ok"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
