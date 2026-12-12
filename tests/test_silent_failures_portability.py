"""Failures that used to pass in silence, and code that assumed Windows.

- a parser that cannot load, a .rvt without its module and a DWG without ODA
  are recorded as skipped with the reason and no fragments, not as empty files
  or as an error message indexed as drawing text;
- the tiktoken vocabulary can come from the repository;
- reindex_path starts its child on any OS;
- a folder filter finds the folder however the path is spelled.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


class _Config:
    def __init__(self, text: str):
        self.text = text

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name) / "config.yaml"
        path.write_text(self.text, encoding="utf-8")
        self._env = patch.dict(os.environ, {"FLYING_RAG_CONFIG": str(path)})
        self._env.start()
        return Path(self.tmp.name)

    def __exit__(self, *exc):
        self._env.stop()
        self.tmp.cleanup()
        return False


class ParserAvailabilityTests(unittest.TestCase):
    def test_a_missing_parser_module_raises_skip_with_the_reason(self):
        from parsers.dispatcher import SkipFile, get_parser

        parser = get_parser(Path("model.rvt"))  # parsers.bim_rvt does not exist
        self.assertIsNotNone(parser)
        with self.assertRaises(SkipFile) as ctx:
            parser(Path("model.rvt"))
        self.assertEqual(ctx.exception.status, "skipped_no_parser")
        self.assertIn("parsers.bim_rvt", ctx.exception.reason)

    def test_an_import_error_inside_a_parser_is_a_skip_too(self):
        from parsers import dispatcher

        with patch.object(dispatcher.importlib, "import_module",
                          side_effect=ImportError("No module named 'docx'")):
            parser = dispatcher.get_parser(Path("a.docx"))
        with self.assertRaises(dispatcher.SkipFile) as ctx:
            parser(Path("a.docx"))
        self.assertIn("docx", ctx.exception.reason)

    def test_an_unknown_type_is_still_not_handled(self):
        from parsers.dispatcher import get_parser

        self.assertIsNone(get_parser(Path("photo.jpg")))


class DwgTests(unittest.TestCase):
    def _dwg(self, tmp: Path) -> Path:
        path = tmp / "план.dwg"
        path.write_bytes(b"AC1032")
        return path

    def test_without_oda_the_file_is_skipped_not_indexed_as_a_message(self):
        from parsers import bim_dwg
        from parsers.dispatcher import SkipFile

        with _Config("oda:\n  converter_path: /nowhere/ODAFileConverter.exe\n") as tmp:
            with self.assertRaises(SkipFile) as ctx:
                bim_dwg.parse(self._dwg(tmp))
        self.assertEqual(ctx.exception.status, "skipped_no_converter")
        self.assertIn("oda.converter_path", ctx.exception.reason)

    def test_the_converter_path_comes_from_config(self):
        from parsers import bim_dwg

        with _Config("oda:\n  converter_path: /opt/oda/ODAFileConverter\n"):
            self.assertEqual(bim_dwg.oda_path(), Path("/opt/oda/ODAFileConverter"))
        with _Config("embedding:\n  model: x\n"):
            self.assertEqual(bim_dwg.oda_path(), bim_dwg.DEFAULT_ODA_PATH)

    def test_a_failed_conversion_is_a_skip(self):
        from parsers import bim_dwg
        from parsers.dispatcher import SkipFile

        with _Config("embedding:\n  model: x\n") as tmp:
            converter = tmp / "oda"
            converter.write_text("")
            with patch.object(bim_dwg, "oda_path", return_value=converter), \
                    patch.object(bim_dwg.subprocess, "run",
                                 side_effect=subprocess.CalledProcessError(1, "oda")):
                with self.assertRaises(SkipFile) as ctx:
                    bim_dwg.parse(self._dwg(tmp))
        self.assertEqual(ctx.exception.status, "skipped_unreadable")

    def test_an_unreadable_dxf_is_a_skip_not_text(self):
        from parsers import bim_dwg
        from parsers.dispatcher import SkipFile

        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "x.dxf"
            bad.write_text("not a dxf", encoding="utf-8")
            with self.assertRaises(SkipFile) as ctx:
                bim_dwg._read_dxf(bad)
        self.assertEqual(ctx.exception.status, "skipped_unreadable")

    def test_mtext_is_read_without_formatting_codes(self):
        import ezdxf

        from parsers import bim_dwg

        doc = ezdxf.new()
        msp = doc.modelspace()
        msp.add_mtext(r"{\fArial|b1;ОВ3}\PВентиляция")
        msp.add_text("Т1")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.dxf"
            doc.saveas(path)
            text = bim_dwg._read_dxf(path)
        self.assertIn("ОВ3", text)
        self.assertIn("Вентиляция", text)
        self.assertIn("Т1", text)
        self.assertNotIn(r"\P", text)
        self.assertNotIn("Arial", text)


class SkippedFilesInReindexStatusTests(unittest.TestCase):
    def test_skipped_files_and_reasons_are_listed_from_the_job_log(self):
        from rag_server import tools

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "reindex_job1.log"
            log_path.write_text("", encoding="utf-8")
            err = Path(tmp) / "reindex_job1.err.log"
            line = json.dumps({"file": "model.rvt", "status": "skipped_no_parser",
                               "reason": "parser parsers.bim_rvt.parse unavailable"},
                              ensure_ascii=False)
            err.write_text(
                "[indexer] [1/2] SKIPPED model.rvt: parser unavailable\n"
                f"[indexer] SKIPPED_FILE {line}\n"
                "[indexer] DONE chunks=3 skipped=1 errors=0 time=1s unreadable=1\n",
                encoding="utf-8")
            skipped = tools._skipped_files({"log_path": str(log_path)})
        self.assertEqual(skipped, [{"file": "model.rvt", "status": "skipped_no_parser",
                                    "reason": "parser parsers.bim_rvt.parse unavailable"}])

    def test_reindex_status_carries_the_list(self):
        from rag_server import tools

        job = {"job_id": "j", "status": "completed", "log_path": "/nowhere/reindex_j.log"}
        with patch.object(tools, "_db_paths", return_value=(Path("l"), Path("m"))), \
                patch("storage.metadata_db.list_reindex_jobs", return_value=[job]), \
                patch.object(tools, "_skipped_files", return_value=[{"file": "a.dwg"}]):
            out = tools.reindex_status()
        self.assertEqual(out["jobs"][0]["skipped_files"], [{"file": "a.dwg"}])


class BundledVocabTests(unittest.TestCase):
    def test_the_bundled_file_is_used_when_present(self):
        from chunker import vocab

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TIKTOKEN_CACHE_DIR", None)
            folder = Path(tmp).resolve()
            (folder / vocab.CACHE_NAME).write_bytes(b"x")
            with patch.object(vocab, "VOCAB_DIR", folder):
                self.assertTrue(vocab.use_bundled_vocab())
                self.assertEqual(os.environ["TIKTOKEN_CACHE_DIR"], str(folder))

    def test_an_explicit_cache_dir_is_left_alone(self):
        from chunker import vocab

        with patch.dict(os.environ, {"TIKTOKEN_CACHE_DIR": "/operator/choice"}):
            vocab.use_bundled_vocab()
            self.assertEqual(os.environ["TIKTOKEN_CACHE_DIR"], "/operator/choice")

    def test_the_cache_name_is_the_one_tiktoken_looks_for(self):
        import hashlib

        from chunker import vocab

        self.assertEqual(vocab.CACHE_NAME, "9b5ad71b2ce5302211f9c61530b329a4922fc6a4")
        self.assertEqual(
            vocab.CACHE_NAME,
            hashlib.sha1(vocab.CL100K_URL.encode()).hexdigest())

    @unittest.skipUnless(
        (Path(__file__).resolve().parent.parent / "chunker" / "vocab"
         / "9b5ad71b2ce5302211f9c61530b329a4922fc6a4").is_file(),
        "cl100k_base is not bundled yet: run scripts/bundle_tiktoken_vocab.py")
    def test_the_bundled_file_is_the_real_vocabulary(self):
        import hashlib

        from chunker import vocab

        self.assertEqual(hashlib.sha256(vocab.bundled_path().read_bytes()).hexdigest(),
                         vocab.CL100K_SHA256)


class ReindexPathPortabilityTests(unittest.TestCase):
    def test_creationflags_are_windows_only(self):
        from rag_server import tools

        popen = MagicMock()
        popen.return_value.pid = 4242
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "doc.txt"
            target.write_text("x", encoding="utf-8")
            with patch.object(tools, "_db_paths", return_value=(Path(tmp) / "l", Path(tmp) / "m.db")), \
                    patch.object(tools, "_cfg", return_value={"watched_folders": [str(Path(tmp).resolve())]}), \
                    patch.object(tools, "ROOT", Path(tmp)), \
                    patch("subprocess.Popen", popen), \
                    patch("storage.metadata_db.create_reindex_job"):
                out = tools.reindex_path(str(target))
        self.assertNotEqual(out.get("status"), "error", out)
        self.assertTrue(popen.called, "reindex_path never started the indexer")
        flags = popen.call_args.kwargs["creationflags"]
        self.assertEqual(flags, getattr(subprocess, "CREATE_NO_WINDOW", 0))


class FolderFilterTests(unittest.TestCase):
    PATHS = [
        "D:\\Проекты\\4БА\\ОВ\\спецификация.pdf",
        "D:\\Проекты\\4БАЗА\\АР\\план.pdf",
        "D:\\Проекты\\100%_готово\\отчёт.pdf",
        "D:\\Проекты\\1000-готово\\отчёт.pdf",
    ]

    def _table(self, tmp):
        import lancedb
        import pyarrow as pa

        db = lancedb.connect(tmp)
        return db.create_table("t", pa.table({"source_path": self.PATHS}))

    def _found(self, table, folder):
        from storage.path_filter import lance_where

        return sorted(table.search().where(lance_where(folder)).to_arrow()["source_path"].to_pylist())

    def test_one_folder_however_it_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = self._table(tmp)
            spellings = ["D:\\Проекты\\4БА\\", "D:/Проекты/4БА/", "d:/проекты/4ба/", "\\4ба\\"]
            for folder in spellings:
                self.assertEqual(self._found(table, folder), [self.PATHS[0]], folder)
            # A bare name is a substring, as before: it also matches 4БАЗА.
            self.assertEqual(self._found(table, "4ба"), sorted(self.PATHS[:2]))

    def test_percent_and_underscore_are_literal(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = self._table(tmp)
            self.assertEqual(self._found(table, "100%_готово"), [self.PATHS[2]])

    def test_a_quote_cannot_break_the_condition(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = self._table(tmp)
            self.assertEqual(self._found(table, "x' OR '1'='1"), [])

    def test_a_full_file_path_matches_that_file_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = self._table(tmp)
            self.assertEqual(self._found(table, "d:/проекты/4ба/ов/СПЕЦИФИКАЦИЯ.pdf"), [self.PATHS[0]])

    def test_list_files_uses_the_same_rule(self):
        from storage.metadata_db import init_db, list_files, upsert_file

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "m.db"
            init_db(db)
            for p in self.PATHS:
                upsert_file(db, p, Path(p).name, "pdf", "sha", "c", "m", 1)
            found = [r["source_path"] for r in list_files(db, folder_filter="d:/проекты/4ба/")]
        self.assertEqual(found, [self.PATHS[0]])


class ParentSourceSpellingTests(unittest.TestCase):
    """A parent chunk is served when its stored path names the same file.

    The parser stores the resolved path and the indexer the path it walked to.
    On Windows the two can differ (an 8.3 short name, letter case, the other
    separator), and every result then fell back to its child chunk.
    """

    def _search(self, parent_source: str, child_source: str):
        import sqlite3
        from contextlib import closing
        from types import SimpleNamespace

        from storage import vector_store as vs

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        meta = Path(tmp.name) / "metadata.db"
        with closing(sqlite3.connect(meta)) as db:
            db.execute("create table parent_chunks(parent_id, source_path, parent_text)")
            db.execute("insert into parent_chunks values ('p', ?, 'Parent text')", (parent_source,))
            db.commit()
        row = dict(chunk_id="c", parent_id="p", doc_id="d", text="Child",
                   source_path=child_source, file_name="a.pdf", section="")

        class Builder:
            def limit(self, n): return self
            def where(self, *a, **kw): return self
            def to_list(self): return [row]

        tbl = SimpleNamespace(search=lambda *a, **kw: Builder(), list_indices=lambda: [])
        trace = {}
        with patch.object(vs, "_get_table", return_value=(None, tbl)), \
                patch.object(vs, "_apply_ann_params", side_effect=lambda q: q):
            hits = vs.search(meta.parent, [1.0, 0.0], alpha=1.0, query_text="",
                             trace=trace, meta_path=meta)
        return hits, trace["parent_hydration"]

    def test_the_other_separator_and_case_still_hydrate(self):
        hits, hydration = self._search(r"D:\Проекты\4БА\a.pdf", "d:/проекты/4ба/a.pdf")
        self.assertEqual(hits[0]["text"], "Parent text")
        self.assertEqual(hydration["source_mismatch"], 0)

    def test_two_names_for_one_folder_still_hydrate(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        real = Path(tmp.name) / "real"
        real.mkdir()
        (real / "a.pdf").write_bytes(b"x")
        alias = Path(tmp.name) / "alias"
        try:
            os.symlink(real, alias, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("this system does not allow a folder link here")
        hits, hydration = self._search(str(alias / "a.pdf"), str((real / "a.pdf").resolve()))
        self.assertEqual(hits[0]["text"], "Parent text")
        self.assertEqual(hydration["source_mismatch"], 0)

    def test_another_file_is_still_refused(self):
        hits, hydration = self._search(r"D:\Docs\other.pdf", r"D:\Docs\a.pdf")
        self.assertEqual(hits[0]["text"], "Child")
        self.assertEqual(hydration["source_mismatch"], 1)


if __name__ == "__main__":
    unittest.main()
