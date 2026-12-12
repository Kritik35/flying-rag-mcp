"""A reading agent sees a reading tool set (plan item 18)."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from rag_server import server
from rag_server.tools import ADMIN_TOOLS, configured_tool_set, enabled_tool_definitions


def _listed(tool_set):
    with patch("rag_server.tools.configured_tool_set", return_value=tool_set):
        result = asyncio.run(server.handle_list_tools(None, None))
    return {tool.name for tool in result.tools}


class ToolSetTests(unittest.TestCase):
    def test_the_default_is_the_reader_set(self):
        self.assertEqual(configured_tool_set({}), "reader")
        self.assertEqual(configured_tool_set({"mcp": {}}), "reader")
        self.assertEqual(configured_tool_set({"mcp": {"tool_set": " FULL "}}), "full")
        self.assertEqual(configured_tool_set({"mcp": {"tool_set": "everything"}}), "reader")

    def test_the_reader_set_leaves_out_reindexing_graph_and_rules(self):
        names = _listed("reader")
        self.assertFalse(names & ADMIN_TOOLS)
        self.assertIn("search_documents", names)
        self.assertIn("get_table", names)

    def test_the_full_set_lists_everything(self):
        self.assertTrue(ADMIN_TOOLS <= _listed("full"))

    def test_a_hidden_tool_answers_with_a_code(self):
        params = SimpleNamespace(name="reindex_path", arguments={"path": "x"})
        with patch("rag_server.tools.configured_tool_set", return_value="reader"):
            result = asyncio.run(server.handle_v2_call_tool(None, params))
        self.assertTrue(result.is_error)
        self.assertIn("tool_not_enabled", result.content[0].text)

    def test_an_admin_token_still_reaches_admin_tools_in_the_service(self):
        from rag_server.security import AUTH_ROLE_CTX, PERSISTENT_MODE_CTX
        tokens = [PERSISTENT_MODE_CTX.set(True), AUTH_ROLE_CTX.set("admin")]
        try:
            with patch("rag_server.tools.configured_tool_set", return_value="reader"):
                self.assertTrue(server._admin_tool_allowed("reindex_status"))
        finally:
            AUTH_ROLE_CTX.reset(tokens[1])
            PERSISTENT_MODE_CTX.reset(tokens[0])

    def test_a_read_token_does_not(self):
        from rag_server.security import AUTH_ROLE_CTX, PERSISTENT_MODE_CTX
        tokens = [PERSISTENT_MODE_CTX.set(True), AUTH_ROLE_CTX.set("read")]
        try:
            with patch("rag_server.tools.configured_tool_set", return_value="reader"):
                self.assertFalse(server._admin_tool_allowed("reindex_status"))
        finally:
            AUTH_ROLE_CTX.reset(tokens[1])
            PERSISTENT_MODE_CTX.reset(tokens[0])

    def test_the_example_config_names_the_reader_set(self):
        import yaml
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        cfg = yaml.safe_load((root / "config.example.yaml").read_text(encoding="utf-8"))
        self.assertEqual(configured_tool_set(cfg), "reader")
        self.assertEqual(len(enabled_tool_definitions("reader")) + len(ADMIN_TOOLS),
                         len(enabled_tool_definitions("full")))


if __name__ == "__main__":
    unittest.main()
