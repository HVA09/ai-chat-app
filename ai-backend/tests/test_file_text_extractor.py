"""اختبارات استخراج النص من الملفات."""
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from app.services import file_text_extractor
from docx import Document
from openpyxl import Workbook
from pypdf import PdfWriter

from app.services.file_text_extractor import extract_text


def test_extract_text_file(tmp_path: Path):
    path = tmp_path / "notes.txt"
    path.write_text("Hello Linux\nPython and Cloud", encoding="utf-8")

    text = extract_text(path, "text/plain")

    assert "Hello Linux" in text
    assert "Python and Cloud" in text


def test_extract_csv_file(tmp_path: Path):
    path = tmp_path / "data.csv"
    path.write_text("name,age\nMohamed,25\nSara,30\n", encoding="utf-8")

    text = extract_text(path, "text/csv")

    assert "name | age" in text
    assert "Mohamed | 25" in text


def test_extract_docx_file(tmp_path: Path):
    path = tmp_path / "doc.docx"
    document = Document()
    document.add_paragraph("Linux administration basics")
    document.save(path)

    text = extract_text(
        path,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )

    assert "Linux administration basics" in text


def test_extract_xlsx_file(tmp_path: Path):
    path = tmp_path / "sheet.xlsx"
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Data"
    worksheet.append(["name", "score"])
    worksheet.append(["Mohamed", 95])
    workbook.save(path)

    text = extract_text(
        path,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    assert "[ورقة: Data]" in text
    assert "Mohamed | 95" in text


def test_extract_pdf_file(tmp_path: Path):
    path = tmp_path / "empty.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with path.open("wb") as file:
        writer.write(file)

    assert extract_text(path, "application/pdf") == ""


def test_docx_extraction_stops_reading_blocks_after_character_limit(
    tmp_path: Path, monkeypatch
):
    from app.services import file_text_extractor

    class FakeParagraph:
        def __init__(self, text: str):
            self.text = text

    class FakeTable:
        pass

    class TrackingBlocks:
        def __init__(self):
            self.visited = 0

        def __iter__(self):
            self.visited += 1
            yield FakeParagraph("A" * 1000)
            self.visited += 1
            yield FakeParagraph("This later paragraph should not be visited.")

    blocks = TrackingBlocks()

    class FakeDocument:
        def iter_inner_content(self):
            return iter(blocks)

    monkeypatch.setattr(file_text_extractor, "_validate_ooxml_archive", lambda _path: None)
    monkeypatch.setattr(file_text_extractor, "Document", lambda _path: FakeDocument())
    monkeypatch.setattr(file_text_extractor, "Paragraph", FakeParagraph)
    monkeypatch.setattr(file_text_extractor, "Table", FakeTable)

    text = file_text_extractor._read_docx_file(tmp_path / "fake.docx", max_chars=20)

    assert text.startswith("A" * 20)
    assert "[تم اختصار المحتوى بسبب الحد المسموح]" in text
    assert blocks.visited == 1
    assert "later paragraph" not in text


def test_docx_extraction_preserves_paragraph_and_table_order(tmp_path: Path):
    path = tmp_path / "ordered.docx"
    document = Document()
    document.add_paragraph("Before table")
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Table content"
    document.add_paragraph("After table")
    document.save(path)

    text = extract_text(
        path,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )

    assert text.index("Before table") < text.index("Table content")
    assert text.index("Table content") < text.index("After table")


def test_pdf_extraction_stops_at_character_limit_and_skips_later_pages(
    tmp_path: Path, monkeypatch
):
    """Large text from a page must not be accumulated beyond the configured limit."""
    from app.services import file_text_extractor

    class FakePage:
        def __init__(self, content: str):
            self.content = content
            self.extract_calls = 0

        def extract_text(self):
            self.extract_calls += 1
            return self.content

    first_page = FakePage("short")
    oversized_page = FakePage("A" * 1000)
    later_page = FakePage("This page must never be visited.")

    class TrackingPages:
        def __init__(self):
            self.visited = 0

        def __iter__(self):
            for page in (first_page, oversized_page, later_page):
                self.visited += 1
                yield page

    pages = TrackingPages()

    class FakeReader:
        def __init__(self, _path):
            self.pages = pages

    monkeypatch.setattr(file_text_extractor, "PdfReader", FakeReader)

    text = file_text_extractor._read_pdf_file(tmp_path / "fake.pdf", max_chars=20)

    assert text.startswith("short\n\n" + "A" * 13)
    assert "[تم اختصار المحتوى بسبب الحد المسموح]" in text
    assert pages.visited == 2
    assert first_page.extract_calls == 1
    assert oversized_page.extract_calls == 1
    assert later_page.extract_calls == 0
    assert "This page must never be visited." not in text


def test_xlsx_extraction_bounds_accumulated_rows_and_closes_workbook(
    tmp_path: Path, monkeypatch
):
    """A single oversized spreadsheet cell must not be accumulated into context."""
    from app.services import file_text_extractor

    class FakeWorksheet:
        title = "Data"

        def __init__(self):
            self.rows_yielded = 0

        def iter_rows(self, values_only=True):
            self.rows_yielded += 1
            yield ("A" * 1000,)
            self.rows_yielded += 1
            yield ("This later row must not be visited.",)

    worksheet = FakeWorksheet()

    class FakeWorkbook:
        worksheets = [worksheet]

        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    workbook = FakeWorkbook()
    monkeypatch.setattr(
        file_text_extractor,
        "load_workbook",
        lambda **_kwargs: workbook,
    )
    monkeypatch.setattr(file_text_extractor, "_validate_ooxml_archive", lambda _path: None)

    original_limit = file_text_extractor._limit

    def assert_bounded_input(text: str, max_chars: int) -> str:
        assert len(text) <= max_chars
        return original_limit(text, max_chars)

    monkeypatch.setattr(file_text_extractor, "_limit", assert_bounded_input)

    text = file_text_extractor._read_xlsx_file(tmp_path / "fake.xlsx", max_chars=20)

    assert text.startswith("[ورقة: Data]\n" + "A" * 7)
    assert "[تم اختصار المحتوى بسبب الحد المسموح]" in text
    assert worksheet.rows_yielded == 1
    assert workbook.closed
    assert "This later row must not be visited." not in text


def test_docx_extraction_stops_when_a_block_exactly_fills_character_budget(
    tmp_path: Path, monkeypatch
):
    from app.services import file_text_extractor

    class FakeParagraph:
        def __init__(self, text: str):
            self.text = text

    class FakeTable:
        pass

    class TrackingBlocks:
        def __init__(self):
            self.visited = 0

        def __iter__(self):
            self.visited += 1
            yield FakeParagraph("A" * 20)
            self.visited += 1
            yield FakeParagraph("This later paragraph must not be visited.")

    blocks = TrackingBlocks()

    class FakeDocument:
        def iter_inner_content(self):
            return iter(blocks)

    monkeypatch.setattr(file_text_extractor, "_validate_ooxml_archive", lambda _path: None)
    monkeypatch.setattr(file_text_extractor, "Document", lambda _path: FakeDocument())
    monkeypatch.setattr(file_text_extractor, "Paragraph", FakeParagraph)
    monkeypatch.setattr(file_text_extractor, "Table", FakeTable)

    text = file_text_extractor._read_docx_file(tmp_path / "fake.docx", max_chars=20)

    assert text.startswith("A" * 20)
    assert "[تم اختصار المحتوى بسبب الحد المسموح]" in text
    assert blocks.visited == 1
    assert "later paragraph" not in text


def test_pdf_extraction_stops_when_a_page_exactly_fills_character_budget(
    tmp_path: Path, monkeypatch
):
    from app.services import file_text_extractor

    class FakePage:
        def __init__(self, content: str):
            self.content = content
            self.extract_calls = 0

        def extract_text(self):
            self.extract_calls += 1
            return self.content

    first_page = FakePage("A" * 20)
    later_page = FakePage("This page must not be extracted.")

    class TrackingPages:
        def __init__(self):
            self.visited = 0

        def __iter__(self):
            for page in (first_page, later_page):
                self.visited += 1
                yield page

    pages = TrackingPages()

    class FakeReader:
        def __init__(self, _path):
            self.pages = pages

    monkeypatch.setattr(file_text_extractor, "PdfReader", FakeReader)

    text = file_text_extractor._read_pdf_file(tmp_path / "fake.pdf", max_chars=20)

    assert text.startswith("A" * 20)
    assert "[تم اختصار المحتوى بسبب الحد المسموح]" in text
    assert pages.visited == 1
    assert first_page.extract_calls == 1
    assert later_page.extract_calls == 0


def test_xlsx_extraction_stops_when_a_row_exactly_fills_character_budget(
    tmp_path: Path, monkeypatch
):
    from app.services import file_text_extractor

    class FakeWorksheet:
        title = "Data"

        def __init__(self):
            self.rows_yielded = 0

        def iter_rows(self, values_only=True):
            self.rows_yielded += 1
            yield ("A" * 7,)
            self.rows_yielded += 1
            yield ("This later row must not be visited.",)

    worksheet = FakeWorksheet()

    class FakeWorkbook:
        worksheets = [worksheet]

        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    workbook = FakeWorkbook()
    monkeypatch.setattr(
        file_text_extractor,
        "load_workbook",
        lambda **_kwargs: workbook,
    )
    monkeypatch.setattr(file_text_extractor, "_validate_ooxml_archive", lambda _path: None)

    text = file_text_extractor._read_xlsx_file(tmp_path / "fake.xlsx", max_chars=20)

    assert text.startswith("[ورقة: Data]\n" + "A" * 7)
    assert "[تم اختصار المحتوى بسبب الحد المسموح]" in text
    assert worksheet.rows_yielded == 1
    assert workbook.closed
    assert "This later row must not be visited." not in text


def _guard_bounded_binary_reads(monkeypatch, target_path: Path, maximum_size: int):
    """Fail if extraction switches back to whole-file reads or unbounded read()."""
    original_open = Path.open
    observed_sizes = []

    class GuardedReader:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return self.handle.__exit__(exc_type, exc_value, traceback)

        def read(self, size=-1):
            assert 0 <= size <= maximum_size, (
                f"expected a bounded read <= {maximum_size} bytes, got {size}"
            )
            observed_sizes.append(size)
            return self.handle.read(size)

    def guarded_open(self, *args, **kwargs):
        handle = original_open(self, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        if self == target_path and mode == "rb":
            return GuardedReader(handle)
        return handle

    def fail_read_bytes(_self):
        raise AssertionError("extractor must not load the whole file via read_bytes()")

    monkeypatch.setattr(Path, "open", guarded_open)
    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)
    return observed_sizes


def test_text_extraction_reads_only_a_bounded_prefix(tmp_path: Path, monkeypatch):
    from app.services import file_text_extractor

    path = tmp_path / "large.txt"
    path.write_text("A" * 10_000, encoding="utf-8")
    observed = _guard_bounded_binary_reads(monkeypatch, path, maximum_size=32 * 4)

    text = file_text_extractor._read_text_file(path, max_chars=32)

    assert observed == [32 * 4]
    assert text.startswith("A" * 32)
    assert "[تم اختصار المحتوى بسبب الحد المسموح]" in text


def test_csv_extraction_bounds_bytes_and_truncates_an_oversized_field(
    tmp_path: Path, monkeypatch
):
    from app.services import file_text_extractor

    path = tmp_path / "large.csv"
    path.write_text("A" * 10_000, encoding="utf-8")
    observed = _guard_bounded_binary_reads(monkeypatch, path, maximum_size=32 * 4)

    text = file_text_extractor._read_csv_file(path, max_chars=32)

    assert observed == [32 * 4]
    assert text.startswith("A" * 32)
    assert "[تم اختصار المحتوى بسبب الحد المسموح]" in text


def test_csv_extraction_handles_a_large_field_with_default_character_budget(
    tmp_path: Path, monkeypatch
):
    from app.services import file_text_extractor

    path = tmp_path / "very-large-field.csv"
    path.write_text("A" * 200_000, encoding="utf-8")
    max_chars = file_text_extractor.DEFAULT_MAX_CHARS
    observed = _guard_bounded_binary_reads(
        monkeypatch, path, maximum_size=max_chars * 4
    )

    text = file_text_extractor._read_csv_file(path, max_chars=max_chars)

    assert observed == [max_chars * 4]
    assert text.startswith("A" * max_chars)
    assert "[تم اختصار المحتوى بسبب الحد المسموح]" in text



def _write_ooxml_archive(path: Path, entries: dict[str, bytes]) -> None:
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)


def test_ooxml_archive_rejects_container_over_byte_limit(tmp_path: Path, monkeypatch):
    path = tmp_path / "large.docx"
    path.write_bytes(b"x" * 32)
    monkeypatch.setattr(file_text_extractor, "MAX_OOXML_ARCHIVE_BYTES", 16)

    with pytest.raises(file_text_extractor.FileTextExtractionError, match="size limit"):
        file_text_extractor._validate_ooxml_archive(path)


def test_ooxml_archive_rejects_too_many_entries(tmp_path: Path, monkeypatch):
    path = tmp_path / "many.xlsx"
    _write_ooxml_archive(path, {"a.xml": b"a", "b.xml": b"b"})
    monkeypatch.setattr(file_text_extractor, "MAX_OOXML_ARCHIVE_ENTRIES", 1)

    with pytest.raises(file_text_extractor.FileTextExtractionError, match="too many entries"):
        file_text_extractor._validate_ooxml_archive(path)


def test_ooxml_archive_rejects_expanded_member_limit(tmp_path: Path, monkeypatch):
    path = tmp_path / "expanded.docx"
    _write_ooxml_archive(path, {"word/document.xml": b"x" * 64})
    monkeypatch.setattr(file_text_extractor, "MAX_OOXML_MEMBER_UNCOMPRESSED_BYTES", 32)

    with pytest.raises(file_text_extractor.FileTextExtractionError, match="member exceeds"):
        file_text_extractor._validate_ooxml_archive(path)


def test_ooxml_archive_rejects_excessive_compression_ratio(tmp_path: Path, monkeypatch):
    path = tmp_path / "compressed.xlsx"
    _write_ooxml_archive(path, {"xl/sharedStrings.xml": b"A" * 4096})
    monkeypatch.setattr(file_text_extractor, "MAX_OOXML_COMPRESSION_RATIO", 2)

    with pytest.raises(file_text_extractor.FileTextExtractionError, match="compression ratio"):
        file_text_extractor._validate_ooxml_archive(path)


def test_ooxml_archive_rejects_invalid_zip_container(tmp_path: Path):
    path = tmp_path / "invalid.docx"
    path.write_bytes(b"not a zip archive")

    with pytest.raises(file_text_extractor.FileTextExtractionError, match="archive is invalid"):
        file_text_extractor._validate_ooxml_archive(path)


def test_ooxml_archive_rejects_total_expansion_limit(tmp_path: Path, monkeypatch):
    path = tmp_path / "total-expanded.docx"
    _write_ooxml_archive(path, {"one.xml": b"a" * 20, "two.xml": b"b" * 20})
    monkeypatch.setattr(file_text_extractor, "MAX_OOXML_MEMBER_UNCOMPRESSED_BYTES", 32)
    monkeypatch.setattr(file_text_extractor, "MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES", 32)

    with pytest.raises(
        file_text_extractor.FileTextExtractionError,
        match="archive expansion exceeds",
    ):
        file_text_extractor._validate_ooxml_archive(path)


def test_docx_traversal_budget_bounds_empty_paragraphs(tmp_path: Path, monkeypatch):
    from app.services import file_text_extractor

    class FakeParagraph:
        text = ""

    class FakeTable:
        pass

    class CountingBlocks:
        def __init__(self):
            self.visited = 0

        def __iter__(self):
            while True:
                self.visited += 1
                yield FakeParagraph()

    blocks = CountingBlocks()

    class FakeDocument:
        def iter_inner_content(self):
            return iter(blocks)

    monkeypatch.setattr(file_text_extractor, "_validate_ooxml_archive", lambda _path: None)
    monkeypatch.setattr(file_text_extractor, "Document", lambda _path: FakeDocument())
    monkeypatch.setattr(file_text_extractor, "Paragraph", FakeParagraph)
    monkeypatch.setattr(file_text_extractor, "Table", FakeTable)
    monkeypatch.setattr(file_text_extractor, "MAX_DOCX_BLOCKS", 25)

    text = file_text_extractor._read_docx_file(tmp_path / "fake.docx", max_chars=100)

    assert text == ""
    assert blocks.visited == 26


def test_pdf_traversal_budget_bounds_pages(tmp_path: Path, monkeypatch):
    from app.services import file_text_extractor

    class FakePage:
        def extract_text(self):
            return ""

    class Pages:
        def __iter__(self):
            for _ in range(file_text_extractor.MAX_PDF_PAGES + 10):
                yield FakePage()

    class FakeReader:
        pages = Pages()

    monkeypatch.setattr(file_text_extractor, "PdfReader", lambda _path: FakeReader())

    text = file_text_extractor._read_pdf_file(tmp_path / "fake.pdf", max_chars=100)

    assert text == ""


def test_xlsx_traversal_budget_bounds_rows(tmp_path: Path, monkeypatch):
    from app.services import file_text_extractor

    class Worksheet:
        title = "Data"

        def __init__(self):
            self.rows_yielded = 0

        def iter_rows(self, values_only=True):
            while True:
                self.rows_yielded += 1
                yield (None,)

    worksheet = Worksheet()

    class Workbook:
        worksheets = [worksheet]

        def close(self):
            pass

    monkeypatch.setattr(file_text_extractor, "load_workbook", lambda **_kwargs: Workbook())
    monkeypatch.setattr(file_text_extractor, "_validate_ooxml_archive", lambda _path: None)
    monkeypatch.setattr(file_text_extractor, "MAX_XLSX_ROWS_PER_SHEET", 25)

    text = file_text_extractor._read_xlsx_file(tmp_path / "fake.xlsx", max_chars=100)

    assert "[ورقة: Data]" in text
    assert "[تم اختصار المحتوى بسبب الحد المسموح]" in text
    assert worksheet.rows_yielded == 26


def test_extraction_errors_do_not_disclose_parser_internals(tmp_path: Path, monkeypatch):
    from app.services import file_text_extractor

    def fail_with_sensitive_detail(_path, _max_chars):
        raise ValueError("secret local path /srv/private/document.txt and fragment")

    monkeypatch.setattr(file_text_extractor, "_read_text_file", fail_with_sensitive_detail)

    with pytest.raises(file_text_extractor.FileTextExtractionError) as raised:
        extract_text(tmp_path / "secret.txt", "text/plain")

    message = str(raised.value)
    assert message == "document extraction failed"
    assert "/srv/private" not in message
    assert "fragment" not in message
