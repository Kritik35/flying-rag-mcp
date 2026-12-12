"""search_documents(use_les_db=True) really searches the Л.Е.С. collection.

The MCP schema offered use_les_db, but _dispatch never passed it on, so every
call searched LanceDB. When the bridge was off it also fell back to LanceDB in
silence, and a Qdrant error came back as an empty list. The bridge deleted
HTTP(S)_PROXY for the whole server too.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch


class _FakeQdrant:
    """Answers query_points on localhost the way Qdrant does."""

    def __init__(self, status: int = 200):
        self.requests: list[dict] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("content-length", 0))
                owner.requests.append({"path": self.path, "body": json.loads(self.rfile.read(n) or b"{}")})
                body = json.dumps({
                    "result": {"points": [{
                        "id": 7, "version": 0, "score": 0.91234,
                        "payload": {"text": "Кратность воздухообмена", "file_name": "СП 60.pdf",
                                    "doc_id": "d1", "dataset_id": "normative"},
                    }]},
                    "status": "ok", "time": 0,
                }).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class _Config:
    def __init__(self, text: str):
        self.text = text

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name) / "config.yaml"
        path.write_text(self.text, encoding="utf-8")
        self.env = patch.dict(os.environ, {"FLYING_RAG_CONFIG": str(path)})
        self.env.start()
        return path

    def __exit__(self, *exc):
        self.env.stop()
        self.tmp.cleanup()


def _les_config(url: str, enabled: bool = True) -> str:
    return (
        "les_integration:\n"
        f"  enabled: {'true' if enabled else 'false'}\n"
        f"  qdrant_url: {url}\n"
        "  collection_name: les_rag\n"
    )


def _search(**kwargs):
    from rag_server import tools

    with patch("embedder.client.get_embeddings", return_value=[[1.0, 0.0]]), \
            patch.object(tools, "_db_paths", side_effect=AssertionError("LanceDB was searched")):
        return tools.search_documents("воздухообмен", **kwargs)


class DispatchTests(unittest.TestCase):
    def test_the_mcp_argument_reaches_the_search(self):
        from rag_server import server

        with patch.object(server, "search_documents", return_value=[]) as search:
            server._dispatch("search_documents", {"query": "q", "use_les_db": True})
        self.assertIs(search.call_args.kwargs["use_les_db"], True)

    def test_it_stays_off_when_the_agent_does_not_ask(self):
        from rag_server import server

        with patch.object(server, "search_documents", return_value=[]) as search:
            server._dispatch("search_documents", {"query": "q"})
        self.assertIs(search.call_args.kwargs["use_les_db"], False)


class LesSearchTests(unittest.TestCase):
    def setUp(self):
        self.qdrant = _FakeQdrant()
        self.addCleanup(self.qdrant.stop)

    def test_hits_come_from_the_collection(self):
        with _Config(_les_config(self.qdrant.url)):
            hits = _search(use_les_db=True, top_k=3, dataset="normative")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["context_source"], "les_qdrant")
        self.assertEqual(hits[0]["file_name"], "СП 60.pdf")
        self.assertEqual(self.qdrant.requests[0]["path"], "/collections/les_rag/points/query")
        body = self.qdrant.requests[0]["body"]
        self.assertEqual(body["limit"], 3)
        self.assertEqual(body["filter"]["must"][0]["key"], "dataset_id")

    def test_the_debug_form_names_the_backend(self):
        with _Config(_les_config(self.qdrant.url)):
            out = _search(use_les_db=True, debug=True)
        self.assertEqual(out["debug"]["backend"], "les_qdrant")
        self.assertEqual(out["debug"]["status"], "ok")
        self.assertEqual(len(out["results"]), 1)

    def test_a_disabled_bridge_is_refused_not_replaced_by_lancedb(self):
        with _Config(_les_config(self.qdrant.url, enabled=False)):
            hits = _search(use_les_db=True)
        self.assertEqual(hits[0]["error_code"], "les_disabled")
        self.assertEqual(self.qdrant.requests, [])

    def test_no_section_at_all_is_refused_too(self):
        with _Config("storage:\n  lancedb_path: data/lancedb\n"):
            hits = _search(use_les_db=True)
        self.assertEqual(hits[0]["error_code"], "les_disabled")

    def test_a_qdrant_error_is_not_an_empty_answer(self):
        failing = _FakeQdrant(status=500)
        self.addCleanup(failing.stop)
        with _Config(_les_config(failing.url)):
            hits = _search(use_les_db=True)
        self.assertEqual(hits[0]["error_code"], "les_unavailable")
        self.assertEqual(hits[0]["status"], "blocked")

    def test_qdrant_that_is_not_running_is_refused(self):
        dead = _FakeQdrant()
        url = dead.url
        dead.stop()
        with _Config(_les_config(url)):
            hits = _search(use_les_db=True)
        self.assertEqual(hits[0]["error_code"], "les_unavailable")

    def test_an_embedder_failure_is_refused(self):
        from rag_server import tools

        with _Config(_les_config(self.qdrant.url)), \
                patch("embedder.client.get_embeddings", side_effect=OSError("down")):
            hits = tools.search_documents("q", use_les_db=True)
        self.assertEqual(hits[0]["error_code"], "les_embedding_failed")

    def test_the_bridge_reads_the_config_the_server_uses(self):
        from storage.les_qdrant_client import LesQdrantBridge

        with _Config(_les_config("http://127.0.0.1:1", enabled=True)):
            bridge = LesQdrantBridge(client=object())
        self.assertTrue(bridge.enabled)
        self.assertEqual(bridge.url, "http://127.0.0.1:1")


class ProxyTests(unittest.TestCase):
    def test_the_server_keeps_its_proxy_settings(self):
        from storage.les_qdrant_client import LesQdrantBridge

        proxies = {"HTTPS_PROXY": "http://proxy.example:3128", "HTTP_PROXY": "http://proxy.example:3128"}
        with patch.dict(os.environ, proxies), _Config(_les_config("http://127.0.0.1:6333")):
            LesQdrantBridge()
            self.assertEqual(os.environ.get("HTTPS_PROXY"), "http://proxy.example:3128")
            self.assertEqual(os.environ.get("HTTP_PROXY"), "http://proxy.example:3128")
            self.assertNotEqual(os.environ.get("NO_PROXY"), "*")

    def test_qdrant_itself_is_reached_without_the_proxy(self):
        qdrant = _FakeQdrant()
        self.addCleanup(qdrant.stop)
        # A proxy that does not exist: going through it would fail the search.
        proxies = {"HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
                   "NO_PROXY": "", "no_proxy": ""}
        with patch.dict(os.environ, proxies), _Config(_les_config(qdrant.url)):
            hits = _search(use_les_db=True)
        self.assertEqual(hits[0]["context_source"], "les_qdrant")


class ConfigExampleTests(unittest.TestCase):
    def test_the_example_documents_the_section_switched_off(self):
        import yaml

        cfg = yaml.safe_load(Path("config.example.yaml").read_text(encoding="utf-8"))
        self.assertIs(cfg["les_integration"]["enabled"], False)


if __name__ == "__main__":
    unittest.main()
