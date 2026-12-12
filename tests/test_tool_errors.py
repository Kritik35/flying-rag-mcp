"""An agent can only fix a call it understands.

Plan item 15: execution errors keep their meaning (paths and secrets removed),
come back with isError: true, and carry the same error_code / status / action
shape as a blocked search. An unknown tool is an error, not a result.
"""
import asyncio
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rag_server import server


def _call(name, arguments):
    params = SimpleNamespace(name=name, arguments=arguments)
    return asyncio.run(server.handle_v2_call_tool(None, params))


def _payload(result):
    return json.loads(result.content[0].text)


class ToolErrorTests(unittest.TestCase):
    def test_a_tool_message_reaches_the_agent_with_is_error(self):
        with patch.object(server, "_dispatch", return_value={"error": "Table not found: ОВ3"}):
            result = _call("get_table", {"source_like": "ОВ3"})
        self.assertTrue(result.is_error)
        self.assertEqual(_payload(result)["error"], "Table not found: ОВ3")

    def test_a_path_in_the_message_is_removed_but_the_message_stays(self):
        secret = str(Path.cwd() / "private" / "metadata.db")
        with patch.object(server, "_dispatch",
                          return_value={"error": f"Metadata DB not found: {secret}"}):
            result = _call("extract_structured_values", {"label": "Расход"})
        self.assertTrue(result.is_error)
        self.assertNotIn(secret, result.content[0].text)
        self.assertEqual(_payload(result)["error"], "Metadata DB not found: [redacted-path]")

    def test_a_secret_in_the_message_is_removed(self):
        with patch.object(server, "_dispatch",
                          return_value={"error": "provider refused api_key=sk-12345 for the call"}):
            result = _call("search_documents", {"query": "x"})
        self.assertNotIn("sk-12345", result.content[0].text)
        self.assertIn("provider refused", _payload(result)["error"])

    def test_a_path_the_redaction_cannot_bound_still_fails_closed(self):
        with patch.object(server, "_dispatch",
                          return_value={"error": "cannot open /data/corpus/private while scanning"}):
            result = _call("list_indexed", {})
        self.assertTrue(result.is_error)
        self.assertEqual(_payload(result)["error"], "internal_error")

    def test_an_unknown_tool_is_an_error_with_a_code_and_an_action(self):
        result = _call("no_such_tool", {})
        self.assertTrue(result.is_error)
        payload = _payload(result)
        self.assertEqual(payload["error_code"], "unknown_tool")
        self.assertEqual(payload["status"], "error")
        self.assertIn("tools/list", payload["action"])

    def test_a_missing_argument_names_the_argument(self):
        # The legacy path has no schema check, so the dispatcher raises KeyError.
        result = asyncio.run(server._execute_call_tool("get_table", {}))
        self.assertEqual(result["error_code"], "missing_argument")
        self.assertIn("source_like", result["error"])

    def test_a_bad_value_says_what_was_wrong(self):
        with patch.object(server, "_dispatch", side_effect=ValueError("top_k must be a number")):
            result = _call("search_documents", {"query": "x"})
        self.assertTrue(result.is_error)
        payload = _payload(result)
        self.assertEqual(payload["error_code"], "invalid_argument")
        self.assertIn("top_k must be a number", payload["error"])

    def test_a_crash_keeps_its_kind_and_loses_its_path(self):
        secret = str(Path.cwd() / "private" / "index.lance")
        with patch.object(server, "_dispatch", side_effect=OSError(f"lance file missing: {secret}")):
            result = _call("search_documents", {"query": "x"})
        self.assertTrue(result.is_error)
        self.assertNotIn(secret, result.content[0].text)
        payload = _payload(result)
        self.assertEqual(payload["error_code"], "tool_failed")
        self.assertEqual(payload["error"], "OSError: lance file missing: [redacted-path]")
        self.assertNotIn("Traceback", result.content[0].text)

    def test_a_blocked_search_is_an_error_in_both_shapes(self):
        from rag_server.tools import blocked_result
        for debug in (False, True):
            blocked = blocked_result("les_unavailable", "Qdrant is not reachable",
                                     "Start Qdrant", debug=debug)
            with patch.object(server, "_dispatch", return_value=blocked):
                result = _call("search_documents", {"query": "x"})
            self.assertTrue(result.is_error, debug)

    def test_a_forbidden_reindex_has_the_same_shape(self):
        from rag_server.security import AUTH_ROLE_CTX, PERSISTENT_MODE_CTX, SERVICE_MUTATIONS_CTX
        tokens = [PERSISTENT_MODE_CTX.set(True), SERVICE_MUTATIONS_CTX.set(True),
                  AUTH_ROLE_CTX.set("read")]
        try:
            with patch("rag_server.tools.configured_tool_set", return_value="full"):
                result = server._dispatch("reindex_path", {"path": "x"})
        finally:
            AUTH_ROLE_CTX.reset(tokens[2])
            SERVICE_MUTATIONS_CTX.reset(tokens[1])
            PERSISTENT_MODE_CTX.reset(tokens[0])
        self.assertEqual(result["error_code"], "forbidden")
        self.assertTrue(server._is_error_result(result))

    def test_ordinary_results_are_not_errors(self):
        healthy = [
            [{"text": "Расход воздуха 1200 м3/ч", "file_name": "ОВ.pdf"}],
            [],
            {"results": [], "retrieval": {"parent_hydration": {"error": ""}}},
            {"jobs": [{"status": "failed", "error": "parser crashed"}]},
            {"summary": {"total_files": 0}, "files": [], "hint": ""},
            [{"info": "Graph is empty. Reindex files to build graph."}],
        ]
        for item in healthy:
            self.assertFalse(server._is_error_result(item), item)

    def test_a_healthy_call_has_no_error_flag(self):
        with patch.object(server, "_dispatch", return_value=[{"text": "ok", "file_name": "a.pdf"}]):
            result = _call("search_documents", {"query": "x"})
        self.assertFalse(result.is_error)


if __name__ == "__main__":
    unittest.main()
