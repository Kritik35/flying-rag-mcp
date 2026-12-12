from __future__ import annotations
"""Targeted hardening tests covering F38-F42 and F46 for FlyingRAG persistent MCP."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import http.server
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rag_server.admission import AdmissionController, LifecycleTracer
from rag_server.security import (
    BearerAndPolicyASGI,
    load_or_create_canonical_tokens,
    read_token_file,
    verify_owner_only_acl,
    write_token_file_atomic,
)
from rag_server.stdio_bridge import BoundedLoopbackBridge
import storage.semantic_cache as sc_mod
from storage.semantic_cache import SemanticCache, reset_schema_cache
from storage.vector_store import _CACHE_LOCK, _DB_CACHE, _get_table, close_handles


class TestF38AdmissionCancellation(unittest.TestCase):
    def test_per_request_event_ordering_and_non_premature_slot_release(self):
        with tempfile.TemporaryDirectory() as td:
            trace_p = Path(td) / "trace.jsonl"

            async def _run():
                tracer = LifecycleTracer(trace_p)
                adm = AdmissionController(max_active=1, max_queue=2, tracer=tracer)
                worker_entered = threading.Event()
                allow_exit = threading.Event()

                def slow_worker(tool, args):
                    if args.get("hold"):
                        worker_entered.set()
                        allow_exit.wait(timeout=3.0)
                    return {"ok": True}

                t1 = asyncio.create_task(adm.execute(slow_worker, "req1", "s1", "search_documents", {"hold": True}))
                while not worker_entered.is_set():
                    await asyncio.sleep(0.02)

                # Cancel the active asyncio wrapper while synchronous worker is STILL blocked
                t1.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t1

                # Slot MUST STILL be held until allow_exit is set
                self.assertEqual(adm.active_workers, 1)
                self.assertEqual(adm.admitted, 1)

                # Now let synchronous worker finish cleanly
                allow_exit.set()
                for _ in range(100):
                    if adm.active_workers == 0 and adm.admitted == 0:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(adm.active_workers, 0)
                self.assertEqual(adm.admitted, 0)

                # Shutdown rejection & drain timeout vs clean drain
                adm.begin_shutdown()
                r_sd = await adm.execute(slow_worker, "req_sd", "s1", "list_indexed", {})
                self.assertEqual(r_sd.get("status"), "shutting_down")
                drain_res = await adm.drain(timeout=2.0)
                self.assertEqual(drain_res["drained_remaining"], 0)
                self.assertFalse(drain_res["forced_timeout"])

            asyncio.run(_run())
            events = [json.loads(ln) for ln in trace_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
            r1 = [e for e in events if e.get("req") == "req1"]
            names = [e["event"] for e in r1]
            self.assertEqual(
                names,
                ["queued", "worker_start", "client_cancelled_worker_still_running", "worker_finish", "slot_released"],
            )
            wf = next(e for e in r1 if e["event"] == "worker_finish")
            sr = next(e for e in r1 if e["event"] == "slot_released")
            self.assertTrue(wf["sync_exited"])
            self.assertTrue(sr["sync_exited"])
            self.assertLessEqual(wf["mono"], sr["mono"])

    def test_drain_reports_timeout_when_worker_exceeds_drain_window(self):
        async def _run():
            adm = AdmissionController(max_active=1, max_queue=1)
            entered = threading.Event()
            release = threading.Event()

            def very_slow(tool, args):
                entered.set()
                release.wait(timeout=3.0)
                return {"ok": True}

            t = asyncio.create_task(adm.execute(very_slow, "slow1", "s1", "search_documents", {}))
            while not entered.is_set():
                await asyncio.sleep(0.01)
            adm.begin_shutdown()
            d_short = await adm.drain(timeout=0.2)
            self.assertEqual(d_short["drained_remaining"], 1)
            self.assertTrue(d_short["forced_timeout"])
            self.assertEqual(d_short["active_workers"], 1)
            release.set()
            await asyncio.gather(t, return_exceptions=True)
            d_clean = await adm.drain(timeout=2.0)
            self.assertEqual(d_clean["drained_remaining"], 0)

        asyncio.run(_run())


class TestF39BoundedStdioBridge(unittest.TestCase):
    def test_backpressure_dup_id_oversize_http_errors_and_oob_cancel(self):
        received_calls = []

        class MockMCPHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_DELETE(self):
                self.send_response(200)
                self.end_headers()

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                msg = json.loads(self.rfile.read(n).decode("utf-8"))
                method = msg.get("method")
                if method == "initialize":
                    body = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2025-11-25", "capabilities": {}}}).encode()
                    self.send_response(200)
                    self.send_header("Mcp-Session-Id", "sess-f39")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if method == "notifications/initialized" or method == "notifications/cancelled":
                    self.send_response(202)
                    self.end_headers()
                    return
                args = (msg.get("params") or {}).get("arguments") or {}
                received_calls.append(args.get("tag"))
                mode = args.get("mode", "ok")
                if mode == "http401":
                    self.send_response(401)
                    self.end_headers()
                    return
                if mode == "http404":
                    self.send_response(404)
                    self.end_headers()
                    return
                if mode == "http503":
                    self.send_response(503)
                    self.end_headers()
                    return
                if mode == "sleep":
                    time.sleep(float(args.get("sec", 0.6)))
                body = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"content": [], "tag": args.get("tag")}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockMCPHandler)
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()
        url = f"http://127.0.0.1:{srv.server_port}/mcp"
        try:
            bridge = BoundedLoopbackBridge(url, "tok", max_inflight=1, max_queue=1, max_line_bytes=4096)
            emitted = []
            bridge._emit_stdout = lambda obj: emitted.append(obj)

            # Initialize
            bridge._process_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, 1, False, False)
            self.assertEqual(bridge.session_id, "sess-f39")

            # Error forwarding: 401, 404, 503 preserve req_id and do zero retries
            bridge._process_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_documents", "arguments": {"mode": "http401", "tag": "e401"}}}, 2, False, False)
            bridge._process_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_documents", "arguments": {"mode": "http404", "tag": "e404"}}}, 3, False, False)
            bridge._process_request({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "search_documents", "arguments": {"mode": "http503", "tag": "e503"}}}, 4, False, False)
            self.assertEqual(received_calls.count("e401"), 1)
            self.assertEqual(received_calls.count("e404"), 1)
            self.assertEqual(received_calls.count("e503"), 1)
            by_id = {m["id"]: m for m in emitted}
            self.assertIn("401", by_id[2]["error"]["message"])
            self.assertIn("404", by_id[3]["error"]["message"])
            self.assertIn("503", by_id[4]["error"]["message"])

            # Serve loop with backpressure (max_admitted=2), dup id, oversize line, OOB cancel
            lines = [
                json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "x", "arguments": {"mode": "sleep", "sec": 0.4, "tag": "s1"}}}).encode() + b"\n",
                json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "x", "arguments": {"tag": "dup"}}}).encode() + b"\n",
                json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "x", "arguments": {"mode": "sleep", "sec": 0.2, "tag": "s2"}}}).encode() + b"\n",
                json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "x", "arguments": {"tag": "busy"}}}).encode() + b"\n",
                json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 10}}).encode() + b"\n",
                (b"x" * 5000) + b"\n",
            ]
            import io
            fake_in = type("FakeStdin", (), {"buffer": io.BytesIO(b"".join(lines))})()
            with patch.object(sys, "stdin", fake_in):
                bridge.serve_stdio()

            dup_msg = next(m for m in emitted if m.get("id") == 10 and "error" in m)
            self.assertIn("Duplicate", dup_msg["error"]["message"])
            busy_msg = next(m for m in emitted if m.get("id") == 12)
            self.assertIn("Bridge busy", busy_msg["error"]["message"])
            size_msg = next(m for m in emitted if m.get("id") is None and "size" in m["error"]["message"])
            self.assertEqual(size_msg["error"]["code"], -32600)
            self.assertIsNone(bridge.session_id)
        finally:
            srv.shutdown()
            srv.server_close()


class TestF40F41SecurityAndTokens(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "needs icacls (Windows ACL)")
    def test_token_atomic_bom_acl_and_read_role_cannot_mutate(self):
        with tempfile.TemporaryDirectory() as td:
            tf = Path(td) / "tok.json"
            tok1, adm1, src1 = load_or_create_canonical_tokens(tf, port=19001, explicit_admin="adm_secret_1")
            self.assertEqual(src1, "created_atomic")
            acl = verify_owner_only_acl(tf)
            self.assertTrue(acl["ok"], f"ACL check failed: {acl}")

            # Normal reload preserves existing token without overwriting
            tok2, adm2, src2 = load_or_create_canonical_tokens(tf, port=19001)
            self.assertEqual(src2, "canonical_file")
            self.assertEqual(tok1, tok2)
            self.assertEqual(adm1, adm2)

            # UTF-8 BOM tolerant read
            tf_bom = Path(td) / "tok_bom.json"
            tf_bom.write_bytes(b"\xef\xbb\xbf" + json.dumps({"port": 19001, "token": "bom_tok_123"}).encode("utf-8"))
            self.assertEqual(read_token_file(tf_bom)["token"], "bom_tok_123")

            # Role propagation check: even when allow_mutations=True, read token MUST be denied!
            import rag_server.server as srv_mod
            from rag_server.security import AUTH_ROLE_CTX, PERSISTENT_MODE_CTX, SERVICE_MUTATIONS_CTX

            t_r = AUTH_ROLE_CTX.set("read")
            t_m = SERVICE_MUTATIONS_CTX.set(True)
            t_p = PERSISTENT_MODE_CTX.set(True)
            try:
                out = srv_mod._dispatch("reindex_path", {"path": td})
                self.assertEqual(out["status"], "error")
                self.assertIn("read token cannot invoke", out["message"])
            finally:
                AUTH_ROLE_CTX.reset(t_r)
                SERVICE_MUTATIONS_CTX.reset(t_m)
                PERSISTENT_MODE_CTX.reset(t_p)

            # Policy disabled blocks even admin token
            t_r = AUTH_ROLE_CTX.set("admin")
            t_m = SERVICE_MUTATIONS_CTX.set(False)
            t_p = PERSISTENT_MODE_CTX.set(True)
            try:
                out2 = srv_mod._dispatch("reindex_path", {"path": td})
                self.assertIn("disabled by persistent service policy", out2["message"])
            finally:
                AUTH_ROLE_CTX.reset(t_r)
                SERVICE_MUTATIONS_CTX.reset(t_m)
                PERSISTENT_MODE_CTX.reset(t_p)

            # Atomic rotation replaces token file cleanly
            write_token_file_atomic(tf, port=19001, read_token="new_tok_999")
            self.assertEqual(read_token_file(tf)["token"], "new_tok_999")


class TestF42BackendThreadSafety(unittest.TestCase):
    def test_lancedb_cache_thread_safety_dims_paths_and_version_freshness(self):
        import lancedb
        import pyarrow as pa

        close_handles()
        with tempfile.TemporaryDirectory() as td:
            db1 = Path(td) / "db1"
            db2 = Path(td) / "db2"
            db1_alias = Path(td) / "sub" / ".." / "db1"

            def _make_row(dim: int, cid: str):
                return [{
                    "chunk_id": cid, "doc_id": "d1", "text": "вентиляция норма",
                    "vector": [0.1] * dim, "source_path": "a.pdf", "file_name": "a.pdf",
                    "format": "pdf", "created_at": "2026-01-01", "modified_at": "2026-01-01",
                    "section": "1", "namespace": "normative", "parent_id": "p1",
                }]

            for dpath, dim in ((db1, 4), (db1, 8), (db2, 4)):
                dpath.mkdir(parents=True, exist_ok=True)
                conn = lancedb.connect(str(dpath))
                schema = pa.schema([
                    pa.field("chunk_id", pa.string()), pa.field("doc_id", pa.string()),
                    pa.field("text", pa.string()), pa.field("vector", pa.list_(pa.float16(), dim)),
                    pa.field("source_path", pa.string()), pa.field("file_name", pa.string()),
                    pa.field("format", pa.string()), pa.field("created_at", pa.string()),
                    pa.field("modified_at", pa.string()), pa.field("section", pa.string()),
                    pa.field("namespace", pa.string()), pa.field("parent_id", pa.string()),
                ])
                conn.create_table(f"documents_{dim}", data=_make_row(dim, f"c_{dpath.name}_{dim}"), schema=schema)

            # 8 concurrent threads opening db1, db1_alias, db2 with dim 4 and 8
            def worker(idx: int):
                target = db1_alias if idx % 3 == 0 else (db1 if idx % 3 == 1 else db2)
                dim = 8 if (target != db2 and idx % 2 == 1) else 4
                _, tbl = _get_table(target, dim)
                rows = tbl.search([0.1] * dim).limit(1).to_list()
                return len(rows), tbl.version

            with ThreadPoolExecutor(max_workers=8) as ex:
                outs = list(ex.map(worker, range(24)))
            self.assertTrue(all(cnt == 1 for cnt, _ in outs))
            # Alias and canonical db1 must share one cache key
            self.assertEqual(len(_DB_CACHE), 2)

            # External write bumps version on db1 dim=4; _get_table MUST see new version immediately
            v_before = _get_table(db1, 4)[1].version
            ext_tbl = lancedb.connect(str(db1)).open_table("documents_4")
            ext_tbl.add(_make_row(4, "c_ext"))
            v_after = _get_table(db1, 4)[1].version
            self.assertGreater(v_after, v_before)

            closed = close_handles(db1)
            self.assertEqual(closed, 1)
            self.assertEqual(close_handles(), 1)
            # Re-open works cleanly after close_handles
            _, tbl2 = _get_table(db1, 4)
            self.assertEqual(tbl2.count_rows(), 2)
            close_handles()

    def test_semantic_cache_wal_single_ddl_and_concurrent_writes(self):
        reset_schema_cache()
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "meta_cache.db"
            cache = SemanticCache(db_path=str(dbp), corpus_generation="1")
            vec = [1.0, 0.0, 0.0, 0.0]
            cache.store("q0", vec, [{"chunk_id": "c0", "text": "smoke"}], scope_key="s")
            # Repeated operations MUST NOT re-run DDL
            for i in range(5):
                hit = cache.lookup_exact("q0", scope_key="s")
                self.assertIsNotNone(hit)
            self.assertEqual(cache._schema_init_calls, 1)

            # WAL and busy_timeout check
            con = sqlite3.connect(str(dbp))
            try:
                jm = con.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(jm.lower(), "wal")
            finally:
                con.close()

            # Concurrent store + lookup across 8 threads (zero database is locked errors)
            errors = []

            def twork(i: int):
                try:
                    c = SemanticCache(db_path=str(dbp), corpus_generation="1")
                    c.store(f"q_{i}", vec, [{"chunk_id": f"c_{i}"}], scope_key="s")
                    h1 = c.lookup_exact("q0", scope_key="s")
                    h2 = c.lookup("Q0 ", [0.99, 0.01, 0.0, 0.0], threshold=0.94, scope_key="s")
                    assert h1 is not None and h2 is not None
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}: {exc}")

            with ThreadPoolExecutor(max_workers=8) as ex:
                list(ex.map(twork, range(16)))
            self.assertEqual(errors, [])

            # Generation invalidation check
            cache_gen2 = SemanticCache(db_path=str(dbp), corpus_generation="2")
            self.assertIsNone(cache_gen2.lookup_exact("q0", scope_key="s"))


if __name__ == "__main__":
    unittest.main()
