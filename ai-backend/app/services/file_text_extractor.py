"""استخراج نص آمن ومحدود من الملفات القابلة للقراءة قبل إدخالها إلى سياق AI."""
from __future__ import annotations

import csv
from io import StringIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from openpyxl import load_workbook
from pypdf import PdfReader


SUPPORTED_TEXT_TYPES = {
    "text/plain",
    "text/csv",
    "application/vnd.ms-excel",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}

DEFAULT_MAX_CHARS = 20_000

# Traversal limits are independent of rendered output size. They bound CPU and
# library work for documents whose output would otherwise stay below max_chars
# (for example, a DOCX with a very large number of empty paragraphs).
MAX_XLSX_SHEETS = 20
MAX_XLSX_ROWS_PER_SHEET = 1_000
MAX_XLSX_COLUMNS_PER_ROW = 50
MAX_XLSX_CELLS_TOTAL = 50_000
MAX_PDF_PAGES = 100
MAX_DOCX_BLOCKS = 10_000
MAX_DOCX_TABLE_ROWS = 2_000

# OOXML files are ZIP containers; bound both the central directory and expansion.
MAX_OOXML_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_OOXML_ARCHIVE_ENTRIES = 4_096
MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
MAX_OOXML_MEMBER_UNCOMPRESSED_BYTES = 32 * 1024 * 1024
MAX_OOXML_COMPRESSION_RATIO = 200


class FileTextExtractionError(Exception):
    """فشل في قراءة محتوى الملف.

    The message is a stable, non-sensitive code suitable for service boundaries.
    Parser internals, local paths, and document fragments must never be included.
    """


def _limit(text: str, max_chars: int) -> str:
    max_chars = max(0, max_chars)
    text = text.strip()
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n\n[تم اختصار المحتوى بسبب الحد المسموح]"


def _read_text_file(path: Path, max_chars: int) -> str:
    # Path.read_bytes() loads the entire file before slicing. Read a bounded
    # byte prefix directly from the file handle so large uploads do not cause
    # avoidable peak-memory spikes before the character limit is applied.
    with path.open("rb") as source:
        raw = source.read(max(0, max_chars) * 4)
    text = raw.decode("utf-8-sig", errors="replace")
    return _limit(text, max_chars)


def _read_csv_file(path: Path, max_chars: int) -> str:
    # Bound the input bytes as well as the rendered output. A single very large
    # CSV field can otherwise be allocated in full before the row limit applies.
    with path.open("rb") as source:
        # Four bytes per output character still leaves room for UTF-8 while
        # keeping a single parsed field below csv's default field-size limit
        # for the configured 20,000-character extraction budget.
        raw = source.read(max(0, max_chars) * 4)
    text = raw.decode("utf-8-sig", errors="replace")
    rows = csv.reader(StringIO(text))
    rendered = []
    used = 0
    for row in rows:
        line = " | ".join(cell.strip() for cell in row)
        if not line:
            continue
        remaining = max_chars - used
        if remaining <= 0:
            break
        separator = 1 if rendered else 0
        available = max(0, remaining - separator)
        if len(line) > available:
            # Preserve one extra character so _limit() can append the usual
            # truncation marker without retaining the rest of a huge CSV row.
            rendered.append(line[: available + 1])
            break
        rendered.append(line)
        used += len(line) + separator
        if used >= max_chars:
            break
    return _limit("\n".join(rendered), max_chars)


def _read_pdf_file(path: Path, max_chars: int) -> str:
    reader = PdfReader(str(path))
    parts: list[str] = []
    used = 0
    truncated = False

    # PdfReader initializes the page tree before this loop. The process
    # supervisor, not this character counter, is the hard CPU/memory boundary
    # for that library initialization. The page cap bounds subsequent traversal.
    for page_number, page in enumerate(reader.pages):
        if page_number >= MAX_PDF_PAGES:
            truncated = True
            break
        page_text = (page.extract_text() or "").strip()
        if not page_text:
            continue

        separator = 2 if parts else 0
        remaining = max_chars - used - separator
        if remaining <= 0:
            truncated = True
            break

        if len(page_text) >= remaining:
            parts.append(page_text[:remaining])
            used += separator + remaining
            truncated = True
            break

        parts.append(page_text)
        used += separator + len(page_text)

    content = "\n\n".join(parts).strip()
    if truncated and content:
        return f"{content}\n\n[تم اختصار المحتوى بسبب الحد المسموح]"
    return _limit(content, max_chars)


def _validate_ooxml_archive(path: Path) -> None:
    """Reject oversized OOXML ZIP containers before document libraries parse them."""
    try:
        archive_size = path.stat().st_size
        if archive_size > MAX_OOXML_ARCHIVE_BYTES:
            raise FileTextExtractionError("document archive exceeds size limit")

        with ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > MAX_OOXML_ARCHIVE_ENTRIES:
                raise FileTextExtractionError("document archive has too many entries")

            total_uncompressed = 0
            for member in members:
                if member.file_size > MAX_OOXML_MEMBER_UNCOMPRESSED_BYTES:
                    raise FileTextExtractionError("document archive member exceeds size limit")
                total_uncompressed += member.file_size
                if total_uncompressed > MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES:
                    raise FileTextExtractionError("document archive expansion exceeds size limit")
                if member.file_size and (
                    member.compress_size == 0
                    or member.file_size / member.compress_size > MAX_OOXML_COMPRESSION_RATIO
                ):
                    raise FileTextExtractionError("document archive compression ratio exceeds limit")
    except FileTextExtractionError:
        raise
    except BadZipFile as exc:
        raise FileTextExtractionError("document archive is invalid") from exc
    except OSError as exc:
        # Missing/unreadable sources are classified by the caller as a storage
        # or extraction failure without exposing the underlying path.
        raise FileTextExtractionError("document source unreadable") from exc


def _read_docx_file(path: Path, max_chars: int) -> str:
    _validate_ooxml_archive(path)
    document = Document(str(path))
    parts: list[str] = []
    used = 0
    truncated = False
    blocks_scanned = 0
    rows_scanned = 0

    def append_part(value: str) -> bool:
        """Append only the portion that fits; return True once text was clipped."""
        nonlocal used, truncated
        value = value.strip()
        if not value:
            return False

        separator = 1 if parts else 0
        remaining = max_chars - used - separator
        if remaining <= 0:
            truncated = True
            return True
        if len(value) >= remaining:
            parts.append(value[:remaining])
            used += separator + remaining
            truncated = True
            return True

        parts.append(value)
        used += separator + len(value)
        return False

    # iter_inner_content() yields Paragraph/Table blocks lazily in document
    # order. Avoid materializing a full paragraph list or collecting all tables
    # before applying the extraction limit. The independent block/row counters
    # bound work even when the document contributes little visible text.
    for block in document.iter_inner_content():
        blocks_scanned += 1
        if blocks_scanned > MAX_DOCX_BLOCKS:
            truncated = True
            break
        if isinstance(block, Paragraph):
            if append_part(block.text):
                break
        elif isinstance(block, Table):
            for row in block.rows:
                rows_scanned += 1
                if rows_scanned > MAX_DOCX_TABLE_ROWS:
                    truncated = True
                    break
                cells = [
                    cell.text.strip().replace("\n", " ")
                    for cell in row.cells
                ]
                if append_part(" | ".join(cell for cell in cells if cell)):
                    break
            if truncated:
                break

    content = "\n".join(parts).strip()
    if truncated and content:
        return f"{content}\n\n[تم اختصار المحتوى بسبب الحد المسموح]"
    return _limit(content, max_chars)


def _read_xlsx_file(path: Path, max_chars: int) -> str:
    _validate_ooxml_archive(path)
    workbook = load_workbook(filename=str(path), read_only=True, data_only=True)
    parts: list[str] = []
    used = 0
    truncated = False
    cells_scanned = 0

    def append_line(value: str) -> bool:
        nonlocal used, truncated
        separator = 1 if parts else 0
        remaining = max_chars - used - separator
        if remaining <= 0:
            truncated = True
            return True
        if len(value) >= remaining:
            parts.append(value[:remaining])
            used += separator + remaining
            truncated = True
            return True
        parts.append(value)
        used += separator + len(value)
        return False

    def render_row(row, limit: int) -> tuple[str, bool]:
        """Build only the row prefix that can fit into the remaining text budget."""
        values: list[str] = []
        used_in_row = 0
        has_value = False
        for value in row:
            if value is None:
                continue
            cell = str(value).strip()
            if not cell:
                continue
            separator = " | " if has_value else ""
            remaining = limit - used_in_row - len(separator)
            if remaining <= 0:
                return "".join(values), True
            if len(cell) >= remaining:
                values.append(separator + cell[:remaining])
                return "".join(values), True
            values.append(separator + cell)
            used_in_row += len(separator) + len(cell)
            has_value = True
        return "".join(values), False

    try:
        for sheet_number, worksheet in enumerate(workbook.worksheets):
            if sheet_number >= MAX_XLSX_SHEETS:
                truncated = True
                break
            if append_line(f"[ورقة: {worksheet.title}]"):
                break
            for row_number, row in enumerate(worksheet.iter_rows(values_only=True)):
                if row_number >= MAX_XLSX_ROWS_PER_SHEET:
                    truncated = True
                    break
                cells_scanned += min(len(row), MAX_XLSX_COLUMNS_PER_ROW)
                if cells_scanned > MAX_XLSX_CELLS_TOTAL:
                    truncated = True
                    break
                remaining = max_chars - used - (1 if parts else 0)
                if remaining <= 0:
                    truncated = True
                    break
                line, row_truncated = render_row(
                    row[:MAX_XLSX_COLUMNS_PER_ROW], remaining
                )
                if not line:
                    if row_truncated:
                        truncated = True
                        break
                    continue
                if append_line(line) or row_truncated:
                    truncated = True
                    break
            if truncated:
                break

        content = "\n".join(parts).strip()
        if truncated and content:
            return f"{content}\n\n[تم اختصار المحتوى بسبب الحد المسموح]"
        return _limit(content, max_chars)
    finally:
        workbook.close()


def extract_text(
    path: str | Path,
    content_type: str,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str | None:
    """يرجع النص المستخرج، أو None للملفات غير النصية (مثل الصور).

    All parser failures are normalized to a stable, non-sensitive code. Do not
    include exception text here: parser exceptions can contain local paths,
    document fragments, or library metadata.
    """
    if content_type not in SUPPORTED_TEXT_TYPES:
        return None

    path = Path(path)
    try:
        if content_type == "text/plain":
            return _read_text_file(path, max_chars)
        if content_type in {"text/csv", "application/vnd.ms-excel"}:
            return _read_csv_file(path, max_chars)
        if content_type == "application/pdf":
            return _read_pdf_file(path, max_chars)
        if content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
            return _read_docx_file(path, max_chars)
        if content_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
            return _read_xlsx_file(path, max_chars)
    except FileTextExtractionError:
        raise
    except FileNotFoundError:
        raise
    except (MemoryError, RecursionError) as exc:
        raise FileTextExtractionError("document extraction resource limit exceeded") from exc
    except Exception as exc:
        raise FileTextExtractionError("document extraction failed") from exc

    return None
