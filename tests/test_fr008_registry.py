import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from rag_server import tools


class UnavailableRegistryTests(unittest.TestCase):
    def search(self, db):
        with patch.object(tools, "_db_paths", return_value=(db.parent/"unused_lance", db)):
            return tools.search_documents("СП 44.555.2022 пункт 4.1", debug=True, use_cache=False)

    def test_missing_registry_is_a_backend_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/"missing.db"
            response = self.search(db)
            self.assertEqual(response["debug"]["error_code"], "metadata_unavailable")
            self.assertFalse(db.exists())

    def test_unreadable_registry_schema_returns_sanitized_backend_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/"wrong.db"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("create table other(value)")
            response = self.search(db)
            self.assertEqual(response["debug"]["error_code"], "metadata_unavailable")
            self.assertNotIn(str(db), str(response))

