# -*- coding: utf-8 -*-
"""Deterministic table aggregation (sum/count) over engineering tables.

Ported from Л.Е.С. table_query (ADR-11: LLM decides WHAT to count, Python counts
HOW MUCH — the model never touches arithmetic). Difference: flying-rag does not
keep a per-row Parquet store (raw_tables is unused), so we re-parse the SOURCE
file (xlsx/pdf/docx) on demand and aggregate over ALL rows — not top-k text
chunks. Summing top-k retrieved text is exactly why plain RAG miscounts (it sees
only part of the rows). Here the total is VERIFIED against the full table.

Public entrypoint: sum_table_values(subject, ...).
"""
from __future__ import annotations

import math
import re
import sqlite3
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).parent.parent

# header text -> unified field (deterministic, order matters: name before amount_mat)
_COLUMN_PATTERNS = [
    ("pos", ("№", "номер", "поз", "п/п")),
    ("name", ("наименование", "наимен", "работ", "оборудован", "материал", "ресурс", "объект")),
    ("section", ("раздел", "глава", "этап")),
    ("amount_mat", ("стоимость материал", "материалы, руб", "сумма материал")),
    ("amount_work", ("оплата труда", "стоимость работ", "зп", "сумма работ")),
    ("work_done", ("выполнено", "отчёт", "отчет")),
    ("price", ("цена", "стоимость ед", "единичная", "расцен")),
    ("amount", ("сумма", "итого", "всего", "стоимость")),
    ("qty_per_unit", ("расход", "на единицу")),
    ("qty", ("кол-во", "колич", "количество", "объем", "объём", "масса", "площад", "qty")),
    ("unit", ("ед.изм", "ед. изм", "единица", "изм.", "ед.")),
    ("code", ("шифр", "код", "артикул")),
    ("mark", ("марка", "тип", "модель")),
]

_NUMERIC_FIELDS = {
    "amount": ("сумм", "стоимост", "итого", "руб", "затрат"),
    "qty": ("колич", "кол-во", "объем", "объём", "сколько", "метр", "погон", "масса", "вес", "площад"),
    "price": ("цен", "расцен"),
    "amount_mat": ("материал",),
    "amount_work": ("работ", "труд"),
    "work_done": ("выполнено",),
}

_QUERY_TOKENS = ("сумм", "итого", "посчитай", "сколько", "колич", "кол-во",
                 "объем", "объём", "стоимост", "цена", "всего", "общая", "общий",
                 "общее", "метраж", "масса", "сосчитай", "подсчитай")

_STOPWORDS = {
    "сумма", "сумму", "суммарно", "итого", "посчитай", "сосчитай", "подсчитай",
    "сколько", "какая", "какой", "какие", "найди", "покажи", "общая", "общую",
    "общий", "общее", "общие", "всего", "все", "всех", "по", "для", "про", "в",
    "на", "из", "и", "или", "руб", "рублей", "штук", "шт", "метров", "метраж",
    "стоимость", "стоимости", "количество", "кол-во", "объем", "объём", "цена",
    "площадь", "площади", "площадью", "суммарная", "суммарный", "суммарное",
    "масса", "массы", "вес", "веса", "погонных", "погонный",
}


def _to_number(value: Any) -> Optional[float]:
    """Russian-aware numeric coercion: '15 030,72' / '1 234.56' / '1.234,5' -> float."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    s = str(value).strip()
    if not s:
        return None
    s = s.replace("\xa0", " ").replace(" ", " ")
    # keep first numeric token (allow spaces as thousands, . and , as separators)
    m = re.search(r"-?\d[\d \.,]*\d|-?\d", s)
    if not m:
        return None
    tok = m.group(0).replace(" ", "")
    if "." in tok and "," in tok:
        # last separator is the decimal one
        if tok.rfind(",") > tok.rfind("."):
            tok = tok.replace(".", "").replace(",", ".")
        else:
            tok = tok.replace(",", "")
    elif "," in tok:
        tok = tok.replace(",", ".")
    elif tok.count(".") > 1:                     # 1.234.567 -> thousands
        tok = tok.replace(".", "")
    try:
        number = float(tok)
        return number if math.isfinite(number) else None
    except ValueError:
        return None


# Заголовок в ведомости по ГОСТ 21.110 переносится по слогам: «Обозна-\nчение»,
# «Наимено-\nвание». Склейка переноса обязана произойти до сопоставления, иначе
# от заголовка остаётся половина слова.
def _normalise_header(text: Any) -> str:
    s = re.sub(r"-\s*\n\s*", "", str(text if text is not None else ""))
    return re.sub(r"\s+", " ", s).strip().casefold()


# Точные соответствия проверяются ДО подстрочных: сокращения ГОСТ коротки и
# многозначны. «Обозначение» в ведомости — это позиция, а в спецификации
# заголовок «Тип, марка, обозначение документа, опросного листа» — это марка;
# подстрочное правило спутало бы их и сломало разбор .xlsx, который работает.
_EXACT_HEADERS = {
    "кол.": "qty",
    "кол": "qty",
    "кол-во": "qty",
    "количество": "qty",
    "обозначение": "pos",
    "обозначение системы": "pos",
    "поз.": "pos",
    "поз": "pos",
    "позиция": "pos",
    "марка": "mark",
    "тип": "mark",
    # «Тип (наименование)» в ведомости — это модель оборудования. Подстрочное
    # правило видит в нём «наимен» и отдаёт колонке name, где уже лежит
    # обслуживаемое помещение, — марка теряется, а вместе с ней возможность
    # найти позицию по модели.
    "тип (наименование)": "mark",
    "тип (наименование) оборудования": "mark",
    "примечание": "skip",
    "масса ед., кг": "skip",
}


# «Тип», «марка», «модель» — только отдельным словом и без единицы измерения в
# заголовке. Подстрока ловила «электродвигатель тип, В» (в марку уходило
# напряжение 230), «перекрытий типов N 1…, дБ» (уровень шума) и «Типоразмер».
_MARK_WORD = re.compile(r"(?<!\w)(тип|марка|модель)(?!\w)")
_UNIT_IN_HEADER = re.compile(
    r",\s*(в|вт|квт|а|гц|дб|дба|мм|см|м|кг|т|па|кпа|%|°c|об/мин|м3/ч|л/с|ч)\s*$"
    r"|(?<!\w)(дб|квт|вт|гц)(?!\w)")


def _is_mark_header(norm: str) -> bool:
    return bool(_MARK_WORD.search(norm)) and not _UNIT_IN_HEADER.search(norm)


def _map_columns(headers: list[str]) -> dict[int, str]:
    """Map column index -> unified field."""
    mapping: dict[int, str] = {}
    for idx, header in enumerate(headers):
        norm = _normalise_header(header)
        if norm in _EXACT_HEADERS:
            mapping[idx] = _EXACT_HEADERS[norm]
            continue
        field = "skip"
        for candidate, hints in _COLUMN_PATTERNS:
            if any(hint in norm for hint in hints):
                if candidate == "mark" and not _is_mark_header(norm):
                    continue
                field = candidate
                break
        mapping[idx] = field
    return mapping


def _repair_mark(row: dict[str, Any]) -> dict[str, Any]:
    """Drop a cached `mark` taken from a column that is not a mark column.

    Rows cached before the header rule was tightened still carry them; the
    raw row says which column the value came from.
    """
    mark = row.get("mark")
    raw = row.get("raw_row")
    if mark in (None, "") or not isinstance(raw, dict):
        return row
    sources = [h for h, v in raw.items()
               if v is not None and str(v).strip() == str(mark).strip()]
    if sources and not any(_normalise_header(h) in _EXACT_HEADERS
                           or _is_mark_header(_normalise_header(h)) for h in sources):
        row = dict(row)
        row.pop("mark", None)
    return row


def _is_blank_row(row: list) -> bool:
    return not any(v is not None and str(v).strip() for v in row)


def _filled(row: list) -> list:
    return [v for v in row if v is not None and str(v).strip()]


def _is_section_title(row: list) -> bool:
    """Одна заполненная ячейка на широкой строке — заголовок раздела ведомости.

    В ведомости по ГОСТ 21.110 разделы («Отопительные агрегаты», «Воздушно-
    тепловые завесы») идут объединённой ячейкой во всю ширину. Считая их
    обычной строкой, разбор склеивает разные разделы в один и теряет то
    единственное место, где написано, что это за оборудование: в самих строках
    стоят «КЭВ-200П512W» и «У-02.8.1», слова «завеса» там нет.
    """
    if len(row) < 3:
        return False
    filled = _filled(row)
    if len(filled) != 1:
        return False
    title = str(filled[0]).strip()
    # Заголовок раздела — короткая строка в одну строку. Штамп листа тоже
    # состоит из одиночных широких ячеек, но там адрес объекта на три строки и
    # реквизиты заказчика; приняв их за раздел, разбор съедал весь лист.
    return 4 <= len(title) <= 80 and chr(10) not in title


def _is_numbering_row(row: list) -> bool:
    """Строка «1 | 2 | 3 | …» — требование ГОСТ к оформлению, а не данные.

    Она же служит надёжной границей: всё выше неё до заголовка — ярусы шапки,
    всё ниже — позиции.
    """
    values = [str(v).strip() for v in _filled(row)]
    if len(values) < 3 or not all(v.isdigit() for v in values):
        return False
    numbers = [int(v) for v in values]
    # Ряд начинается с единицы и строго возрастает, но подряд идти не обязан:
    # лист `10.05,10.06_ХОВС ПДВ` сделан из шаблона, из которого удалили
    # колонки, и нумерация в нём «1 2 3 4 7 9 10 11 12». Требование строгого
    # ряда подряд оставляло такой лист вовсе без границы шапки — и без строк.
    if numbers[0] != 1:
        return False
    return all(b > a for a, b in zip(numbers, numbers[1:]))


def _merge_header_tiers(tiers: list[list]) -> list[str]:
    """Склеить ярусы шапки в одно имя на колонку.

    «Вентилятор» + «L м3/ч» -> «Вентилятор L м3/ч». Без склейки нижний ярус
    теряется, а именно в нём стоят единицы и величины.
    """
    width = max((len(t) for t in tiers), default=0)
    headers = []
    for c in range(width):
        parts = []
        for tier in tiers:
            if c < len(tier) and tier[c] is not None and str(tier[c]).strip():
                part = _normalise_header(tier[c])
                if part and part not in parts:
                    parts.append(part)
        headers.append(" ".join(parts) if parts else f"col_{c}")
    return headers


def _find_header_row(grid: list[list], max_scan: int = 25) -> int:
    """Pick the row that most looks like a header (many short text cells)."""
    best_row, best_score = 0, 0
    for i in range(min(max_scan, len(grid))):
        row = grid[i]
        non_empty = sum(1 for v in row if v is not None and str(v).strip())
        text_cells = sum(1 for v in row if isinstance(v, str) and len(str(v).strip()) > 1)
        score = text_cells * 2 + non_empty
        if score > best_score:
            best_score, best_row = score, i
    return best_row


# Единицы измерения из спецификаций. Колонка, где такие слова стоят в
# большинстве непустых ячеек, — это колонка единиц, а число справа от неё —
# количество. Признак из содержимого, а не из позиции: сводные спецификации
# выгружаются из подбора без строки заголовков вообще.
_UNIT_WORDS = {"шт", "шт.", "м", "м2", "м²", "м3", "м³", "мм", "кг", "т",
               "компл", "компл.", "к-т", "пог.м", "п.м", "л", "%"}
_HEADERLESS_MIN_ROWS = 3


def _looks_like_unit(value: Any) -> bool:
    return str(value or "").strip().casefold().rstrip(".") in {
        u.rstrip(".") for u in _UNIT_WORDS}


def _has_header(grid: list[list]) -> bool:
    """Есть ли в первых строках строка заголовков, а не строка данных.

    Одного опознанного слова мало: в строке спецификации «Ридан» и «шт.»
    опознаются как колонки, и сводная спецификация без шапки принималась за
    таблицу с шапкой — первая строка данных уходила в заголовок, а строк не
    оставалось вовсе. Заголовок отличается от данных тем, что состоит из
    подписей: опознаны минимум две колонки, и меньше половины ячеек — числа
    или единицы измерения.
    """
    for row in grid[:8]:
        if _is_blank_row(row) or _is_section_title(row):
            continue
        cells = _filled(row)
        if not cells:
            continue
        mapped = _map_columns([str(v).strip() if v is not None else "" for v in row])
        if len(set(mapped.values())) < 2:
            continue
        valueish = sum(1 for v in cells
                       if _to_number(v) is not None or _looks_like_unit(v))
        if valueish * 2 < len(cells):
            return True
    return False


def _infer_columns(grid: list[list]) -> dict[int, str]:
    """Назначение колонок по содержимому, когда шапки нет.

    `PR-RD-HV1-С-00-СО-03.xlsx` — сводная спецификация оборудования ОВ1 — и
    `PR-RD-HV2-С-00-СО (ПДВ).xlsx` с 4001 строкой разбирались в ноль строк
    именно из-за этого: данные идут с нулевой строки, колонки только
    позиционные. Двенадцать из пятидесяти пяти xlsx в индексе такие.

    Выводится минимум, который можно проверить: колонка единиц — по словам,
    количество — число справа от неё, наименование — самая длинная текстовая
    колонка. Остальное остаётся в `raw_row`, где его видно.
    """
    data = [r for r in grid if not _is_blank_row(r) and not _is_section_title(r)]
    if len(data) < _HEADERLESS_MIN_ROWS:
        return {}
    width = max(len(r) for r in data)

    unit_col = None
    best_units = 0
    for c in range(width):
        cells = [r[c] for r in data if c < len(r) and str(r[c] or "").strip()]
        if not cells:
            continue
        units = sum(1 for v in cells if _looks_like_unit(v))
        if units > best_units and units >= max(2, len(cells) // 2):
            unit_col, best_units = c, units
    if unit_col is None:
        return {}

    qty_col = None
    for c in range(unit_col + 1, width):
        cells = [r[c] for r in data if c < len(r) and str(r[c] or "").strip()]
        if not cells:
            continue
        if sum(1 for v in cells if _to_number(v) is not None) >= max(2, len(cells) // 2):
            qty_col = c
            break
    if qty_col is None:
        return {}

    name_col, best_len = None, 0
    for c in range(width):
        if c in (unit_col, qty_col):
            continue
        cells = [str(r[c]).strip() for r in data
                 if c < len(r) and str(r[c] or "").strip()]
        # Колонка наименований заполнена почти в каждой позиции. Без этого
        # условия на листе ПДВ побеждала col_0 с ОДНОЙ ячейкой в сто знаков:
        # по средней длине она обошла 3824 настоящих наименования, и
        # наименование исчезло из всех строк разом.
        if len(cells) * 2 < len(data):
            continue
        avg = sum(len(v) for v in cells) / len(cells)
        if avg > best_len and avg >= 6:
            name_col, best_len = c, avg
    if name_col is None:
        return {}

    return {name_col: "name", unit_col: "unit", qty_col: "qty"}


def _rows_from_grid(grid: list[list]) -> list[dict[str, Any]]:
    """Разобрать сетку в строки, разделяя её на разделы.

    Раньше сетка считалась одной таблицей с одной строкой-шапкой. На листе по
    ГОСТ это давало мусор: `sum_table_values(subject='КЭВ', op='count')`
    отвечал 17 при тринадцати позициях и возвращал строки без единого поля —
    со статусом VERIFIED. Разбор .xlsx с одной шапкой не меняется: там нет ни
    заголовков разделов, ни строки нумерации, и ветка остаётся прежней.
    """
    if not grid:
        return []

    out: list[dict[str, Any]] = []
    section: str | None = None
    headers: list[str] | None = None
    colmap: dict[int, str] = {}
    i, n = 0, len(grid)

    while i < n:
        if _is_blank_row(grid[i]):
            i += 1
            continue
        if _is_section_title(grid[i]):
            section = str(_filled(grid[i])[0]).strip()
            i += 1
            continue

        # Строка нумерации колонок, требуемая ГОСТ, — надёжная граница шапки:
        # всё от начала блока до неё есть ярусы заголовка, всё ниже — позиции.
        # Искать шапку «лучшей строкой» здесь нельзя: строка данных с длинными
        # названиями набирает больше очков, чем настоящий заголовок, и разбор
        # уезжает в середину таблицы.
        numbering = None
        for k in range(i, min(i + 8, n)):
            if _is_numbering_row(grid[k]):
                numbering = k
                break

        if numbering is not None and numbering > i:
            headers = _merge_header_tiers(
                [r for r in grid[i:numbering] if not _is_blank_row(r)]
            )
            colmap = _map_columns(headers)
            data_start = numbering + 1
        elif headers is None and not _has_header(grid):
            # Шапки нет вовсе: колонки выводятся по содержимому, данные идут
            # с текущей строки. Без этой ветки разбор брал за заголовок первую
            # строку данных, не опознавал ни одной колонки и возвращал пустоту.
            inferred = _infer_columns(grid)
            if not inferred:
                return out
            width = max(len(r) for r in grid)
            headers = [f"col_{c}" for c in range(width)]
            colmap = inferred
            data_start = i
        elif headers is None:
            hdr_start = i + _find_header_row(grid[i:])
            headers = [str(v).strip() if v is not None else f"col_{c}"
                       for c, v in enumerate(grid[hdr_start])]
            colmap = _map_columns(headers)
            data_start = hdr_start + 1
        else:
            # Шапка уже известна и повторять её незачем. В спецификации .xlsx
            # заголовок один на всю таблицу, а разделы («Воздухозабор ВЗ-2-1»)
            # идут ниже него: выводя шапку заново в каждом разделе, разбор брал
            # за заголовок первую попавшуюся строку данных и терял всё —
            # 13 060 строк превращались в две.
            data_start = i
        j = data_start
        while j < n and not _is_section_title(grid[j]):
            row = grid[j]
            j += 1
            if _is_blank_row(row) or _is_numbering_row(row):
                continue
            rec: dict[str, Any] = {"raw_row": {}}
            if section:
                rec["section"] = section
            for c, val in enumerate(row):
                header = headers[c] if c < len(headers) else f"col_{c}"
                rec["raw_row"][header] = val
                field = colmap.get(c, "skip")
                if field == "skip":
                    continue
                if field in ("name", "unit", "pos", "code", "mark", "section"):
                    if val is not None and str(val).strip():
                        rec.setdefault(field, str(val).strip())
                else:
                    num = _to_number(val)
                    if num is not None:
                        rec.setdefault(field, num)
            # Строка, из которой не удалось достать ни одного поля, — это не
            # позиция ведомости. Возвращать её со статусом VERIFIED опаснее,
            # чем не возвращать вовсе.
            if [k for k in rec if k not in ("raw_row", "section")]:
                rec["_line"] = j  # строка в исходной сетке, с 1
                out.append(rec)
        i = j

    return out

def _tables_from_xlsx(path: Path, max_rows_per_sheet: int = 100000) -> list[list[list]]:
    import openpyxl
    grids = []
    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    for ws in wb.worksheets:
        grid = []
        for row in ws.iter_rows(values_only=True):   # fast streaming read
            grid.append(list(row))
            if len(grid) >= max_rows_per_sheet:
                break
        if len(grid) >= 2:
            grids.append(grid)
    wb.close()
    return grids


def _tables_from_pdf(path: Path, max_pages: int = 400, max_tables: int = 4000) -> list[list[list]]:
    # PyMuPDF (fitz) find_tables first — fast & robust enough for 100-180MB
    # engineering PDFs where pdfplumber stalls/OOMs. Fallback to pdfplumber.
    grids: list[list[list]] = []
    try:
        import fitz
        doc = fitz.open(str(path))
        try:
            for i, page in enumerate(doc):
                if i >= max_pages or len(grids) >= max_tables:
                    break
                try:
                    finder = page.find_tables()
                except Exception:
                    continue
                for t in getattr(finder, "tables", []):
                    try:
                        grid = t.extract()
                    except Exception:
                        continue
                    if grid and len(grid) >= 2:
                        grids.append(grid)
        finally:
            doc.close()
        if grids:
            return grids
    except Exception:
        pass
    try:
        import pdfplumber
        with pdfplumber.open(str(path)) as pdf:
            for page in pdf.pages[:min(max_pages, 60)]:
                for tbl in page.extract_tables() or []:
                    if tbl and len(tbl) >= 2:
                        grids.append(tbl)
    except Exception:
        pass
    return grids


def _tables_from_docx(path: Path) -> list[list[list]]:
    import docx
    grids = []
    for t in docx.Document(str(path)).tables:
        grid = [[cell.text for cell in row.cells] for row in t.rows]
        if len(grid) >= 2:
            grids.append(grid)
    return grids


def _tables_from_csv(path: Path) -> list[list[list]]:
    import csv as _csv

    # sniff delimiter (ru CSV often uses ';'); tolerant decode
    for enc in ("utf-8-sig", "cp1251", "utf-8"):
        try:
            text = path.read_text(encoding=enc)
            break
        except Exception:
            text = None
    if text is None:
        return []
    sample = text[:4096]
    try:
        dialect = _csv.Sniffer().sniff(sample, delimiters=";,\t|")
        delim = dialect.delimiter
    except Exception:
        delim = ";" if sample.count(";") >= sample.count(",") else ","
    grid = [row for row in _csv.reader(text.splitlines(), delimiter=delim)]
    return [grid] if len(grid) >= 2 else []


def _extract_rows(path: Path) -> list[dict[str, Any]]:
    suffix = path.suffix.lower()
    try:
        if suffix in (".xlsx", ".xlsm", ".xls"):
            grids = _tables_from_xlsx(path)
        elif suffix == ".pdf":
            grids = _tables_from_pdf(path)
        elif suffix in (".docx",):
            grids = _tables_from_docx(path)
        elif suffix in (".csv", ".tsv"):
            grids = _tables_from_csv(path)
        else:
            return []
    except Exception:
        return []
    rows: list[dict[str, Any]] = []
    for number, grid in enumerate(grids, 1):
        for rec in _rows_from_grid(grid):
            rec["_table"] = number  # таблица в порядке разбора: лист, таблица страницы
            rows.append(rec)
    return rows


# ── file resolution via metadata.db ────────────────────────────────────────

def _meta_db() -> Path:
    """Путь к metadata.db из той конфигурации, которую выбрал общий резолвер.

    Здесь стоял безусловный `open(ROOT / "config.yaml")` мимо
    `FLYING_RAG_CONFIG`, и проверочный прогон во временном хранилище всё равно
    читал боевую базу.
    """
    from config_loader import load_config

    cfg = load_config() or {}
    return ROOT / cfg.get("storage", {}).get("metadata_db", "data/metadata.db")


_TABLE_EXT = (".xlsx", ".xlsm", ".xls", ".pdf", ".docx", ".csv", ".tsv")


def _resolve_files(subject: str, source_like: Optional[str], dataset: Optional[str],
                   max_files: int) -> tuple[list[str], list[dict[str, Any]]]:
    """Файлы для разбора и перечень изданий, отложенных как копии.

    Отбор копий возвращается наружу, а не остаётся внутри: двойной счёт виден
    по величине итога, а недосчитанный документ не виден никак, и единственный
    способ его заметить — прочитать, что именно было отложено.
    """
    db = _meta_db()
    if not db.exists():
        return [], []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    try:
        dataset_where = " AND dataset = ?" if dataset else ""
        dataset_params = [dataset] if dataset else []
        if source_like:
            base_params = [f"%{source_like}%"] + dataset_params
            rows = con.execute(
                f"SELECT source_path FROM files WHERE source_path LIKE ?{dataset_where} "
                "ORDER BY source_path",
                base_params,
            ).fetchall()
            all_files = [r[0] for r in rows]
            files = []
            kws = _keywords(subject)
            if kws:
                like = " OR ".join("pc.parent_text LIKE ?" for _ in kws)
                params = [f"%{source_like}%"] + dataset_params + [f"%{k}%" for k in kws]
                q = (
                    "SELECT DISTINCT f.source_path "
                    "FROM files f "
                    "JOIN parent_chunks pc ON pc.source_path = f.source_path "
                    f"WHERE f.source_path LIKE ?{dataset_where} AND ({like})"
                    " ORDER BY f.source_path"
                )
                files = [r[0] for r in con.execute(q, params).fetchall()]
            seen = set(files)
            files.extend(f for f in all_files if f not in seen)
        else:
            kws = _keywords(subject)
            files = []
            if kws:
                # files whose table text mentions the subject (target the right doc)
                like = " OR ".join("parent_text LIKE ?" for _ in kws)
                params = [f"%{k}%" for k in kws]
                if dataset:
                    q = (
                        "SELECT DISTINCT pc.source_path "
                        "FROM parent_chunks pc "
                        "JOIN files f ON f.source_path = pc.source_path "
                        f"WHERE ({like}) AND f.dataset = ?"
                    )
                    params.append(dataset)
                else:
                    q = (
                        f"SELECT DISTINCT source_path FROM parent_chunks WHERE {like} "
                        "ORDER BY source_path"
                    )
                files = [r[0] for r in con.execute(q, params).fetchall()]
            if not files:
                if dataset:
                    rows = con.execute(
                        "SELECT source_path FROM files WHERE dataset = ? ORDER BY source_path",
                        (dataset,),
                    ).fetchall()
                else:
                    rows = con.execute("SELECT source_path FROM files ORDER BY source_path").fetchall()
                files = [r[0] for r in rows]
    finally:
        con.close()
    out = [f for f in files if str(f).lower().endswith(_TABLE_EXT)]
    return _one_file_per_document(out)[:max_files], _copy_groups(out)


# Спецификация лежит в корпусе и как .xlsx, и как .pdf одного и того же
# документа. Складывая обе, инструмент удваивал ответ: по ОВ2-С-00-СО выходило
# 169 214 при верных 81 511 — и удваивал молча, показывая оба файла в
# `sources`. Из копий берётся одна, и предпочтение у формата, где таблица
# хранится ячейками: в .xlsx разбор совпал с независимым подсчётом до копейки
# (4149 строк, 81 511.01), в .pdf те же данные разъезжаются на 4863 строки.
_FORMAT_RANK = {".xlsx": 0, ".xlsm": 1, ".xls": 2, ".csv": 3, ".tsv": 4,
                ".docx": 5, ".pdf": 6}
_COPY_SUFFIX = __import__("re").compile(r"[\s_]*\(\d+\)$")
# Номер изменения в конце обозначения: «…-СО-06», «…-10.03-04». По корпусу срез
# этого хвоста склеивает 247 групп, и в каждой это издания одного листа; групп,
# где под общим ключом оказались бы разные документы, среди них нет. Год в
# обозначении нормы («ГОСТ 12.1.019-2017») — четыре цифры, под шаблон не
# подходит.
_ISSUE_SUFFIX = __import__("re").compile(r"-\d{2}$")


def _document_key(path: str) -> str:
    """Личность документа: имя без номера копии и без номера изменения.

    Сравнение имён целиком стоило вдвое завышенной суммы. 4 сентября в корпус
    легло новое издание ведомости `PR-RD-HV2-С-00-СО` — без суффикса вообще,
    рядом с июньским `…-СО-06`. Ключи разошлись, обе ведомости сложились, и
    воздуховод дал 161 673.83 вместо сверенных с openpyxl 81 511.01.
    """
    name = _COPY_SUFFIX.sub("", Path(path).stem.strip().casefold()).strip()
    return _ISSUE_SUFFIX.sub("", name).strip()


def _mtime(path: str) -> float:
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return 0.0


def _issue_rank(path: str) -> tuple[float, int, int]:
    """Чем свежее издание, тем больше кортеж. Для sorted(reverse=True).

    Решает дата изменения файла, а не номер: сентябрьское издание вышло без
    суффикса, и по номеру победило бы июньское `-06`. Номер остаётся вторым
    признаком — на случай, когда даты совпали, как у `-04` и `-06` от 2 июня.
    Последним идёт формат: в .xlsx таблица хранится ячейками, и разбор совпал
    с независимым подсчётом до копейки, а тот же документ в .pdf разъезжается.
    """
    stem = _COPY_SUFFIX.sub("", Path(path).stem.strip().casefold()).strip()
    match = _ISSUE_SUFFIX.search(stem)
    issue = int(match.group(0)[1:]) if match else 0
    rank = _FORMAT_RANK.get(Path(path).suffix.lower(), 99)
    return (_mtime(path), issue, -rank)


def _copy_groups(files: list[str]) -> list[dict[str, Any]]:
    """Какие файлы отложены как издания одного документа и какой взят вместо них.

    Отбор сам по себе верен, но молчащий отбор — это потеря данных, которую
    нельзя заметить: двойной счёт виден по величине, недосчитанный документ не
    виден никак. Поэтому отложенные файлы называются в ответе.
    """
    groups: dict[str, list[str]] = {}
    for f in files:
        groups.setdefault(_document_key(f), []).append(f)

    out: list[dict[str, Any]] = []
    for members in groups.values():
        if len(members) < 2:
            continue
        ordered = sorted(members, key=_issue_rank, reverse=True)
        out.append({"used": ordered[0], "set_aside": ordered[1:]})
    return out


def _one_file_per_document(files: list[str]) -> list[str]:
    best: dict[str, str] = {}
    order: list[str] = []
    for f in files:
        key = _document_key(f)
        if key not in best:
            best[key] = f
            order.append(key)
        elif _issue_rank(f) > _issue_rank(best[key]):
            best[key] = f
    return [best[k] for k in order]


# ── selection / filtering (ported) ─────────────────────────────────────────

# Inline parse cap: a query must never hang on a huge PDF. Giants past this size
# are only populated by the offline build_table_parquet runner (per-file isolated).
_INLINE_PDF_MAX_MB = 30.0


def _rows_for_file(fp: str) -> list[dict[str, Any]]:
    """Parquet-first: read pre-parsed rows if present (fast), else parse the
    source once and lazily persist for next time. Huge un-backfilled PDFs are
    skipped inline (return []) so an MCP query can never hang on a giant."""
    try:
        from rag_server import table_parquet as tp
        if tp.has_parquet(fp):
            return [_repair_mark(r) for r in tp.read_parquet_rows(fp)]
        p = Path(fp)
        if p.suffix.lower() == ".pdf":
            try:
                if p.stat().st_size / (1024 * 1024) > _INLINE_PDF_MAX_MB:
                    return []  # giant — must be pre-backfilled offline
            except OSError:
                pass
        rows = _extract_rows(p)
        if rows and tp.is_enabled():
            try:
                tp.write_parquet(fp, rows)
            except Exception:
                pass
        return rows
    except Exception:
        return _extract_rows(Path(fp))


def _looks_like_table_query(q: str) -> bool:
    ql = q.casefold()
    return any(t in ql for t in _QUERY_TOKENS)


def _select_field(question: str, explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    q = question.casefold()
    # measures/counts win first (avoids 'суммарная' falsely scoring the amount col)
    if re.search(r"площад|объ[ёе]м|метр|погон|масс|вес|колич|кол-во|сколько", q):
        return "qty"
    if "материал" in q:
        return "amount_mat"
    if re.search(r"работ|труд", q) and re.search(r"стоимост|сумм|руб", q):
        return "amount_work"
    if re.search(r"стоимост|цен|расцен|затрат|руб", q):
        return "amount"
    if re.search(r"\bсумм", q) and "суммарн" not in q:
        return "amount"
    return "qty"


def _keywords(question: str) -> list[str]:
    toks = re.findall(r"[0-9A-Za-zА-Яа-яЁё][0-9A-Za-zА-Яа-яЁё.\-х/]{1,}", question.casefold())
    kept = [t for t in toks if t not in _STOPWORDS and not t.isdigit() and len(t) >= 2]
    # Предмет запроса склоняется, строки ведомости — нет. Срезается окончание
    # только у запроса: «завеса» -> «завес» находит «завесы» в заголовке
    # раздела, а «воздуховод» и «клапан» не меняются и дают прежние итоги.
    return [_subject_stem(t) for t in kept]


def _row_text(row: dict[str, Any]) -> str:
    """Текст строки для сопоставления с предметом запроса.

    Метка раздела сюда НЕ входит. На листе 10.02 извлекатель теряет второй
    заголовок: сорок отопительных агрегатов и семнадцать завес идут подряд без
    разделителя, и весь блок получает метку «Воздушно-тепловые завесы».
    Считая по ней, инструмент отвечал на «сколько завес» числом 57 при
    семнадцати — уверенно и неверно. Метка остаётся в возвращаемых строках,
    чтобы её было видно, но решения по ней не принимаются.
    """
    parts = []
    for k, v in row.items():
        if k == "section":
            continue
        if k == "raw_row" and isinstance(v, dict):
            parts.extend(str(x) for x in v.values() if x is not None)
        elif not isinstance(v, (int, float)):
            parts.append(str(v))
    return " ".join(parts).casefold()


# Окончания, которые можно снять со слова из запроса, не задев корень.
# Список намеренно короткий: срезать больше — значит начать ловить чужие слова,
# а цена ложного совпадения в ведомости выше, чем цена ненайденной формы.
_SUBJECT_ENDINGS = ("ами", "ями", "ов", "ев", "ей", "ам", "ям", "ах", "ях",
                    "ой", "ей", "ы", "и", "а", "я", "у", "ю", "е", "о")
_SUBJECT_MIN_STEM = 5


def _subject_stem(word: str) -> str:
    """Слово из запроса без окончания.

    В русском окончание дописывается справа, поэтому корень запроса уже
    является началом словоформы в тексте: «воздуховод» находит «воздуховоды»
    сам. Обратное не работает — «завеса» не входит в «завесы», и раздел
    «Воздушно-тепловые завесы» не находился вовсе.

    Срезается только запрос; текст строки не трогается. Слова, которые и так
    работали, при этом не меняются, поэтому сверенные итоги остаются прежними.
    """
    low = str(word or "").strip().casefold()
    if not low or not all(ch.isalpha() or ch == "-" for ch in low):
        return low
    for ending in _SUBJECT_ENDINGS:
        if low.endswith(ending) and len(low) - len(ending) >= _SUBJECT_MIN_STEM:
            return low[: -len(ending)]
    return low


def _row_matches(row: dict[str, Any], keywords: list[str]) -> bool:
    text = _row_text(row)
    return all(k in text for k in keywords)


# Колонка, по которой на ведомостях различаются позиции одного раздела:
# в ГОСТ 21.110 это «Тип (наименование)», в спецификациях — «Марка».
_MARK_HEADER_HINTS = ("тип", "марка")  # прежнее правило; см. _is_mark_header
_MARK_LIMIT = 8


def _row_mark(row: dict[str, Any]) -> str:
    raw = row.get("raw_row")
    if isinstance(raw, dict):
        for header, value in raw.items():
            low = _normalise_header(header)
            if (low in _EXACT_HEADERS or _is_mark_header(low)) and value:
                return str(value).strip()
    return str(row.get("mark") or row.get("name") or "").strip()


def _section_near_miss(rows: list[dict[str, Any]], keywords: list[str],
                       file_path: str) -> list[dict[str, Any]]:
    """Разделы, чей заголовок совпал с предметом, когда строки — нет.

    Метка раздела не участвует в подсчёте (`_row_text`): на листе 10.02 она
    одна на два блока, и счёт по ней дал бы 57 вместо семнадцати. Но и ответ
    «ничего не найдено» неверен — раздел с таким названием есть. Возвращается
    только то, что достоверно: имя раздела, сколько строк под ним и какие
    марки в них встречаются. Числа как ответа здесь нет: следующий запрос
    делается по марке, и вот он уже будет VERIFIED.
    """
    if not keywords:
        return []

    found: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        section = str(row.get("section") or "").strip()
        if not section:
            continue
        low = section.casefold()
        if all(k in low for k in keywords):
            found.setdefault(section, []).append(row)

    out = []
    for section, section_rows in found.items():
        marks: list[str] = []
        for row in section_rows:
            mark = _row_mark(row)
            if mark and mark not in marks:
                marks.append(mark)
            if len(marks) >= _MARK_LIMIT:
                break
        out.append({"section": section, "rows": len(section_rows),
                    "marks": marks, "file": Path(file_path).name})
    return out


def _fmt(value: float) -> str:
    if abs(value - round(value)) < 1e-6:
        return f"{round(value):,}".replace(",", " ")
    return f"{value:,.2f}".replace(",", " ")


def _columns_signature(row: dict[str, Any]) -> tuple[str, ...]:
    """Набор колонок строки — это и есть её таблица.

    На одном листе PDF их несколько: ведомость оборудования, штамп, экспликация.
    Разделять их по номеру таблицы нельзя — разбор отдаёт строки одним списком.
    Зато строки одной таблицы имеют одинаковые заголовки, а строки разных — нет,
    и это признак из самого документа, а не догадка о нём.
    """
    raw = row.get("raw_row")
    if isinstance(raw, dict):
        return tuple(str(k) for k in raw)
    return tuple(k for k in row if k != "raw_row" and not k.startswith("_"))


def _group_rows_by_columns(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Строки листа, разложенные по таблицам; самая большая — первой."""
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(_columns_signature(row), []).append(row)
    out = [{"columns": list(sig), "rows": group} for sig, group in groups.items()]
    out.sort(key=lambda g: len(g["rows"]), reverse=True)
    return out


def _pick_group_column(rows: list[dict[str, Any]], wanted: str) -> Optional[str]:
    """Колонка, чей заголовок содержит искомое. Первая по порядку в таблице."""
    low = str(wanted or "").strip().casefold()
    if not low:
        return None
    for row in rows:
        raw = row.get("raw_row")
        if not isinstance(raw, dict):
            continue
        for header in raw:
            if low in str(header).casefold():
                return str(header)
    return None


def _count_by_column(rows: list[dict[str, Any]], column: str) -> dict[str, int]:
    """Сколько строк на каждое значение колонки. Считает Python, не модель."""
    counts: dict[str, int] = {}
    for row in rows:
        raw = row.get("raw_row")
        if not isinstance(raw, dict):
            continue
        value = str(raw.get(column) or "").strip()
        if not value:
            continue
        counts[value] = counts.get(value, 0) + 1
    return counts


# Самая длинная страница get_table; больше — следующими страницами.
GET_TABLE_MAX_ROWS = 500


def get_table(
    source_like: str,
    section: Optional[str] = None,
    subject: Optional[str] = None,
    group_by: Optional[str] = None,
    max_rows: int = 200,
    dataset: Optional[str] = None,
    table: int = 1,
    offset: int = 0,
) -> dict[str, Any]:
    """Разобранная таблица целиком: колонки, строки, разделы, разбивка.

    Таблиц в файле может быть несколько (разные наборы колонок); `table` —
    номер в списке `tables`, по умолчанию самая большая. Длинная таблица
    отдаётся страницами: `offset` и `next_offset`. У каждой строки — откуда она:
    `_table` (таблица файла в порядке разбора: лист, таблица страницы) и
    `_line` (строка в ней), чтобы значение можно было проверить в исходнике.
    Строки из кэша, разобранного до появления этих полей, их не несут.

    `sum_table_values` отвечает числом и требует, чтобы предмет был известен
    заранее. Когда он неизвестен — «что вообще на этом листе», «из чего состоит
    раздел» — единственным способом было открыть исходник руками, что модель и
    делала. Здесь лист отдаётся как разобран: `columns` показывают, по чему
    можно фильтровать, `sections` — какие разделы есть, `group_by` — разбивку
    по колонке. Разбивка считается по всем строкам таблицы, а не по показанным.
    """
    source_like = (source_like or "").strip()
    if not source_like:
        return {"error": "source_like is required"}

    files, _copies = _resolve_files(source_like, source_like, dataset, max_files=1)
    if not files:
        return {"matched": False, "reason": "no candidate table files found",
                "hint": "pass a part of the file name, e.g. 'ОВ3-С-00-10.02'"}

    file_path = files[0]
    rows = _rows_for_file(file_path)
    if not rows:
        return {"matched": False, "file": Path(file_path).name,
                "reason": "the file holds no parsable table"}

    groups = _group_rows_by_columns(rows)
    file_name = Path(file_path).name
    catalogue = [{"table": n, "table_id": f"{file_name}#{n}", "columns": g["columns"],
                  "rows": len(g["rows"])} for n, g in enumerate(groups, 1)]
    if not 1 <= int(table) <= len(groups):
        return {"matched": False, "file": file_name, "tables": catalogue,
                "reason": f"table {table} does not exist; the file has {len(groups)}"}
    chosen = groups[int(table) - 1]
    table_rows = chosen["rows"]

    if section:
        low = section.casefold()
        table_rows = [r for r in table_rows
                      if low in str(r.get("section") or "").casefold()]
    if subject:
        keywords = _keywords(subject)
        table_rows = [r for r in table_rows if _row_matches(r, keywords)]

    sections: dict[str, int] = {}
    for row in table_rows:
        label = str(row.get("section") or "").strip()
        if label:
            sections[label] = sections.get(label, 0) + 1

    offset = max(0, int(offset))
    # Страница ограничена сверху: max_rows=100000 раньше отдавал всю таблицу
    # одним ответом и забивал контекст агента. Дальше — по next_offset.
    max_rows = max(1, min(int(max_rows), GET_TABLE_MAX_ROWS))
    page = table_rows[offset:offset + max_rows]
    result: dict[str, Any] = {
        "matched": bool(table_rows),
        "file": file_name,
        "source_path": file_path,
        "table_id": f"{file_name}#{table}",
        "table": int(table),
        "columns": chosen["columns"],
        "total_rows": len(table_rows),
        "offset": offset,
        "page_size": max_rows,
        "returned_rows": len(page),
        "truncated": offset + len(page) < len(table_rows),
        "rows": [_full_row(r) for r in page],
    }
    if result["truncated"]:
        result["next_offset"] = offset + len(page)
    if sections:
        result["sections"] = sections
        result["sections_note"] = (
            "Метка раздела берётся из заголовка над строками и на некоторых "
            "листах одна на несколько блоков оборудования. Считать по ней "
            "нельзя; для разбивки используйте group_by.")
    if len(catalogue) > 1:
        result["tables"] = catalogue
    if group_by:
        column = _pick_group_column(table_rows, group_by)
        if column is None:
            result["group_by_error"] = (
                f"нет колонки, содержащей «{group_by}»; доступные: "
                + ", ".join(table["columns"]))
        else:
            result["grouped_by"] = column  # по всем строкам таблицы, не по странице
            result["groups"] = dict(sorted(_count_by_column(table_rows, column).items(),
                                           key=lambda kv: kv[1], reverse=True))
            result["status"] = "VERIFIED"
    return result


def _full_row(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("raw_row")
    out = {k: v for k, v in row.items() if k != "raw_row" and v not in (None, "")}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if v not in (None, "") and k not in out:
                out[k] = v
    return out


def sum_table_values(
    subject: str,
    source_like: Optional[str] = None,
    field: Optional[str] = None,
    op: str = "sum",
    dataset: Optional[str] = None,
    max_files: int = 20,
    max_rows: int = 50,
) -> dict[str, Any]:
    """Deterministically aggregate a numeric column over ALL matching table rows.

    LLM/caller supplies the subject (WHAT); this function computes the total
    (HOW MUCH) in pure Python over the full source table — VERIFIED, no model
    arithmetic. Returns total/count/sources/sample rows.
    """
    subject = (subject or "").strip()
    if not subject:
        return {"error": "subject is required"}

    files, copy_groups = _resolve_files(subject, source_like, dataset, max_files)
    if not files:
        return {"matched": False, "reason": "no candidate table files found",
                "hint": "pass source_like to point at a specific xlsx/pdf/docx"}

    sel_field = _select_field(subject, field)
    keywords = _keywords(subject) if not source_like else _keywords(subject)
    matched_rows: list[dict[str, Any]] = []
    sources: list[str] = []
    near_misses: list[dict[str, Any]] = []
    unreadable: list[str] = []
    scanned_files = 0

    for fp in files:
        rows = _rows_for_file(fp)
        if not rows:
            # Битый xlsx, PDF без пригодного parquet, файл на отключённом диске.
            # Раньше такой файл просто пропускался, и итог всё равно получал
            # VERIFIED — то есть обещал полноту, которой не было.
            unreadable.append(fp)
            continue
        scanned_files += 1
        hit_in_file = False
        near_misses.extend(_section_near_miss(rows, keywords, fp))
        for row in rows:
            if keywords and not _row_matches(row, keywords):
                continue
            enriched = dict(row)
            enriched["_source"] = fp
            matched_rows.append(enriched)
            hit_in_file = True
        if hit_in_file and fp not in sources:
            sources.append(fp)

    if not matched_rows:
        result = {"matched": False, "field": sel_field,
                  "reason": "no rows matched the subject keywords",
                  "keywords": keywords, "scanned_files": scanned_files,
                  "candidate_files": [Path(f).name for f in files[:10]]}
        if near_misses:
            result["sections"] = near_misses[:5]
            result["hint"] = (
                "Слово встретилось только в заголовке раздела, но не в самих "
                "строках. Заголовок не используется для счёта: на ведомостях "
                "он бывает один на несколько блоков оборудования, и счёт по "
                "нему даёт завышенное число. Повторите запрос по марке из "
                "поля marks — тогда ответ будет VERIFIED.")
        return result

    # Полнота охвата решает, что писать в статус. VERIFIED должен значить
    # «посчитано всё, что просили», иначе это обещание, а не факт.
    coverage = {
        "parsed": scanned_files,
        "unreadable": unreadable,
        "hit_file_limit": len(files) >= max_files,
        "set_aside": [f for g in copy_groups for f in g["set_aside"]],
    }
    complete = (not unreadable) and not coverage["hit_file_limit"]

    if op == "count":
        return {"matched": True, "operation": "count", "count": len(matched_rows),
                "sources": [Path(s).name for s in sources],
                "status": "VERIFIED" if complete else "PARTIAL",
                "coverage": coverage,
                "rows": [_row_preview(r) for r in matched_rows[:max_rows]]}

    def _collect(f):
        return [v for v in (_as_num(r.get(f)) for r in matched_rows) if v is not None]

    numbers = _collect(sel_field)
    used_field = sel_field
    fallback_from = None
    # Подмена поля осмысленна, когда поле выбирали за пользователя: в ВОР
    # колонка суммы сплошь нулевая, и ответить количеством — то, что нужно.
    # Когда поле названо явно, подменять его нельзя: на `field="amount"` при
    # `amount=0, qty=7` возвращалось `field=qty, total=7, status=VERIFIED` —
    # арифметика верная, вопрос другой. Метры вместо рублей.
    if (not numbers or (len(numbers) == len(matched_rows) and not any(numbers))) and sel_field != "qty" and field is None:
        alt = _collect("qty")
        if alt and sum(alt) != 0:
            numbers, used_field, fallback_from = alt, "qty", sel_field

    if not numbers:
        return {"matched": True, "operation": "list", "field": sel_field,
                "reason": f"matched rows have no numeric '{sel_field}'",
                "count": len(matched_rows),
                "sources": [Path(s).name for s in sources],
                "coverage": coverage,
                "rows": [_row_preview(r) for r in matched_rows[:max_rows]]}

    coverage["missing_numeric_cells"] = len(matched_rows) - len(numbers)
    complete = complete and coverage["missing_numeric_cells"] == 0
    # Количество имеет смысл только в одной единице. Метры воздуховодов и
    # штуки врезок, сложенные вместе, давали одно число со статусом VERIFIED.
    # Строка без единицы — тоже отдельная группа: молча приписать её к
    # соседям значит угадать.
    if used_field in _QUANTITY_FIELDS:
        by_unit = _totals_by_unit(matched_rows, used_field)
        if len(by_unit) > 1:
            return {
                "matched": True,
                "operation": "sum",
                "field": used_field,
                "status": "MIXED_UNITS",
                "totals_by_unit": by_unit,
                "count": len(numbers),
                "rows_matched": len(matched_rows),
                "sources": [Path(s).name for s in sources],
                "keywords": keywords,
                "coverage": coverage,
                "coverage_complete": complete,
                "note": "Строки в разных единицах измерения не складываются: "
                        "итог дан по каждой единице отдельно. Уточните предмет "
                        "(марку, наименование), если нужна одна сумма.",
                **({"field_fallback_from": fallback_from} if fallback_from else {}),
                "rows": [_row_preview(r) for r in matched_rows[:max_rows]],
            }
        unit = next(iter(by_unit), "")
        if not unit:
            # Не указана ни одна единица: сумма чего — неизвестно.
            return {
                "matched": True, "operation": "list", "status": "PARTIAL",
                "field": used_field, "reason": "incompatible_or_missing_units",
                "units": [""], "coverage": coverage,
                "rows": [_row_preview(r) for r in matched_rows[:max_rows]],
            }
    else:
        unit = None

    total = sum(numbers)
    return {
        "matched": True,
        "operation": "sum",
        "field": used_field,
        **({"unit": unit} if unit is not None else {}),
        "total": total,
        "total_formatted": _fmt(total),
        "count": len(numbers),
        "rows_matched": len(matched_rows),
        "sources": [Path(s).name for s in sources],
        "keywords": keywords,
        "status": "VERIFIED" if complete else "PARTIAL",
        "coverage": coverage,
        "note": "Sum computed in Python over ALL matching source-table rows "
                "(not top-k text). Verify critical totals against the source file.",
        **({"field_fallback_from": fallback_from} if fallback_from else {}),
        "rows": [_row_preview(r) for r in matched_rows[:max_rows]],
    }


# Spellings of one unit in Russian specifications. A running metre is a metre:
# "п.м." on one sheet and "м" on the next are the same length.
_UNIT_ALIASES = {
    "м": "м", "мп": "м", "пм": "м", "погм": "м", "метр": "м",
    "м2": "м2", "квм": "м2", "м²": "м2",
    "м3": "м3", "кубм": "м3", "м³": "м3",
    "шт": "шт", "штук": "шт", "штука": "шт",
    "компл": "компл", "комплект": "компл", "кт": "компл", "кмпл": "компл",
    "кг": "кг", "т": "т", "тн": "т", "л": "л",
}
# Fields that count things; money and prices are not split by the quantity unit.
_QUANTITY_FIELDS = {"qty", "qty_per_unit"}


def normalise_unit(value: Any) -> str:
    """One spelling per unit: «м.», «п.м.», «М» → «м»; «кв. м», «м²» → «м2»."""
    text = str(value or "").casefold().replace("ё", "е")
    key = re.sub(r"[\s.\-]", "", text)
    return _UNIT_ALIASES.get(key, key)


def _totals_by_unit(rows: list[dict[str, Any]], field: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        number = _as_num(row.get(field))
        if number is None:
            continue
        unit = normalise_unit(row.get("unit"))
        slot = out.setdefault(unit, {"total": 0.0, "count": 0})
        slot["total"] += number
        slot["count"] += 1
    for slot in out.values():
        slot["total_formatted"] = _fmt(slot["total"])
    return out


def _as_num(v: Any) -> Optional[float]:
    return _to_number(v)


def _row_preview(row: dict[str, Any]) -> dict[str, Any]:
    keep = {k: row.get(k) for k in ("pos", "name", "unit", "qty", "amount",
                                    "amount_mat", "amount_work", "price", "_table", "_line")
            if row.get(k) not in (None, "")}
    keep["_source"] = Path(str(row.get("_source", ""))).name
    return keep
