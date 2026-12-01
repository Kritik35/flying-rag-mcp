"""Run against small local Lance tables; no production storage or embedding calls."""
from contextlib import closing
import multiprocessing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import lancedb
import numpy as np

from storage import fts_index
from storage.vector_store import _get_table, ensure_fts_index


def _racing_creator(path, barrier, results):
    """Make both writers observe FTS_MISSING before either can acquire the lock."""
    check = fts_index._check
    first = True

    def synchronize(table):
        nonlocal first
        try:
            return check(table)
        except fts_index.FTSIndexError:
            if first:
                first = False
                barrier.wait(timeout=25)
            raise

    try:
        with patch.object(fts_index, "_check", synchronize):
            ensure_fts_index(path, 16)
        results.put("ready")
    except Exception as exc:
        results.put(repr(exc))


class IndexLifecycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "lance"
        _, table = _get_table(self.path, 16)
        random = np.random.default_rng(7)
        rows = []
        for i in range(256):
            row = dict.fromkeys(table.schema.names, "")
            row.update(chunk_id=str(i), text="норма вентиляции", vector=random.normal(size=16).tolist())
            rows.append(row)
        table.add(rows)
        table.create_index(num_partitions=2, num_sub_vectors=2, num_bits=4, max_iterations=2)

    def table(self):
        return lancedb.connect(self.path).open_table("documents_16")

    def snapshot(self):
        t = self.table()
        return (t.version, t.count_rows(), sorted(
            (i.name, i.index_uuid, i.num_indexed_rows, i.num_unindexed_rows, i.index_details)
            for i in t.list_indices()))

    def test_repeated_ensure_and_admission_preserve_healthy_indices(self):
        self.assertTrue(ensure_fts_index(self.path, 16))
        original = self.snapshot()
        with patch.object(type(self.table()), "create_fts_index", side_effect=AssertionError("unexpected write")):
            for _ in range(2):
                self.assertTrue(ensure_fts_index(self.path, 16))
                fts_index.require_fts_index(self.path, 16)
        self.assertEqual(self.snapshot(), original)
        t = self.table()
        self.assertTrue(t.search("вентиляция", query_type="fts").limit(1).to_list())
        self.assertTrue(t.search([0.1]*16).limit(1).to_list())

    def test_cold_mcp_entrypoint_is_read_only(self):
        import sys
        from types import SimpleNamespace
        import main

        async def stdio():
            pass

        ensure_fts_index(self.path, 16)
        before = self.snapshot()
        cfg = {"storage": {"lancedb_path": str(self.path), "metadata_db": str(self.path.parent / "metadata.db")},
               "lemonade": {"base_url": "http://127.0.0.1:1"}}
        with (
            patch.object(main, "_cfg", return_value=cfg),
            patch.object(main, "start_single_watcher", return_value=None),
            patch.object(main, "_shutdown_watcher_runtime"),
            patch("embedder.client.check_connection", return_value=False),
            patch("embedder.client._DEFAULT_PROVIDER.get_dimension", return_value=16),
            patch.dict(sys.modules, {"rag_server.server": SimpleNamespace(run=stdio)}),
        ):
            main.main()
            main.main()
        self.assertEqual(before, self.snapshot())

    def test_missing_then_two_authorized_creators(self):
        before = self.snapshot()
        with self.assertRaisesRegex(fts_index.FTSIndexError, "FTS_MISSING"):
            fts_index.require_fts_index(self.path, 16)
        self.assertEqual(before, self.snapshot())
        self.assertFalse((self.path / ".fts-maintenance.sqlite").exists())
        ctx = multiprocessing.get_context("spawn")
        barrier, results = ctx.Barrier(2), ctx.Queue()
        children = [ctx.Process(target=_racing_creator, args=(self.path, barrier, results)) for _ in range(2)]
        try:
            for child in children:
                child.start()
            for child in children:
                child.join(55)
                self.assertEqual(child.exitcode, 0, "writer timed out or failed")
            self.assertEqual([results.get(timeout=3) for _ in children], ["ready", "ready"])
        finally:
            for child in children:
                if child.is_alive():
                    child.terminate()
                    child.join(5)
            results.close()
        self.assertEqual(self.table().version, before[0]+1)
        fts_index.require_fts_index(self.path, 16)

    def test_incompatible_fts_requires_explicit_repair(self):
        self.table().create_fts_index("text", language="English")
        before = self.snapshot()
        for action in [lambda: fts_index.require_fts_index(self.path, 16),
                       lambda: ensure_fts_index(self.path, 16, mode="refresh")]:
            with self.assertRaisesRegex(fts_index.FTSIndexError, "FTS_INCOMPATIBLE"):
                action()
        self.assertEqual(before, self.snapshot())
        ensure_fts_index(self.path, 16, mode="repair")
        accepted = self.snapshot()
        self.assertEqual(accepted[0], before[0]+1)
        fts_index.require_fts_index(self.path, 16)
        self.assertEqual(accepted, self.snapshot())
        ensure_fts_index(self.path, 16, mode="force")
        self.assertEqual(self.table().version, accepted[0]+1)

    def test_unreadable_metadata_never_authorizes_a_write(self):
        before = self.snapshot()
        with patch.object(type(self.table()), "list_indices", side_effect=OSError("metadata unavailable")):
            for fn in [lambda: fts_index.require_fts_index(self.path, 16),
                       lambda: ensure_fts_index(self.path, 16, mode="force")]:
                with self.assertRaisesRegex(fts_index.FTSIndexError, "FTS_METADATA_ERROR"):
                    fn()
        self.assertEqual(before, self.snapshot())

    def test_failed_fts_probe_is_reported_and_does_not_fall_back(self):
        ensure_fts_index(self.path, 16)
        before = self.snapshot()
        with patch.object(type(self.table()), "search", side_effect=OSError("unreadable inverted lists")) as search:
            with self.assertRaisesRegex(fts_index.FTSIndexError, "FTS_READ_ERROR"):
                fts_index.require_fts_index(self.path, 16)
            self.assertEqual(search.call_count, 1)
            self.assertEqual(search.call_args.kwargs["query_type"], "fts")
        self.assertEqual(before, self.snapshot())

    def test_watcher_admission_searches_unindexed_tail_without_rebuilding(self):
        ensure_fts_index(self.path, 16)
        t = self.table()
        row = t.search().limit(1).to_list()[0]
        row.update(text="zygomorphic singularity", chunk_id="fresh")
        t.add([row])
        before = self.snapshot()
        fts_index.require_fts_index(self.path, 16, allow_unindexed=True)
        hits = self.table().search("zygomorphic", query_type="fts").limit(1).to_list()
        self.assertEqual(hits[0]["chunk_id"], "fresh")
        self.assertEqual(self.snapshot(), before)

    def test_stale_refresh_only_touches_fts(self):
        ensure_fts_index(self.path, 16)
        t = self.table()
        t.add(t.search().limit(1).to_list())
        before = self.snapshot()
        with self.assertRaisesRegex(fts_index.FTSIndexError, "FTS_STALE"):
            fts_index.require_fts_index(self.path, 16)
        self.assertEqual(before, self.snapshot())
        ensure_fts_index(self.path, 16, mode="refresh")
        fts_index.require_fts_index(self.path, 16)
        after = self.snapshot()
        self.assertEqual(after[1], before[1])
        self.assertEqual(after[2][1], before[2][1])  # vector_idx, including coverage and UUID

    def test_failed_write_releases_lock(self):
        with patch.object(type(self.table()), "create_fts_index", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(fts_index.FTSIndexError, "FTS_WRITE_ERROR"):
                ensure_fts_index(self.path, 16)
        with closing(sqlite3.connect(self.path / ".fts-maintenance.sqlite", timeout=0)) as probe:
            probe.execute("BEGIN IMMEDIATE")
        ensure_fts_index(self.path, 16)
        fts_index.require_fts_index(self.path, 16)

    def test_foreign_index_name_collision_cannot_be_replaced(self):
        self.table().create_fts_index("file_name", name="text_idx")
        before = self.snapshot()
        with self.assertRaisesRegex(fts_index.FTSIndexError, "FTS_CONFLICT"):
            ensure_fts_index(self.path, 16, mode="force")
        self.assertEqual(before, self.snapshot())

    def test_missing_table_is_not_created(self):
        absent = self.path.parent / "absent"
        with self.assertRaisesRegex(fts_index.FTSIndexError, "FTS_TABLE_MISSING"):
            fts_index.require_fts_index(absent, 16)
        self.assertFalse(absent.exists())
