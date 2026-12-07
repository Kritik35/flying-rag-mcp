"""Сверка наблюдаемых папок с индексом — то, что наблюдатель не мог увидеть.

Наблюдатель знает только о событиях файловой системы, пока он работает.
Файл, изменённый, пока сервер был остановлен, и очередь, потерянная при
остановке, следа не оставляют: 7 декабря 2026 из 4 909 документов в
наблюдаемых папках в индексе не было 2 558, из них настоящих пропусков 2 101
(остальное — намеренно удалённые pdf-близнецы docx, см. dedup_plan).

Сверка проходит по корням из `watched_folders` и сравнивает каждый документ с
таблицей `files`:

- нет записи, запись незавершена (`reindexing`) или дата изменения на диске
  не та, что в индексе — в очередь на индексацию;
- запись есть, а файла нет — в очередь на удаление, но только если корень
  доступен и пропало не больше `max_delete_share` его документов: диск H:,
  не смонтированный при входе, не должен стереть весь норматив.

Индексатор сам пропускает файл с прежним SHA, так что лишняя постановка в
очередь стоит хеширования, а не переиндексации.
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

# Документы, которые корпус держит. Как в scripts/corpus_gap.py: py/json/dwg
# попадали в индекс случайно, и гоняться за ними — шум.
DOCUMENT_EXTENSIONS = frozenset({".pdf", ".docx", ".xlsx", ".xls", ".txt", ".csv", ".md"})
MTIME_TOLERANCE_SECONDS = 2.0
DEFAULT_MAX_DELETE_SHARE = 0.2
_INCOMPLETE = {"reindexing", "failed"}


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


@dataclass
class ReconcilePlan:
    to_index: list[Path] = field(default_factory=list)
    to_delete: list[Path] = field(default_factory=list)
    skipped_roots: list[str] = field(default_factory=list)
    held_deletes: dict[str, int] = field(default_factory=dict)
    excluded: int = 0

    def summary(self) -> str:
        parts = [f"index {len(self.to_index)}", f"delete {len(self.to_delete)}",
                 f"excluded {self.excluded}"]
        if self.skipped_roots:
            parts.append(f"unavailable roots {len(self.skipped_roots)}")
        if self.held_deletes:
            parts.append("deletes held " + ", ".join(
                f"{Path(r).name}: {n}" for r, n in self.held_deletes.items()))
        return "; ".join(parts)


def is_document(path: Path) -> bool:
    name = path.name
    if name.startswith(("~", ".")):
        return False
    return path.suffix.lower() in DOCUMENT_EXTENSIONS


def dedup_exclusions(data_dir: Path) -> set[str]:
    """Пути, удалённые из индекса намеренно (pdf-близнецы docx)."""
    excluded: set[str] = set()

    def walk(value):
        if isinstance(value, str):
            if ":\\" in value or value.startswith("\\\\") or value.startswith("/"):
                excluded.add(_norm(value))
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for plan in sorted(Path(data_dir).glob("dedup_plan*.json")):
        try:
            data = json.loads(plan.read_text(encoding="utf-8"))
        except Exception:
            continue
        # Only the side that was removed: each entry also names the kept copy.
        # scripts/dedup_sources.py writes {"plan": [{"keep": .., "drop": ..}]}.
        entries = data.get("plan", []) if isinstance(data, dict) else []
        for entry in entries:
            if isinstance(entry, dict):
                walk(entry.get("drop") or [])
    return excluded


def is_pdf_twin(path: Path) -> bool:
    """pdf рядом с docx того же имени: норматив держим в docx (чище текст)."""
    if path.suffix.lower() != ".pdf":
        return False
    return any(path.with_suffix(ext).exists() for ext in (".docx", ".doc"))


def _parse_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.timestamp()
    except ValueError:
        return None


def _indexed(meta_path: Path) -> dict[str, dict]:
    uri = Path(meta_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        rows = con.execute("SELECT source_path, modified_at, status FROM files").fetchall()
    finally:
        con.close()
    return {_norm(p): {"path": p, "modified_at": m, "status": s} for p, m, s in rows if p}


def _walk(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "lancedb"]
        for name in filenames:
            yield Path(dirpath) / name


def _order(paths: list[Path], priority: list[str]) -> list[Path]:
    """Priority substrings first (in their order), then smaller files first:
    more documents become searchable per night."""
    marks = [m.casefold() for m in priority or []]

    def key(path: Path):
        text = str(path).casefold()
        rank = next((i for i, m in enumerate(marks) if m in text), len(marks))
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        return rank, size

    return sorted(paths, key=key)


def plan(roots: Iterable[str | Path], meta_path: Path, *, data_dir: Path | None = None,
         max_delete_share: float = DEFAULT_MAX_DELETE_SHARE,
         priority: list[str] | None = None) -> ReconcilePlan:
    result = ReconcilePlan()
    indexed = _indexed(meta_path)
    excluded = dedup_exclusions(data_dir) if data_dir else set()

    for raw_root in roots:
        root = Path(raw_root)
        if not root.is_dir():
            result.skipped_roots.append(str(root))
            continue
        root_key = _norm(root)
        on_disk: set[str] = set()
        documents = [p for p in _walk(root) if is_document(p)]
        # Names outside service folders (a leading "_", like ПД_PDF/_originals):
        # a copy kept there of a document filed elsewhere is the same document.
        filed_names = {p.name.casefold() for p in documents
                       if not any(part.startswith("_") for part in p.relative_to(root).parts[:-1])}
        for path in documents:
            key = _norm(path)
            on_disk.add(key)
            in_service_dir = any(part.startswith("_") for part in path.relative_to(root).parts[:-1])
            if (key in excluded or is_pdf_twin(path)
                    or (in_service_dir and path.name.casefold() in filed_names)):
                result.excluded += 1
                continue
            rec = indexed.get(key)
            if rec is None or rec["status"] in _INCOMPLETE:
                result.to_index.append(path)
                continue
            stored = _parse_ts(rec["modified_at"])
            try:
                actual = path.stat().st_mtime
            except OSError:
                continue
            if stored is None or abs(actual - stored) > MTIME_TOLERANCE_SECONDS:
                result.to_index.append(path)

        under_root = [rec for key, rec in indexed.items()
                      if key.startswith(root_key + os.sep)]
        # A commit cut short (power loss, a killed indexer) leaves the file
        # marked `reindexing` whatever its format, .dwg included: redo it.
        for rec in under_root:
            if (rec["status"] in _INCOMPLETE and _norm(rec["path"]) not in on_disk
                    and Path(rec["path"]).exists()):
                result.to_index.append(Path(rec["path"]))
        gone = [Path(rec["path"]) for rec in under_root
                if _norm(rec["path"]) not in on_disk and not Path(rec["path"]).exists()]
        if not gone:
            continue
        if not on_disk or len(gone) > max_delete_share * max(1, len(under_root)):
            # A root that suddenly lost most of its files is more likely
            # unmounted or mid-sync than emptied on purpose.
            result.held_deletes[str(root)] = len(gone)
            continue
        result.to_delete.extend(gone)
    result.to_index = _order(result.to_index, priority or [])
    return result


def enqueue(result: ReconcilePlan, index_queue) -> None:
    """Поставить план в очередь наблюдателя с обычными приоритетами."""
    from parsers.dispatcher import should_defer
    from watcher.queue import IndexTask, Priority

    for path in result.to_delete:
        index_queue.push(IndexTask(priority=Priority.IMMEDIATE, path=path, action="delete"))
    for path in result.to_index:
        priority = Priority.DEFERRED if should_defer(path) else Priority.IMMEDIATE
        index_queue.push(IndexTask(priority=priority, path=path, action="reindex"))
