"""The reconcile scan finds what the watcher could not see.

On 2026-12-07, 2 101 documents in the watched folders were missing from the
index: files changed while the server was down, and a deferred queue lost at
every stop. The scan compares the folders with `files` at start and nightly.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from watcher import reconcile  # noqa: E402


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "docs"
        self.root.mkdir()
        self.meta = self.base / "metadata.db"
        with closing(sqlite3.connect(self.meta)) as con:
            con.execute("CREATE TABLE files (source_path TEXT PRIMARY KEY, modified_at TEXT, status TEXT)")
            con.commit()

    def tearDown(self):
        self._tmp.cleanup()

    def _file(self, name: str, text: str = "x") -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _record(self, path: Path, modified: float | None = None, status: str = "indexed"):
        if modified is None:
            modified = path.stat().st_mtime if path.exists() else 0.0
        with closing(sqlite3.connect(self.meta)) as con:
            con.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?)",
                        (str(path), _iso(modified), status))
            con.commit()

    def _plan(self, **kw):
        return reconcile.plan([self.root], self.meta, data_dir=self.base, **kw)

    def test_missing_changed_and_unfinished_documents_are_queued(self):
        missing = self._file("new.pdf")
        current = self._file("same.docx")
        self._record(current)
        changed = self._file("changed.xlsx")
        self._record(changed, modified=changed.stat().st_mtime - 3600)
        unfinished = self._file("half.pdf")
        self._record(unfinished, status="reindexing")
        self._file("~$open.docx")      # Office lock file
        self._file("drawing.dwg")      # not a document the corpus keeps

        plan = self._plan()

        self.assertEqual(sorted(p.name for p in plan.to_index),
                         ["changed.xlsx", "half.pdf", "new.pdf"])
        self.assertEqual(plan.to_delete, [])

    def test_an_interrupted_commit_of_any_format_is_redone(self):
        # Power loss on 2026-12-07 left a .dwg marked `reindexing`; .dwg is
        # not in the scan's document list, so it was never picked up again.
        drawing = self._file("plan.dwg")
        self._record(drawing, status="reindexing")
        done = self._file("other.dwg")
        self._record(done)

        plan = self._plan()

        self.assertEqual([p.name for p in plan.to_index], ["plan.dwg"])

    def test_pdf_twins_and_dedup_drops_are_not_requeued(self):
        self._file("СП 60.docx")
        self._record(self.root / "СП 60.docx")
        self._file("СП 60.pdf")                       # twin of a docx
        dropped = self._file("old/ГОСТ 1.pdf")         # removed by dedup
        (self.base / "dedup_plan_2026-09-01.json").write_text(json.dumps(
            {"plan": [{"document": "ГОСТ 1", "keep": {"source_path": "elsewhere.docx"},
                       "drop": [{"source_path": str(dropped)}]}]}), encoding="utf-8")

        plan = self._plan()

        self.assertEqual(plan.to_index, [])
        self.assertEqual(plan.excluded, 2)

    def test_a_deleted_document_is_queued_for_removal(self):
        for i in range(10):
            self._record(self._file(f"d{i}.pdf"))
        gone = self.root / "d0.pdf"
        gone.unlink()

        plan = self._plan()

        self.assertEqual(plan.to_delete, [gone])

    def test_a_root_that_lost_most_files_holds_its_deletions(self):
        # An unmounted drive or a sync in progress must not wipe the corpus.
        paths = [self._file(f"d{i}.pdf") for i in range(10)]
        for p in paths:
            self._record(p)
        for p in paths[:6]:
            p.unlink()

        plan = self._plan()

        self.assertEqual(plan.to_delete, [])
        self.assertEqual(plan.held_deletes, {str(self.root): 6})

    def test_an_unavailable_root_is_reported_not_emptied(self):
        self._record(self.root / "a.pdf")
        plan = reconcile.plan([self.base / "missing-drive"], self.meta, data_dir=self.base)
        self.assertEqual(plan.skipped_roots, [str(self.base / "missing-drive")])
        self.assertEqual(plan.to_delete, [])

    def test_copies_in_service_folders_of_filed_documents_are_skipped(self):
        # ПД_PDF/_originals keeps the sources of documents filed in РАЗДЕЛ N;
        # indexing both made one document count as two.
        self._file("РАЗДЕЛ 12/02-2021-011-ГТР.pdf")
        self._file("_originals/02-2021-011-ГТР.pdf")
        self._file("_originals/unique-source.pdf")
        plan = self._plan()
        self.assertEqual(sorted(str(p.relative_to(self.root)) for p in plan.to_index),
                         sorted([str(Path("РАЗДЕЛ 12/02-2021-011-ГТР.pdf")),
                                 str(Path("_originals/unique-source.pdf"))]))

    def test_priority_roots_first_then_smaller_files(self):
        self._file("НТД/big.pdf", "x" * 5000)
        self._file("НТД/small.pdf", "x")
        self._file("ПД/doc.pdf", "x" * 3000)
        plan = self._plan(priority=["ПД"])
        self.assertEqual([p.name for p in plan.to_index], ["doc.pdf", "small.pdf", "big.pdf"])

    def test_enqueue_uses_watcher_priorities(self):
        import main
        from watcher.queue import Priority
        small = self._file("note.txt")
        big = self._file("plan.pdf")
        gone = self.root / "old.pdf"
        plan = reconcile.ReconcilePlan(to_index=[small, big], to_delete=[gone])
        q = main.CoalescingIndexQueue()
        reconcile.enqueue(plan, q)
        tasks = {t.path.name: t for t in list(q._tasks)}
        self.assertEqual(tasks["old.pdf"].action, "delete")
        self.assertEqual(tasks["old.pdf"].priority, Priority.IMMEDIATE)
        self.assertEqual(tasks["note.txt"].priority, Priority.IMMEDIATE)
        self.assertEqual(tasks["plan.pdf"].priority, Priority.DEFERRED)


if __name__ == "__main__":
    unittest.main()
