import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from storage import vector_store as vs


class Builder:
    def __init__(self, row, fail=False):
        self.row = row
        self.fail = fail
    def limit(self, n): return self
    def where(self, *a, **kw): return self
    def to_list(self):
        if self.fail:
            raise OSError("fixture read failed")
        return [self.row]


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "metadata.db"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("create table parent_chunks(parent_id, source_path, parent_text); insert into parent_chunks values ('p','other.pdf','Other document text');")
        self.row = dict(chunk_id="c", parent_id="p", doc_id="d", text="Child", source_path="intended.pdf", file_name="intended.pdf", section="")
        self.trace = {}

    def search(self, alpha, text, fail=False):
        recorded = []
        def query(v, **kw):
            recorded.append(v)
            return Builder(self.row, fail)
        tbl = SimpleNamespace(search=query,list_indices=lambda:[SimpleNamespace(name="text_idx",index_type="FTS",columns=["text"],index_details={"with_position":False})])
        with patch.object(vs, "_get_table",return_value=(None,tbl)), patch.object(vs, "_apply_ann_params",side_effect=lambda q:q):
            hits = vs.search(self.path.parent,[1.,0.],alpha=alpha,query_text=text,trace=self.trace,meta_path=self.path)
        return hits, recorded

    def test_hydration_checks_parent_source(self):
        hits,_=self.search(1., "example")
        self.assertEqual(hits[0]["text"],"Child")
        self.assertEqual(self.trace["parent_hydration"]["source_mismatch"],1)

    def test_dense_read_failure_is_backend_error(self):
        hits,_=self.search(1.,"example",fail=True)
        self.assertEqual(hits,[])
        self.assertEqual(self.trace.get("status"),"error")

    def test_phrase_without_positions_uses_and_labels_lexical_fallback(self):
        hits,calls=self.search(0.,'"воздушный клапан"')
        self.assertEqual(calls,["воздушный клапан"])
        self.assertEqual(self.trace.get("lexical_match_mode"),"terms_without_positions")
        self.assertEqual(hits[0].get("lexical_match_mode"),"terms_without_positions")

