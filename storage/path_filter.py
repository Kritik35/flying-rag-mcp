"""How a folder filter matches a stored source_path.

A path can be written with either separator and in any case: "D:\\Проекты\\4БА",
"D:/Проекты/4БА" and "4ба" name the same folder on Windows. The filter used
to be a plain, case-sensitive LIKE on the raw string, so only the exact
spelling found anything; a "%" or "_" in the filter also acted as a wildcard.

Both sides are compared with "/" as the separator and in lower case, and the
filter's own "%" and "_" are taken literally.
"""
from __future__ import annotations

_FILE_EXTS = (".pdf", ".docx", ".doc", ".xlsx", ".xls", ".txt", ".dwg")


def normalize(value: str) -> str:
    return str(value or "").replace("\\", "/").lower()


def matches(source_path: str, folder_filter: str) -> bool:
    """Python form of the same rule, for filters applied outside LanceDB."""
    needle = normalize(folder_filter)
    return not needle or needle in normalize(source_path)


def same_file(a: str, b: str) -> bool:
    """Whether two stored source paths name the same file.

    The parsers store the resolved path, while the indexer records the path it
    walked to. On Windows those can differ for one file: an 8.3 short name
    ("RUNNER~1"), another letter case or the other separator. Comparing the
    raw strings then threw away every parent chunk of that file.
    """
    if a == b:
        return True
    if not a or not b:
        return False
    if normalize(a) == normalize(b):
        return True
    import os
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except (OSError, ValueError):
        return False


def is_full_file_path(folder_filter: str) -> bool:
    value = str(folder_filter or "")
    absolute = ":\\" in value or ":/" in value or value.startswith(("\\", "/"))
    return absolute and value.lower().endswith(_FILE_EXTS)


def _sql_literal(value: str) -> str:
    return value.replace("'", "''")


def _like_escape(value: str) -> str:
    # normalize() has already turned every backslash into "/", so a backslash
    # here can only be the escape character LanceDB's LIKE accepts.
    return value.replace("%", "\\%").replace("_", "\\_")


def lance_where(folder_filter: str) -> str:
    """SQL condition on `source_path` for a LanceDB query."""
    column = "lower(replace(source_path, '\\', '/'))"
    needle = normalize(folder_filter)
    if is_full_file_path(folder_filter):
        return f"{column} = '{_sql_literal(needle)}'"
    return f"{column} LIKE '%{_sql_literal(_like_escape(needle))}%'"
