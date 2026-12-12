"""search_rules closes its SQLite connection (from bfee0c6).

`with sqlite3.connect(...) as conn` commits and does not close. On Windows an
open connection locks metadata.db until the garbage collector gets to it.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rag_server import tools


class SearchRulesClosesTests(unittest.TestCase):
    def test_the_connection_is_closed_after_the_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "metadata.db"
            with sqlite3.connect(meta) as setup:
                setup.execute("CREATE TABLE engineering_rules (rule_text TEXT, subject TEXT, parameter TEXT)")
            setup.close()
            opened = []
            real_connect = sqlite3.connect

            class Tracked(sqlite3.Connection):
                closed_by_caller = False

                def close(self):
                    self.closed_by_caller = True
                    super().close()

            def connect(*args, **kwargs):
                conn = real_connect(*args, factory=Tracked, **kwargs)
                opened.append(conn)
                return conn

            with mock.patch.object(tools, "_db_paths", return_value=(None, meta)), \
                    mock.patch("sqlite3.connect", side_effect=connect):
                self.assertEqual(tools.search_rules("скорость"), [])
            self.assertTrue(opened)
            self.assertTrue(all(conn.closed_by_caller for conn in opened))


if __name__ == "__main__":
    unittest.main()
