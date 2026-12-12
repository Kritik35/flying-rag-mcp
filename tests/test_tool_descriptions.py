"""The agent sees only the description and the schema (plan item 17).

A one-line description leaves the agent guessing when to call the tool and
what the answer means. Every reading tool says when to use it and which
neighbour to use instead.
"""
import unittest

from rag_server.tools import get_tool_definitions

READING_TOOLS = {
    "search_documents", "search_rules", "list_indexed", "locate_quote",
    "graph_neighbors", "extract_structured_values", "search_drawings",
    "sum_table_values", "get_table",
}


class ToolDescriptionTests(unittest.TestCase):
    def setUp(self):
        self.tools = {tool["name"]: tool for tool in get_tool_definitions()}

    def test_every_reading_tool_is_described_for_a_newcomer(self):
        for name in READING_TOOLS:
            with self.subTest(name=name):
                self.assertGreaterEqual(len(self.tools[name]["description"]), 200)

    def test_every_reading_tool_names_a_neighbour(self):
        for name in READING_TOOLS:
            others = READING_TOOLS - {name}
            with self.subTest(name=name):
                description = self.tools[name]["description"]
                self.assertTrue(any(other in description for other in others))

    def test_every_parameter_is_explained(self):
        for name in READING_TOOLS:
            for parameter, schema in self.tools[name]["inputSchema"]["properties"].items():
                with self.subTest(tool=name, parameter=parameter):
                    self.assertGreater(len(schema.get("description", "")), 15)

    def test_search_tells_the_agent_where_the_page_comes_from(self):
        description = self.tools["search_documents"]["description"]
        self.assertIn("locate_quote", description)
        self.assertIn("evidence_status", description)


if __name__ == "__main__":
    unittest.main()


class HiddenSearchKnobTests(unittest.TestCase):
    """alpha, use_cache and debug are for the operator, not for the agent."""

    def test_the_agent_does_not_see_the_internal_knobs(self):
        search = next(t for t in get_tool_definitions() if t["name"] == "search_documents")
        for knob in ("alpha", "use_cache", "debug"):
            self.assertNotIn(knob, search["inputSchema"]["properties"])

    def test_a_caller_that_passes_them_still_gets_them_through(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import patch
        from rag_server import server

        seen = {}

        def fake_search(**kwargs):
            seen.update(kwargs)
            return []

        params = SimpleNamespace(name="search_documents", arguments={
            "query": "x", "alpha": 0.3, "use_cache": False, "debug": True,
        })
        with patch.object(server, "search_documents", side_effect=fake_search):
            result = asyncio.run(server.handle_v2_call_tool(None, params))
        self.assertFalse(result.is_error)
        self.assertEqual((seen["alpha"], seen["use_cache"], seen["debug"]), (0.3, False, True))
