"""Coverage tests for app.services.rubric_parser (text / docx / pdf / doc parsing)."""

from __future__ import annotations

import io
import json
import re
import struct
import subprocess
import sys
import types
import zipfile
import zlib
from pathlib import Path

import pytest
from docx import Document

from app.services import rubric_parser
from app.services.rubric_parser import (
    _clean_cell,
    _guard_zip_document,
    _markdown_table,
    _terminate_process_tree,
    parse_doc,
    parse_document,
    parse_pdf,
    parse_text,
)


def _docx_bytes() -> bytes:
    doc = Document()
    doc.add_paragraph("Rubric title")
    doc.add_paragraph("   ")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Item"
    table.cell(0, 1).text = "Score"
    table.cell(1, 0).text = "Line\nbreak"
    table.cell(1, 1).text = "10"
    doc.add_paragraph("Footer")
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _docx_bytes_with_grid_span(span: int) -> bytes:
    doc = Document()
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Wide"
    table.cell(0, 1).text = "Second"
    table.cell(0, 0)._tc.grid_span = span
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _docx_bytes_with_sdt() -> bytes:
    from docx.oxml import OxmlElement

    doc = Document()
    doc.add_paragraph("Before")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "InsideItem"
    table.cell(0, 1).text = "InsideScore"
    body = doc.element.body
    tbl = table._tbl
    body.remove(tbl)
    sdt = OxmlElement("w:sdt")
    sdt_content = OxmlElement("w:sdtContent")
    sdt.append(sdt_content)
    sdt_content.append(tbl)
    body.append(sdt)
    # add_paragraph 會插在 sectPr 之前，插不到 sdt 之後，直接掛 XML。
    after = OxmlElement("w:p")
    run = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "After"
    run.append(text)
    after.append(run)
    body.append(after)
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _make_run(text: str):
    from docx.oxml import OxmlElement

    run = OxmlElement("w:r")
    text_el = OxmlElement("w:t")
    text_el.text = text
    run.append(text_el)
    return run


def _make_paragraph(text: str):
    from docx.oxml import OxmlElement

    paragraph = OxmlElement("w:p")
    paragraph.append(_make_run(text))
    return paragraph


def _wrap_in_sdt(child):
    """把子元素包進 w:sdt/w:sdtContent（子元素先從原位置移出）。"""
    from docx.oxml import OxmlElement

    if child.getparent() is not None:
        child.getparent().remove(child)
    sdt = OxmlElement("w:sdt")
    content = OxmlElement("w:sdtContent")
    sdt.append(content)
    content.append(child)
    return sdt


def _save_doc(doc) -> bytes:
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _docx_bytes_with_sdt_row() -> bytes:
    """w:tbl/w:sdt/w:sdtContent/w:tr：第二列包在內容控制項裡。"""
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "HeaderA"
    table.cell(0, 1).text = "HeaderB"
    table.cell(1, 0).text = "RowSdtA"
    table.cell(1, 1).text = "RowSdtB"
    tbl = table._tbl
    tr = tbl.tr_lst[1]
    tbl.append(_wrap_in_sdt(tr))
    return _save_doc(doc)


def _docx_bytes_with_sdt_cell() -> bytes:
    """w:tr/w:sdt/w:sdtContent/w:tc：第二格包在內容控制項裡。"""
    doc = Document()
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "FirstCell"
    table.cell(0, 1).text = "SecondCell"
    tr = table._tbl.tr_lst[0]
    tc = tr.tc_lst[1]
    tr.append(_wrap_in_sdt(tc))
    return _save_doc(doc)


def _docx_bytes_with_sdt_cell_paragraph() -> bytes:
    """w:tc/w:sdt/w:sdtContent/w:p：儲存格內的段落包在控制項裡。"""
    doc = Document()
    table = doc.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "CellParaSdt"
    tc = table._tbl.tr_lst[0].tc_lst[0]
    tc.append(_wrap_in_sdt(tc.p_lst[0]))
    return _save_doc(doc)


def _docx_bytes_with_inline_sdt() -> bytes:
    """w:p/w:sdt/w:sdtContent/w:r：段落內的行內控制項夾在兩個 run 之間。"""
    doc = Document()
    paragraph = doc.add_paragraph("Prefix")
    p = paragraph._p
    p.append(_wrap_in_sdt(_make_run("InlineSdt")))
    p.append(_make_run("Suffix"))
    return _save_doc(doc)


def _docx_bytes_with_hyperlink() -> bytes:
    """段落內的超連結文字也要保留（跟控制項展開共用同一條路徑）。"""
    from docx.oxml import OxmlElement

    doc = Document()
    paragraph = doc.add_paragraph("Start")
    p = paragraph._p
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.append(_make_run("LinkText"))
    p.append(hyperlink)
    p.append(_make_run("End"))
    return _save_doc(doc)


def _docx_bytes_with_nested_sdt() -> bytes:
    """控制項裡再包一層控制項，內容仍要依順序出現。"""
    doc = Document()
    doc.add_paragraph("BeforeNested")
    doc.element.body.append(
        _wrap_in_sdt(_wrap_in_sdt(_make_paragraph("NestedSdtText")))
    )
    doc.element.body.append(_make_paragraph("AfterNested"))
    return _save_doc(doc)


# ── zip guard ──────────────────────────────────────────────


def test_guard_zip_rejects_corrupted_document() -> None:
    with pytest.raises(ValueError):
        _guard_zip_document(b"definitely not a zip")


def test_guard_zip_rejects_total_size_over_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("a.txt", b"x" * 100)
    monkeypatch.setattr(rubric_parser, "MAX_ZIP_UNCOMPRESSED_BYTES", 10)
    with pytest.raises(ValueError):
        _guard_zip_document(buffer.getvalue())


def _deflate_bomb(real_size: int, declared_size: int | None = None) -> bytes:
    """A single-member DEFLATE archive of ``real_size`` zero bytes.

    With ``declared_size`` the central directory and local header are patched
    to claim that smaller size, with a CRC matching the truncated content, so a
    guard that trusts ``ZipInfo.file_size`` (or ``zipfile``'s own truncating
    reader) sees a tiny, valid-looking member.
    """

    payload = b"\0" * real_size
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", payload)
    data = bytearray(buffer.getvalue())
    if declared_size is None:
        return bytes(data)
    crc = zlib.crc32(payload[:declared_size]) & 0xFFFFFFFF
    local = data.find(b"PK\x03\x04")
    central = data.find(b"PK\x01\x02")
    assert local >= 0 and central >= 0
    struct.pack_into("<I", data, local + 14, crc)
    struct.pack_into("<I", data, local + 22, declared_size)
    struct.pack_into("<I", data, central + 16, crc)
    struct.pack_into("<I", data, central + 24, declared_size)
    return bytes(data)


def test_guard_zip_rejects_honest_deflate_bomb_by_ratio() -> None:
    # 200 KB of zeros deflates to a few hundred bytes: under the size cap but
    # far above the 100x ratio cap
    with pytest.raises(ValueError):
        _guard_zip_document(_deflate_bomb(200 * 1024))


def test_guard_zip_does_not_trust_declared_member_sizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rubric_parser, "MAX_ZIP_UNCOMPRESSED_BYTES", 1024 * 1024)
    bomb = _deflate_bomb(4 * 1024 * 1024, declared_size=1024)
    with zipfile.ZipFile(io.BytesIO(bomb)) as archive:
        declared = sum(info.file_size for info in archive.infolist())
        # zipfile itself truncates to the declared size and sees a valid CRC
        assert declared == 1024
        assert len(archive.read("word/document.xml")) == 1024
    with pytest.raises(ValueError, match="document_too_large|MB"):
        _guard_zip_document(bomb)


def test_guard_zip_accepts_small_deflated_member() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", b"<Types/>")
        archive.writestr("word/document.xml", b"<w:document>hello</w:document>" * 20)
    _guard_zip_document(buffer.getvalue())


def test_guard_zip_rejects_unsupported_compression_method() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_BZIP2) as archive:
        archive.writestr("word/document.xml", b"<w:document/>")
    with pytest.raises(ValueError):
        _guard_zip_document(buffer.getvalue())


# ── docx ───────────────────────────────────────────────────


def test_parse_document_dispatches_docx() -> None:
    assert parse_document("Rubric.DOCX", _docx_bytes()).split("\n") == [
        "Rubric title",
        "| Item | Score |",
        "| --- | --- |",
        "| Line break | 10 |",
        "Footer",
    ]


def test_parse_docx_clamps_huge_grid_span() -> None:
    text = parse_document("rubric.docx", _docx_bytes_with_grid_span(200_000))
    assert text.count("Wide") == 1
    assert text.count("Second") == 1
    # 跨欄夾在 63 欄，補空欄表示；不展開 20 萬個元素
    header = text.split("\n")[0]
    # 64 個欄位（63 個跨欄 + 第二格），Markdown 行的分隔符是欄數加 1 個
    assert header.count("|") == rubric_parser.MAX_GRID_SPAN + 2
    assert len(text) < 5_000


def test_parse_docx_aborts_over_extracted_char_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rubric_parser, "MAX_DOCX_EXTRACTED_CHARS", 10)
    with pytest.raises(ValueError, match="extracted_text_too_large|字"):
        parse_document("rubric.docx", _docx_bytes())


def test_parse_docx_includes_content_inside_sdt() -> None:
    text = parse_document("rubric.docx", _docx_bytes_with_sdt())
    assert "Before" in text
    assert "InsideItem" in text
    assert "InsideScore" in text
    assert "After" in text
    assert text.index("Before") < text.index("InsideItem") < text.index("After")


def test_parse_docx_includes_row_inside_sdt() -> None:
    text = parse_document("rubric.docx", _docx_bytes_with_sdt_row())
    assert text.split("\n") == [
        "| HeaderA | HeaderB |",
        "| --- | --- |",
        "| RowSdtA | RowSdtB |",
    ]


def test_parse_docx_includes_cell_inside_sdt_in_order() -> None:
    text = parse_document("rubric.docx", _docx_bytes_with_sdt_cell())
    assert text.split("\n") == [
        "| FirstCell | SecondCell |",
        "| --- | --- |",
    ]


def test_parse_docx_includes_paragraph_inside_sdt_in_cell() -> None:
    text = parse_document("rubric.docx", _docx_bytes_with_sdt_cell_paragraph())
    assert "CellParaSdt" in text


def test_parse_docx_includes_inline_sdt_run_in_order() -> None:
    text = parse_document("rubric.docx", _docx_bytes_with_inline_sdt())
    assert text == "PrefixInlineSdtSuffix"


def test_parse_docx_includes_hyperlink_text() -> None:
    text = parse_document("rubric.docx", _docx_bytes_with_hyperlink())
    assert text == "StartLinkTextEnd"


def test_parse_docx_includes_nested_sdt() -> None:
    text = parse_document("rubric.docx", _docx_bytes_with_nested_sdt())
    assert "NestedSdtText" in text
    assert (
        text.index("BeforeNested")
        < text.index("NestedSdtText")
        < text.index("AfterNested")
    )


def test_ai_judge_screen_lists_only_allowed_attachment_suffixes() -> None:
    from app.ai.teacher_judge.attachment_service import ALLOWED_SUFFIXES

    screen = (
        Path(__file__).resolve().parents[2]
        / "config"
        / "assistant"
        / "screens"
        / "ai-judge.yaml"
    ).read_text(encoding="utf-8")
    # 「舊式 .doc 請先另存成 .docx」是轉檔提示，不是可上傳格式，檢查前先拿掉。
    assert "舊式 .doc 請先另存成 .docx 再上傳。" in screen
    without_save_as_hint = screen.replace("舊式 .doc 請先另存成 .docx 再上傳。", "")
    assert ".doc" not in without_save_as_hint.replace(".docx", "")
    mentioned = {
        "." + match
        for match in re.findall(r"\.(docx|doc|md|txt|pdf)\b", without_save_as_hint)
    }
    assert mentioned == ALLOWED_SUFFIXES


def test_unsupported_format_message_lists_only_allowed_suffixes() -> None:
    for lang in ("zh-TW", "en", "ja"):
        messages = json.loads(
            (
                Path(__file__).resolve().parents[2]
                / "app"
                / "locales"
                / lang
                / "quick_scheduling_teaching.json"
            ).read_text(encoding="utf-8")
        )
        message = messages["rubric_parser.unsupported_format"]
        # .docx 裡含 .doc，拿掉 .docx 後不該再有獨立的 .doc。
        assert ".doc" not in message.replace(".docx", "")
        assert ".md" in message and ".txt" in message and ".pdf" in message


def test_clean_cell_and_markdown_table_helpers() -> None:
    assert _clean_cell(None) == ""
    assert _clean_cell("  a\nb ") == "a b"
    assert _markdown_table([]) == []
    assert _markdown_table([["h"]]) == ["| h |", "| --- |"]


# ── text ───────────────────────────────────────────────────


def test_parse_text_strips_bom_and_rejects_non_utf8() -> None:
    assert parse_text(b"\xef\xbb\xbfhello") == "hello"
    with pytest.raises(ValueError):
        parse_text(b"\xff\xfe\xfa")


def test_parse_text_error_uses_current_language() -> None:
    from app.core.i18n import translate
    from app.core.request_context import RequestContext, set_request_context

    try:
        for lang in ("en", "ja"):
            set_request_context(RequestContext(language=lang))
            with pytest.raises(ValueError) as exc_info:
                parse_text(b"\xff\xfe\xfa")
            assert str(exc_info.value) == translate("rubric_parser.text_not_utf8", lang)
            # 缺翻譯時 translate() 會退回預設語系，這裡要確認真的有翻
            assert str(exc_info.value) != "文字文件必須使用 UTF-8 編碼。"
    finally:
        set_request_context(RequestContext())


def test_parse_document_text_and_unsupported() -> None:
    assert parse_document("notes.md", b"# hi") == "# hi"
    assert parse_document("notes.txt", b"plain") == "plain"
    with pytest.raises(ValueError):
        parse_document("sheet.xlsx", b"")


# ── pdf ────────────────────────────────────────────────────


class _FakeTable:
    def __init__(self, data, bbox) -> None:
        self._data = data
        self.bbox = bbox

    def extract(self):
        return self._data


class _FakePage:
    def __init__(self, tables, words) -> None:
        self._tables = tables
        self._words = words

    def find_tables(self):
        return self._tables

    def extract_words(self):
        return self._words


class _FakePdf:
    def __init__(self, pages) -> None:
        self.pages = pages

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


def _install_fake_pdfplumber(monkeypatch: pytest.MonkeyPatch, pages) -> None:
    module = types.ModuleType("pdfplumber")
    module.open = lambda _stream: _FakePdf(pages)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pdfplumber", module)


def test_parse_pdf_tables_and_text_outside_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = _FakeTable([["Item", None], ["A\nB", "5"]], (0.0, 0.0, 100.0, 100.0))
    empty_table = _FakeTable([], (0.0, 0.0, 1.0, 1.0))
    # 假資料只用 extract_words() 真的會回的欄位，沒有 line_number。
    words = [
        # Inside the table bbox: excluded.
        {"text": "inside", "x0": 10, "x1": 20, "top": 10, "bottom": 20},
        {"text": "second", "x0": 300, "x1": 320, "top": 150, "bottom": 162},
        {"text": "first", "x0": 200, "x1": 220, "top": 150, "bottom": 162},
        {"text": "next", "x0": 200, "x1": 220, "top": 199.6, "bottom": 210},
        # Whitespace-only text on its own line: dropped.
        {"text": "   ", "x0": 200, "x1": 220, "top": 400, "bottom": 410},
    ]
    blank_page = _FakePage([], None)
    _install_fake_pdfplumber(
        monkeypatch, [_FakePage([empty_table, table], words), blank_page]
    )

    text = parse_pdf(b"%PDF")
    assert text.split("\n") == [
        "| Item |  |",
        "| --- | --- |",
        "| A B | 5 |",
        "first second",
        "next",
    ]


def test_parse_pdf_groups_words_within_top_tolerance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_pdfplumber(
        monkeypatch,
        [
            _FakePage(
                [],
                [
                    # 右邊的字 top 較小，仍要依 x0 排在左邊的字後面。
                    {
                        "text": "Score",
                        "x0": 200,
                        "x1": 250,
                        "top": 100.6,
                        "bottom": 112,
                        "height": 12,
                        "width": 50,
                    },
                    {
                        "text": "ten",
                        "x0": 260,
                        "x1": 300,
                        "top": 100.4,
                        "bottom": 112,
                        "height": 12,
                        "width": 40,
                    },
                    {
                        "text": "Next",
                        "x0": 200,
                        "x1": 240,
                        "top": 120,
                        "bottom": 132,
                        "height": 12,
                        "width": 40,
                    },
                ],
            )
        ],
    )
    assert parse_pdf(b"%PDF").split("\n") == ["Score ten", "Next"]


def test_parse_document_dispatches_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_pdfplumber(
        monkeypatch,
        [_FakePage([], [{"text": "hello", "x0": 1, "x1": 2, "top": 3}])],
    )
    assert parse_document("r.pdf", b"%PDF") == "hello"


def test_parse_pdf_rejects_too_many_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rubric_parser, "MAX_PDF_PAGES", 1)
    _install_fake_pdfplumber(monkeypatch, [_FakePage([], []), _FakePage([], [])])
    with pytest.raises(ValueError):
        parse_pdf(b"%PDF")


def test_parse_pdf_without_pdfplumber_returns_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    monkeypatch.setitem(sys.modules, "pdfplumber", None)
    with pytest.raises(HTTPException) as exc_info:
        parse_pdf(b"%PDF")
    assert exc_info.value.status_code == 503


# ── doc (LibreOffice) ──────────────────────────────────────


class _FakeProcess:
    def __init__(
        self,
        args,
        *,
        write_output: bool = True,
        returncode: int = 0,
        timeouts: int = 0,
        kwargs=None,
    ) -> None:
        self.args = args
        self.kwargs = kwargs or {}
        self.pid = 4321
        self.returncode = returncode
        self._write_output = write_output
        self._timeouts = timeouts
        self.killed = False

    def communicate(self, timeout=None):
        if self._timeouts > 0:
            self._timeouts -= 1
            raise subprocess.TimeoutExpired(self.args, timeout)
        if self._write_output:
            outdir = Path(self.args[self.args.index("--outdir") + 1])
            (outdir / "source.txt").write_bytes("轉出的文字".encode())
        return b"", b""

    def kill(self) -> None:
        self.killed = True


def _patch_popen(monkeypatch: pytest.MonkeyPatch, **options) -> list[_FakeProcess]:
    created: list[_FakeProcess] = []

    def _popen(args, **kwargs):
        process = _FakeProcess(args, kwargs=kwargs, **options)
        created.append(process)
        return process

    monkeypatch.setattr(rubric_parser.subprocess, "Popen", _popen)
    monkeypatch.setattr(
        rubric_parser.shutil,
        "which",
        lambda name: "/usr/bin/soffice" if name == "soffice" else None,
    )
    return created


def test_parse_doc_success_with_new_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rubric_parser.os, "setsid", lambda: None, raising=False)
    created = _patch_popen(monkeypatch)

    assert parse_document("legacy.doc", b"doc-bytes") == "轉出的文字"
    assert created[0].kwargs.get("start_new_session") is True
    assert created[0].args[0] == "/usr/bin/soffice"


def test_parse_doc_failure_when_no_output(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_popen(monkeypatch, write_output=False)
    with pytest.raises(ValueError):
        parse_doc(b"doc-bytes")


def test_parse_doc_timeout_kills_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(rubric_parser.os, "killpg", raising=False)
    monkeypatch.delattr(rubric_parser.os, "getpgid", raising=False)
    created = _patch_popen(monkeypatch, timeouts=2)
    with pytest.raises(ValueError):
        parse_doc(b"doc-bytes")
    assert created[0].killed is True


def test_terminate_process_tree_uses_killpg(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []
    # Windows has no SIGKILL; pin a value so the killpg path runs everywhere.
    monkeypatch.setattr(rubric_parser.signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(rubric_parser.os, "getpgid", lambda pid: pid + 1, raising=False)
    monkeypatch.setattr(
        rubric_parser.os,
        "killpg",
        lambda pgid, sig: calls.append((pgid, sig)),
        raising=False,
    )
    process = _FakeProcess(["x"])
    _terminate_process_tree(process)  # type: ignore[arg-type]
    assert calls == [(4322, 9)]
    assert process.killed is False
