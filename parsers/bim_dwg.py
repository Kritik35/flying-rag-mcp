"""DWG парсер: ODA File Converter → ezdxf.

Если ODA нет, конвертация не удалась или DXF не читается, файл пропускается
с причиной (SkipFile): текст ошибки не попадает в индекс как текст чертежа.
"""
from __future__ import annotations
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from parsers.dispatcher import SkipFile

DEFAULT_ODA_PATH = Path(r"C:\Program Files\ODA\ODAFileConverter\ODAFileConverter.exe")
# Kept for callers that imported it; the path in use comes from oda_path().
ODA_PATH = DEFAULT_ODA_PATH


@dataclass
class ParsedDocument:
    source_path: str
    file_name: str
    format: str
    text: str
    created_at: str
    modified_at: str
    extra: dict = field(default_factory=dict)


def _timestamps(path: Path) -> tuple[str, str]:
    stat = path.stat()
    fmt = lambda ts: datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return fmt(stat.st_ctime), fmt(stat.st_mtime)


def oda_path() -> Path:
    """ODA File Converter from config `oda.converter_path`, else the default."""
    try:
        from config_loader import load_config

        value = (load_config().get("oda") or {}).get("converter_path")
    except Exception:
        value = None
    return Path(str(value)).expanduser() if value else DEFAULT_ODA_PATH


def _dwg_to_dxf(dwg_path: Path, out_dir: Path, converter: Path) -> Path:
    """Конвертирует DWG → DXF через ODA File Converter. SkipFile при неудаче."""
    try:
        subprocess.run(
            [str(converter), str(dwg_path.parent), str(out_dir),
             "ACAD2018", "DXF", "0", "1", dwg_path.name],
            check=True, timeout=60, capture_output=True, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise SkipFile("ODA conversion timed out after 60 s", status="skipped_unreadable")
    except Exception as e:
        raise SkipFile(f"ODA conversion failed: {type(e).__name__}", status="skipped_unreadable")
    dxf = out_dir / dwg_path.with_suffix(".dxf").name
    if not dxf.exists():
        raise SkipFile("ODA conversion produced no DXF", status="skipped_unreadable")
    return dxf


def _entity_text(entity) -> str:
    """TEXT as written; MTEXT without its formatting codes (\\P, {\\fArial|b0;…})."""
    if entity.dxftype() == "MTEXT":
        try:
            return entity.plain_text()
        except Exception:
            return ""
    return getattr(entity.dxf, "text", "") or ""


def _read_dxf(dxf_path: Path) -> str:
    try:
        import ezdxf
    except ImportError as e:
        raise SkipFile(f"ezdxf is not installed: {e}", status="skipped_no_parser")
    try:
        doc = ezdxf.readfile(str(dxf_path))
    except Exception as e:
        raise SkipFile(f"DXF could not be read: {type(e).__name__}", status="skipped_unreadable")
    msp = doc.modelspace()
    layers = [layer.dxf.name for layer in doc.layers]
    texts = [t.strip() for t in (_entity_text(e) for e in msp.query("TEXT MTEXT")) if t and t.strip()]
    lines = [f"Файл: {dxf_path.stem}", f"Слои: {', '.join(layers[:20])}"]
    if texts:
        lines.append("Тексты:")
        lines.extend(f"  - {t[:120]}" for t in texts[:50])
    return "\n".join(lines)


def parse(path: Path) -> ParsedDocument:
    created_at, modified_at = _timestamps(path)
    converter = oda_path()

    if not converter.exists():
        raise SkipFile(
            "ODA File Converter not found; set oda.converter_path in config.yaml",
            status="skipped_no_converter",
        )

    with tempfile.TemporaryDirectory() as tmp:
        dxf = _dwg_to_dxf(path, Path(tmp), converter)
        text = _read_dxf(dxf)

    return ParsedDocument(
        source_path=str(path), file_name=path.name, format="dwg",
        text=text, created_at=created_at, modified_at=modified_at,
        extra={"oda_available": True, "method": "oda+ezdxf"},
    )
