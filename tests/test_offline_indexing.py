"""Indexing reaches the end with no network at all.

The real indexer runs over a small corpus with every connection off this
machine refused, and with GEMINI_API_KEY and OPENROUTER_API_KEY set, as they
may be on an operator's machine for other tools. Only the embedding server is
reachable, as a local stub. The run must finish, index the text, record the
files it cannot read with a reason, and try no outside connection.

This needs the cl100k_base vocabulary without a download: bundled in
chunker/vocab/ (scripts/bundle_tiktoken_vocab.py) or already in tiktoken's
cache. Without it the test is skipped and says so.
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parent.parent


class _NoNetwork:
    LOCAL = {"127.0.0.1", "::1", "localhost"}

    def __init__(self):
        self.attempts: list = []
        self._real_connect = socket.socket.connect

    def __enter__(self):
        guard = self

        def connect(sock, address, *args, **kwargs):
            host = address[0] if isinstance(address, tuple) else address
            if str(host) not in guard.LOCAL:
                guard.attempts.append(address)
                raise ConnectionRefusedError(f"network blocked in test: {address}")
            return guard._real_connect(sock, address, *args, **kwargs)

        self._patch = patch.object(socket.socket, "connect", connect)
        self._patch.start()
        # A proxy in the environment would turn every outside call into a
        # loopback connection to the proxy and hide it from this guard.
        self._env = patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"})
        self._env.start()
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            os.environ.pop(name, None)
        return self

    def __exit__(self, *exc):
        self._env.stop()
        self._patch.stop()
        return False


def _vocab_loads_offline() -> bool:
    import tiktoken

    from chunker.vocab import use_bundled_vocab

    use_bundled_vocab()
    with _NoNetwork():
        try:
            tiktoken.get_encoding("cl100k_base")
            return True
        except Exception:
            return False


class OfflineIndexingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not _vocab_loads_offline():
            raise unittest.SkipTest(
                "cl100k_base cannot load without a download: run "
                "scripts/bundle_tiktoken_vocab.py to bundle it")

    def test_indexing_finishes_without_any_outside_connection(self):
        from tests.test_e2e_contracts import StubServer

        server = StubServer()
        server.serve_model("Qwen3-Embedding-0.6B-GGUF")
        self.addCleanup(server.stop)

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            corpus = tmp / "corpus"
            corpus.mkdir()
            (corpus / "sp60.txt").write_text(
                "# СП 60.13330 Отопление и вентиляция\n\n"
                "Скорость движения воздуха в воздуховодах не более 5 м/с. "
                "Расход приточного воздуха определяется расчетом.\n",
                encoding="utf-8")
            (corpus / "model.rvt").write_bytes(b"revit")
            (corpus / "plan.dwg").write_bytes(b"AC1032")

            cfg = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
            cfg["storage"]["lancedb_path"] = str(tmp / "lancedb")
            cfg["storage"]["metadata_db"] = str(tmp / "metadata.db")
            cfg["lemonade"]["base_url"] = server.base
            cfg.setdefault("indexing", {})["batch_cooldown_sec"] = 0
            cfg["indexing"].setdefault("thermal_control", {})["enabled"] = False
            cfg["oda"] = {"converter_path": str(tmp / "no-oda" / "ODAFileConverter.exe")}
            cfg.pop("rules_extraction", None)  # absent section: must mean "off"
            cfg.pop("vision_ocr", None)
            config_path = tmp / "config.yaml"
            config_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

            from embedder.client import _DEFAULT_PROVIDER

            env = {"FLYING_RAG_CONFIG": str(config_path), "FLYING_RAG_HOME": str(tmp),
                   "GEMINI_API_KEY": "test-gemini-key", "OPENROUTER_API_KEY": "test-openrouter-key"}
            with patch.dict(os.environ, env), \
                    patch.object(_DEFAULT_PROVIDER, "url", f"{server.base}/embeddings"), \
                    patch.object(_DEFAULT_PROVIDER, "model", "Qwen3-Embedding-0.6B-GGUF"), \
                    patch.object(sys, "argv", ["indexer.py", str(corpus), "--force"]), \
                    _NoNetwork() as net:
                import indexer

                try:
                    indexer.main()
                except SystemExit as exit_:
                    self.assertIn(exit_.code, (0, None), f"indexer exited with {exit_.code}")

            from storage.metadata_db import list_files

            files = {Path(r["source_path"]).name: r for r in list_files(tmp / "metadata.db")}

        self.assertEqual(net.attempts, [], "the indexer tried to reach the network")
        self.assertEqual(files["sp60.txt"]["status"], "indexed")
        self.assertGreater(files["sp60.txt"]["chunk_count"], 0)
        self.assertEqual(files["model.rvt"]["status"], "skipped_no_parser")
        self.assertEqual(files["model.rvt"]["chunk_count"], 0)
        self.assertEqual(files["plan.dwg"]["status"], "skipped_no_converter")
        self.assertEqual(files["plan.dwg"]["chunk_count"], 0)


if __name__ == "__main__":
    unittest.main()
