from __future__ import annotations
"""Bounded MCP Stdio -> Loopback Streamable HTTP Bridge (F39).

Transport design (explicit contract):
- Pure Python stdlib (zero heavy DB/ML imports).
- Uses one fresh short-lived HTTP/1.1 Connection: close socket per JSON-RPC
  request on loopback (127.0.0.1 / ::1 / localhost); no keep-alive socket sharing
  so per-request cancellation can abort sockets cleanly without corrupting shared streams.
- Single attempt only: never auto-retries tools/call on timeout/disconnect.
- Bounded executor workers + bounded queue + backpressure + duplicate req_id check
  + line byte cap + TTL-pruned cancellation tracking + non-blocked cancel path.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_MAX_INFLIGHT = 4
DEFAULT_MAX_QUEUE = 8
DEFAULT_MAX_LINE_BYTES = 1_048_576
DEFAULT_CANCEL_TTL_S = 300.0
DEFAULT_MAX_CANCEL_IDS = 512


def _load_token() -> str:
    for var in ("FLYING_RAG_MCP_TOKEN", "M5_TOKEN"):
        tok = os.environ.get(var, "").strip()
        if tok:
            return tok
    for fvar in ("FLYING_RAG_MCP_TOKEN_FILE", "M5_TOKEN_FILE"):
        tf = os.environ.get(fvar, "").strip()
        if tf and Path(tf).exists():
            data = json.loads(Path(tf).read_text(encoding="utf-8-sig"))
            return str(data.get("token", "")).strip()
    return ""


class BoundedLoopbackBridge:
    def __init__(
        self,
        endpoint_url: str,
        token: str,
        *,
        timeout: float = 120.0,
        max_inflight: int = DEFAULT_MAX_INFLIGHT,
        max_queue: int = DEFAULT_MAX_QUEUE,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
        cancel_ttl_s: float = DEFAULT_CANCEL_TTL_S,
    ) -> None:
        parsed = urlparse(endpoint_url)
        if parsed.hostname not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError(f"Refusing non-loopback bridge target: {endpoint_url}")
        self.host = parsed.hostname
        self.port = parsed.port or 80
        self.path = parsed.path or "/mcp"
        self.authority = f"{self.host}:{self.port}"
        self.origin = f"http://{self.authority}"
        self.token = token
        self.timeout = timeout
        self.max_inflight = max(1, int(max_inflight))
        self.max_queue = max(0, int(max_queue))
        self.max_admitted = self.max_inflight + self.max_queue
        self.max_line_bytes = max(4096, int(max_line_bytes))
        self.cancel_ttl_s = float(cancel_ttl_s)

        self.session_id: str | None = None
        self.protocol_version: str | None = None
        # The client's own initialize, replayed when the server no longer
        # knows our session (P2 restarted). Without it every client stayed
        # broken after a restart until the application itself was restarted.
        self._init_msg: dict | None = None
        self._reinit_lock = threading.Lock()
        self._reinit_seq = 0
        self._out_lock = threading.Lock()
        self._sess_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._admitted_count = 0
        self._inflight_ids: set = set()
        self._inflight_conns: dict = {}
        self._cancelled_ids: dict = {}  # req_id -> monotonic timestamp
        self._executor = ThreadPoolExecutor(max_workers=self.max_inflight, thread_name_prefix="mcp-bridge")

    def _new_conn(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

    def _emit_stdout(self, obj: dict) -> None:
        line = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._out_lock:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()

    def _prune_cancelled_locked(self, now: float) -> None:
        expired = [k for k, ts in self._cancelled_ids.items() if (now - ts) > self.cancel_ttl_s]
        for k in expired:
            del self._cancelled_ids[k]
        while len(self._cancelled_ids) > DEFAULT_MAX_CANCEL_IDS:
            oldest = next(iter(self._cancelled_ids))
            del self._cancelled_ids[oldest]

    def _post_jsonrpc(self, msg: dict, req_id=None) -> tuple[int, dict | None]:
        body = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Host": self.authority,
            "Origin": self.origin,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Connection": "close",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        with self._sess_lock:
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
            if self.protocol_version:
                headers["MCP-Protocol-Version"] = self.protocol_version

        conn = self._new_conn()
        if req_id is not None:
            with self._state_lock:
                self._inflight_conns[req_id] = conn
        try:
            conn.request("POST", self.path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            sid = resp.getheader("Mcp-Session-Id") or resp.getheader("mcp-session-id")
            if sid:
                with self._sess_lock:
                    self.session_id = sid
            ctype = (resp.getheader("Content-Type") or "").lower()
            if not raw:
                return resp.status, None
            if "text/event-stream" in ctype:
                data_lines = [
                    ln[5:].lstrip()
                    for ln in raw.decode("utf-8", errors="replace").splitlines()
                    if ln.startswith("data:")
                ]
                if not data_lines:
                    return resp.status, None
                parsed = json.loads("\n".join(data_lines))
            else:
                parsed = json.loads(raw.decode("utf-8"))
            if msg.get("method") == "initialize" and isinstance(parsed, dict) and "result" in parsed:
                pv = parsed["result"].get("protocolVersion")
                if pv:
                    with self._sess_lock:
                        self.protocol_version = pv
            return resp.status, parsed
        finally:
            if req_id is not None:
                with self._state_lock:
                    self._inflight_conns.pop(req_id, None)
            try:
                conn.close()
            except Exception:
                pass

    def close_session(self) -> int | None:
        with self._sess_lock:
            sid = self.session_id
            pv = self.protocol_version
            self.session_id = None
        if not sid:
            return None
        headers = {
            "Host": self.authority,
            "Origin": self.origin,
            "Mcp-Session-Id": sid,
            "Connection": "close",
        }
        if pv:
            headers["MCP-Protocol-Version"] = pv
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        conn = self._new_conn()
        try:
            conn.request("DELETE", self.path, headers=headers)
            resp = conn.getresponse()
            resp.read()
            return resp.status
        except Exception:
            return None
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _cancel_request_oob(self, msg: dict) -> None:
        """Unblocked out-of-band cancellation path independent of request queue saturation."""
        target_id = (msg.get("params") or {}).get("requestId")
        if target_id is not None:
            with self._state_lock:
                self._prune_cancelled_locked(time.monotonic())
                self._cancelled_ids[target_id] = time.monotonic()
                conn = self._inflight_conns.get(target_id)
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        try:
            self._post_jsonrpc(msg)
        except Exception:
            pass

    @staticmethod
    def _session_lost(status: int, payload) -> bool:
        if status != 404 or not isinstance(payload, dict):
            return False
        err = payload.get("error")
        return isinstance(err, dict) and "session" in str(err.get("message", "")).lower()

    def _reinitialize(self, failed_sid: str | None) -> bool:
        """Open a new upstream session with the client's initialize.

        Safe to follow with one retry: the server rejected the request at the
        session lookup, before any tool ran.
        """
        with self._reinit_lock:
            with self._sess_lock:
                if self.session_id and self.session_id != failed_sid:
                    return True  # another request already reconnected
                if self._init_msg is None:
                    return False
                self.session_id = None
                self._reinit_seq += 1
                init = dict(self._init_msg, id=f"bridge-reinit-{self._reinit_seq}")
            status, payload = self._post_jsonrpc(init)
            if status >= 400 or not isinstance(payload, dict) or "result" not in payload:
                return False
            self._post_jsonrpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
            print("[bridge] upstream session renewed after server restart", file=sys.stderr, flush=True)
            return True

    def _process_request(self, msg: dict, req_id, is_notification: bool, counted_admitted: bool) -> None:
        try:
            with self._sess_lock:
                sent_sid = self.session_id
            status, payload = self._post_jsonrpc(msg, req_id=req_id)
            if (msg.get("method") not in ("initialize", "notifications/initialized")
                    and self._session_lost(status, payload)
                    and self._reinitialize(sent_sid)):
                status, payload = self._post_jsonrpc(msg, req_id=req_id)
        except Exception as exc:
            if is_notification:
                return
            with self._state_lock:
                was_cancelled = req_id in self._cancelled_ids
                self._cancelled_ids.pop(req_id, None)
            if was_cancelled:
                return
            self._emit_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": f"Bridge upstream error: {type(exc).__name__}"},
                }
            )
            return
        finally:
            with self._state_lock:
                if req_id is not None:
                    self._inflight_ids.discard(req_id)
                if counted_admitted:
                    self._admitted_count = max(0, self._admitted_count - 1)

        if is_notification:
            return
        with self._state_lock:
            if req_id in self._cancelled_ids:
                self._cancelled_ids.pop(req_id, None)
                return

        if status >= 400:
            detail = payload.get("error") if isinstance(payload, dict) and "error" in payload else f"HTTP {status}"
            if isinstance(detail, dict):
                self._emit_stdout({"jsonrpc": "2.0", "id": req_id, "error": detail})
            else:
                self._emit_stdout({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": f"Upstream HTTP {status}: {detail}"}})
            return

        if payload is not None:
            if isinstance(payload, dict) and "id" in payload and req_id is not None:
                payload["id"] = req_id
            self._emit_stdout(payload)
        else:
            self._emit_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": f"Empty upstream HTTP {status}"},
                }
            )

    def serve_stdio(self) -> None:
        cancel_threads: list[threading.Thread] = []
        try:
            while True:
                line = sys.stdin.buffer.readline(self.max_line_bytes + 1)
                if not line:
                    break
                if len(line) > self.max_line_bytes and not line.endswith(b"\n"):
                    # Drain rest of oversized line without storing in RAM
                    while chunk := sys.stdin.buffer.readline(65536):
                        if chunk.endswith(b"\n"):
                            break
                    self._emit_stdout(
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request exceeds max message size"}}
                    )
                    continue

                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    self._emit_stdout({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                    continue

                method = msg.get("method")
                req_id = msg.get("id")
                is_notification = req_id is None

                if method == "notifications/cancelled":
                    # Never block cancellation behind bounded request queue
                    ct = threading.Thread(target=self._cancel_request_oob, args=(msg,), daemon=True)
                    ct.start()
                    cancel_threads = [t for t in cancel_threads if t.is_alive()]
                    cancel_threads.append(ct)
                    continue

                if method in ("initialize", "notifications/initialized"):
                    if method == "initialize":
                        with self._sess_lock:
                            self._init_msg = dict(msg)
                    self._process_request(msg, req_id, is_notification, False)
                    continue

                with self._state_lock:
                    if not is_notification:
                        if req_id in self._inflight_ids:
                            self._emit_stdout(
                                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Duplicate in-flight request id"}}
                            )
                            continue
                    if self._admitted_count >= self.max_admitted:
                        if not is_notification:
                            self._emit_stdout(
                                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "Bridge busy: admission queue full"}}
                            )
                        continue
                    self._admitted_count += 1
                    if not is_notification:
                        self._inflight_ids.add(req_id)

                self._executor.submit(self._process_request, msg, req_id, is_notification, True)
        finally:
            self._executor.shutdown(wait=True, cancel_futures=False)
            for ct in cancel_threads:
                ct.join(timeout=1.0)
            with self._state_lock:
                for conn in list(self._inflight_conns.values()):
                    try:
                        conn.close()
                    except Exception:
                        pass
                self._inflight_conns.clear()
            self.close_session()


def main() -> None:
    parser = argparse.ArgumentParser(description="Bridge MCP stdio to persistent loopback HTTP")
    parser.add_argument("--url")
    parser.add_argument("--token-file", type=Path)
    args = parser.parse_args()
    url = args.url or os.environ.get("FLYING_RAG_MCP_URL") or os.environ.get("M5_URL", "http://127.0.0.1:18091/mcp")
    token = (json.loads(args.token_file.read_text(encoding="utf-8-sig"))["token"]
             if args.token_file else _load_token())
    bridge = BoundedLoopbackBridge(
        url,
        token=token,
        max_inflight=int(os.environ.get("FLYING_RAG_BRIDGE_MAX_INFLIGHT", str(DEFAULT_MAX_INFLIGHT))),
        max_queue=int(os.environ.get("FLYING_RAG_BRIDGE_MAX_QUEUE", str(DEFAULT_MAX_QUEUE))),
    )
    bridge.serve_stdio()


if __name__ == "__main__":
    main()
