"""Read-only FTS admission and explicitly serialized maintenance for local LanceDB."""
from contextlib import closing
from pathlib import Path
import sqlite3


NAME = "text_idx"
COLUMN = "text"
LANGUAGE = "Russian"
# Persisted tokenizer contract from the Acer release (LanceDB 0.39.0).
DETAILS = {
    "lance_tokenizer": "text", "base_tokenizer": "simple", "language": LANGUAGE,
    "with_position": False, "max_token_length": 40, "lower_case": True,
    "stem": True, "remove_stop_words": True, "custom_stop_words": None,
    "ascii_folding": False, "min_ngram_length": 3, "max_ngram_length": 3,
    "prefix_only": False, "block_size": 128, "split_identifiers": False,
    "split_on_numerics": False, "preserve_original": False, "index_operators": False,
}


class FTSIndexError(RuntimeError):
    def __init__(self, code: str, detail: str):
        self.code = code
        super().__init__(f"{code}: {detail}")


def _open_table(path, dim):
    name = f"documents_{dim}"
    # The general vector-store helper creates missing tables. Admission must not.
    if not (path / (name + ".lance")).is_dir():
        raise FTSIndexError("FTS_TABLE_MISSING", name)
    try:
        import lancedb
        return lancedb.connect(path).open_table(name)
    except Exception as exc:
        raise FTSIndexError("FTS_METADATA_ERROR", str(exc)) from exc


def _check(table, *, allow_unindexed: bool = False):
    try:
        candidates = [i for i in table.list_indices()
                      if i.name == NAME or (i.index_type == "FTS" and COLUMN in i.columns)]
        if not candidates:
            raise FTSIndexError("FTS_MISSING", NAME)
        if len(candidates) != 1:
            raise FTSIndexError("FTS_CONFLICT", "ambiguous FTS index identity")
        index = candidates[0]
        if (index.name, index.index_type, index.columns) != (NAME, "FTS", [COLUMN]):
            raise FTSIndexError("FTS_CONFLICT", f"{index.name}: {index.index_type} {index.columns}")
        if not index.index_uuid or not isinstance(index.index_details, dict):
            raise FTSIndexError("FTS_METADATA_ERROR", "index identity or tokenizer metadata unavailable")
        if not DETAILS.keys() <= index.index_details.keys():
            raise FTSIndexError("FTS_METADATA_ERROR", "incomplete tokenizer metadata")
        if index.index_details != DETAILS:
            raise FTSIndexError("FTS_INCOMPATIBLE", f"tokenizer configuration: {index.index_details}")
        indexed, tail = index.num_indexed_rows, index.num_unindexed_rows
        if indexed is None or tail is None or min(indexed, tail) < 0 or indexed + tail != table.count_rows():
            raise FTSIndexError("FTS_METADATA_ERROR", "inconsistent row coverage")
        if tail and not allow_unindexed:
            raise FTSIndexError("FTS_STALE", f"{tail} rows outside the FTS index")
    except FTSIndexError:
        raise
    except Exception as exc:
        raise FTSIndexError("FTS_METADATA_ERROR", str(exc)) from exc

    try:
        # Exercise the native text index, even for a corpus without this word.
        table.search("РІРµРЅС‚РёР»СЏС†РёСЏ", query_type="fts", fts_columns=[COLUMN]).select(["_score"]).limit(1).to_list()
    except Exception as exc:
        raise FTSIndexError("FTS_READ_ERROR", str(exc)) from exc


def require_fts_index(path: Path, dim: int, *, allow_unindexed: bool = False) -> None:
    """Validate the FTS contract. Lance scans newly appended rows outside the index."""
    table = _open_table(path, dim)
    if allow_unindexed:
        _check(table, allow_unindexed=True)
    else:
        _check(table)


def maintain_fts_index(path: Path, dim: int, *, mode: str = "create") -> None:
    """Create missing FTS; refresh permits stale coverage, repair also permits incompatible/unreadable FTS."""
    allowed = {
        "create": {"FTS_MISSING"},
        "refresh": {"FTS_MISSING", "FTS_STALE"},
        "repair": {"FTS_MISSING", "FTS_STALE", "FTS_INCOMPATIBLE", "FTS_READ_ERROR"},
    }
    if mode == "force":
        permitted = allowed["repair"]
    elif mode in allowed:
        permitted = allowed[mode]
    else:
        raise ValueError(f"unknown FTS maintenance mode: {mode!r}")

    def needs_write(table):
        try:
            _check(table)
        except FTSIndexError as exc:
            if exc.code not in permitted:
                raise
            return True, exc.code != "FTS_MISSING"
        return mode == "force", True

    if not needs_write(_open_table(path, dim))[0]:
        return
    # A stable SQLite file gives cooperating writers an OS-released process lock.
    # Never unlink it: a waiter could otherwise lock a different file.
    try:
        connection = sqlite3.connect(path / ".fts-maintenance.sqlite", timeout=15)
    except sqlite3.Error as exc:
        raise FTSIndexError("FTS_LOCK_ERROR", str(exc)) from exc
    with closing(connection) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise FTSIndexError("FTS_LOCK_ERROR", str(exc)) from exc
        table = _open_table(path, dim)
        write, replace = needs_write(table)
        if write:
            try:
                table.create_fts_index(COLUMN, name=NAME, replace=replace, language=LANGUAGE,
                                       stem=True, remove_stop_words=True, ascii_folding=False)
            except Exception as exc:
                raise FTSIndexError("FTS_WRITE_ERROR", str(exc)) from exc
            require_fts_index(path, dim)
