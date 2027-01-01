"""Rubric parser service - Parse text and office documents to Markdown."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import signal
import struct
import subprocess
import tempfile
import zipfile
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Office 檔案就是 zip：解壓後的總大小與壓縮比都要先看過，
# 否則一份幾百 KB 的檔案可以在解析階段吃掉數 GB 記憶體。
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_ZIP_COMPRESSION_RATIO = 100
# 守門時串流解壓每次最多解出的位元組數；守門本身的記憶體上限就是
# 這個數字加上壓縮檔本身。
_ZIP_INFLATE_CHUNK_BYTES = 1024 * 1024
# zip local file header（30 bytes）：簽章、版本、旗標、壓縮法、時間、日期、
# CRC、壓縮後大小、解壓後大小、檔名長度、extra 長度
_ZIP_LOCAL_HEADER = struct.Struct("<4sBBHHHHIIIHH")
_ZIP_LOCAL_HEADER_SIGNATURE = b"PK\x03\x04"
# 單份 PDF 的頁數上限：pdfplumber 逐頁抽字與表格，頁數沒有上限時
# 一份檔案就能把 worker 佔住幾十分鐘。
MAX_PDF_PAGES = 200
# PDF 純文字分行容差：同一行不同字型／字級的 top 常有零點幾 pt 的差異，
# 差在這個範圍內視為同一行（pdfplumber 的 extract_words 沒有 line_number）。
PDF_LINE_TOLERANCE_PT = 3.0
# Word 表格單一儲存格的跨欄上限：w:gridSpan 以 int() 讀入沒有範圍檢查，
# 不夾住的話一個儲存格就能讓 row.cells 展開出數億個元素。
MAX_GRID_SPAN = 63
# .docx 解析過程累計的輸出字數上限：超過就中止，不要等解析完才檢查，
# 否則展開後的字串還會再乘上 gridSpan。
MAX_DOCX_EXTRACTED_CHARS = 12_000
# .doc 轉檔（LibreOffice）的逾時秒數
DOC_CONVERT_TIMEOUT_SECONDS = 30


def _iter_inflated_sizes(file_bytes: bytes, info: zipfile.ZipInfo) -> Iterator[int]:
    """逐塊解壓一個 zip 成員，只回報每塊真正解出的位元組數，不保留內容。

    zip 目錄裡的 ``file_size``／CRC 都是上傳者自己寫的，不能拿來判斷；
    ``zipfile`` 讀取時又會把輸出截到宣告的大小，所以這裡直接對壓縮資料做
    raw deflate，量到的才是 python-docx 真的會解出來的量。
    """

    header = _ZIP_LOCAL_HEADER.unpack_from(file_bytes, info.header_offset)
    if header[0] != _ZIP_LOCAL_HEADER_SIGNATURE:
        raise zipfile.BadZipFile(f"Bad magic number for file header: {info.filename}")
    start = info.header_offset + _ZIP_LOCAL_HEADER.size + header[10] + header[11]
    raw = file_bytes[start : start + info.compress_size]
    if info.compress_type == zipfile.ZIP_STORED:
        yield len(raw)
        return
    if info.compress_type != zipfile.ZIP_DEFLATED:
        raise zipfile.BadZipFile(
            f"Unsupported compression method {info.compress_type}: {info.filename}"
        )
    inflater = zlib.decompressobj(-zlib.MAX_WBITS)
    pending = raw
    while pending:
        yield len(inflater.decompress(pending, _ZIP_INFLATE_CHUNK_BYTES))
        pending = inflater.unconsumed_tail
    # 輸入吃完後 bit buffer 裡可能還有解得出來的資料
    while chunk := inflater.decompress(b"", _ZIP_INFLATE_CHUNK_BYTES):
        yield len(chunk)


def _guard_zip_document(file_bytes: bytes) -> None:
    """解壓炸彈防護：實際把每個成員解壓一遍並計數，超過上限就立刻中止。

    不能看 zip 目錄宣告的大小：宣告 1 KB 的成員實際可以解出數 GB，而
    python-docx 讀取時是把整個成員一次解開。
    """
    from app.core.i18n import t

    compressed_size = len(file_bytes)
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as archive:
            for info in archive.infolist():
                for produced in _iter_inflated_sizes(file_bytes, info):
                    total += produced
                    if total > MAX_ZIP_UNCOMPRESSED_BYTES or (
                        total / compressed_size > MAX_ZIP_COMPRESSION_RATIO
                    ):
                        raise ValueError(
                            t(
                                "rubric_parser.document_too_large",
                                limit=MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024),
                            )
                        )
    except (zipfile.BadZipFile, zlib.error, struct.error) as exc:
        raise ValueError(t("rubric_parser.corrupted_document")) from exc


def parse_docx(file_bytes: bytes) -> str:
    """用 python-docx 解析 .docx，段落與表格都轉為 Markdown 文字。"""
    from docx import Document  # type: ignore

    from app.core.i18n import t

    _guard_zip_document(file_bytes)
    doc = Document(io.BytesIO(file_bytes))
    lines: list[str] = []
    total_chars = 0

    def _charge(chars: int) -> None:
        nonlocal total_chars
        total_chars += chars
        if total_chars > MAX_DOCX_EXTRACTED_CHARS:
            raise ValueError(
                t(
                    "rubric_parser.extracted_text_too_large",
                    limit=MAX_DOCX_EXTRACTED_CHARS,
                )
            )

    for block in _iter_block_items(doc):
        if block["type"] == "paragraph":
            text = block["text"].strip()
            if text:
                _charge(len(text))
                lines.append(text)
        elif block["type"] == "table":
            rows = _docx_table_rows(block["table"], _charge)
            lines.extend(_markdown_table(rows))

    return "\n".join(lines)


def _bounded_grid_span(tc) -> int:  # type: ignore
    """儲存格的跨欄數，夾在 1 到 MAX_GRID_SPAN 之間。

    ``tc.grid_span`` 只做 int() 轉換，惡意檔案可以寫 20 億；直接拿去
    range() 展開就會耗盡記憶體，所以只允許合理上限內的跨欄。
    """
    return max(1, min(int(tc.grid_span), MAX_GRID_SPAN))


def _local_tag(element) -> str:  # type: ignore
    """XML 標籤的本地名稱（去掉命名空間前綴）。"""
    return element.tag.split("}")[-1] if "}" in element.tag else element.tag


def _iter_expanded_children(parent) -> Iterator:  # type: ignore
    """依文件順序走訪子元素，遇到 ``w:sdt`` 就改走訪它的 ``w:sdtContent``。

    用棧展開而非遞迴，巢狀的內容控制項再深也不會爆掉呼叫棧；
    控制項沒有 ``w:sdtContent`` 時沒有內容可取，直接略過。
    """
    stack: list[Iterator] = [iter(parent.iterchildren())]
    while stack:
        try:
            child = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        if _local_tag(child) == "sdt":
            for content in child.iterchildren():
                if _local_tag(content) == "sdtContent":
                    stack.append(iter(content.iterchildren()))
                    break
            continue
        yield child


def _inline_text(element) -> str:  # type: ignore
    """取段落（或超連結）內的文字，依文件順序取 ``w:r`` 與 ``w:hyperlink``。

    不能用 ``Paragraph.text``：它只看段落的直接子元素，包在
    ``w:sdt`` 裡的 run 會被略過。超連結內的 run 也要展開同樣的
    控制項，所以超連結遞迴呼叫自己。
    """
    parts: list[str] = []
    for child in _iter_expanded_children(element):
        tag = _local_tag(child)
        if tag == "r":
            parts.append(child.text or "")
        elif tag == "hyperlink":
            parts.append(_inline_text(child))
    return "".join(parts)


def _tc_text(tc) -> str:  # type: ignore
    """取實際 ``w:tc`` 內的段落文字，每個儲存格只取一次。

    段落可能包在 ``w:sdt`` 裡，所以走訪時要展開內容控制項，
    段落文字也要走 ``_inline_text`` 展開段落內的控制項。
    """
    parts: list[str] = []
    for child in _iter_expanded_children(tc):
        if _local_tag(child) == "p":
            parts.append(_inline_text(child))
    return "\n".join(parts)


def _docx_table_rows(table, charge) -> list[list[str]]:  # type: ignore
    """把表格轉成列清單，直接走訪列內的實際 ``w:tc``。

    不要用 ``row.cells``：它會依 gridSpan 把同一個儲存格重複產生，
    展開的次數完全由檔案決定。跨欄只補空欄表示，不重複文字，
    並把展開後的欄位數也計入輸出字數上限。列與儲存格也可能
    包在 ``w:sdt`` 裡，所以走訪時要展開內容控制項，否則後面的
    欄會往前錯位。
    """
    rows: list[list[str]] = []
    for tr in _iter_expanded_children(table._tbl):  # type: ignore[attr-defined]
        if _local_tag(tr) != "tr":
            continue
        row: list[str] = []
        for tc in _iter_expanded_children(tr):
            if _local_tag(tc) != "tc":
                continue
            span = _bounded_grid_span(tc)
            text = _clean_cell(_tc_text(tc))
            charge(len(text) + span)
            row.append(text)
            if span > 1:
                row.extend([""] * (span - 1))
        rows.append(row)
    return rows


def _clean_cell(value: object) -> str:
    """表格儲存格轉成單行文字：None 視為空字串，去頭尾空白、換行改空格。"""
    return str(value or "").strip().replace("\n", " ")


def _markdown_table(rows: list[list[str]]) -> list[str]:
    """把已清理過的儲存格轉成 Markdown 表格行；第一列當表頭，沒有列就回空。"""
    if not rows:
        return []
    header = rows[0]
    return [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(["---"] * len(header)) + " |",
        *("| " + " | ".join(row) + " |" for row in rows[1:]),
    ]


def parse_pdf(file_bytes: bytes) -> str:
    """用 pdfplumber 解析純文字型 PDF，表格轉為 Markdown，其餘為純文字（排除表格區域）。"""
    from fastapi import HTTPException

    from app.core.i18n import t

    try:
        import pdfplumber  # type: ignore
    except ImportError as exc:
        raise HTTPException(
            status_code=503,
            detail=t("rubric_parser.pdfplumber_missing"),
        ) from exc

    lines: list[str] = []
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        if len(pdf.pages) > MAX_PDF_PAGES:
            raise ValueError(
                t("rubric_parser.pdf_too_many_pages", limit=MAX_PDF_PAGES)
            )
        for page in pdf.pages:
            # 先偵測此頁的表格與其 bbox，避免重複提取純文字
            tables = page.find_tables()
            table_bboxes: list[tuple[float, float, float, float]] = []
            for table in tables:
                data = table.extract()
                if not data:
                    continue
                table_bboxes.append(table.bbox)
                lines.extend(
                    _markdown_table(
                        [[_clean_cell(cell) for cell in row] for row in data]
                    )
                )

            # 純文字（排除表格區域）：只保留不在任何表格 bbox 內的文字
            words = page.extract_words() or []

            def _in_any_table_bbox(word: dict, table_bboxes: list = table_bboxes) -> bool:
                x0 = float(word.get("x0", 0.0))
                x1 = float(word.get("x1", 0.0))
                top = float(word.get("top", 0.0))
                bottom = float(word.get("bottom", 0.0))
                for tb_x0, tb_top, tb_x1, tb_bottom in table_bboxes:
                    if (
                        x0 >= tb_x0
                        and x1 <= tb_x1
                        and top >= tb_top
                        and bottom <= tb_bottom
                    ):
                        return True
                return False

            non_table_words = [w for w in words if not _in_any_table_bbox(w)]

            # 依 top 容差重建純文字行：pdfplumber 的 extract_words()
            # 沒有 line_number 欄位，四捨五入又會把同一行差 0.2pt 的
            # 字拆開，所以先依 top 排序，再把相近的 top 併成同一行。
            sorted_words = sorted(
                non_table_words,
                key=lambda ww: (float(ww.get("top", 0.0)), float(ww.get("x0", 0.0))),
            )
            grouped_lines: list[list[dict]] = []
            line_anchor_top: float | None = None
            for w in sorted_words:
                top = float(w.get("top", 0.0))
                if line_anchor_top is None or abs(top - line_anchor_top) > PDF_LINE_TOLERANCE_PT:
                    grouped_lines.append([])
                    line_anchor_top = top
                grouped_lines[-1].append(w)

            page_text_lines: list[str] = []
            for words_in_group in grouped_lines:
                words_in_line = sorted(
                    words_in_group, key=lambda ww: float(ww.get("x0", 0.0))
                )
                text_line = " ".join(
                    str(ww.get("text", "")).strip()
                    for ww in words_in_line
                    if str(ww.get("text", "")).strip()
                )
                if text_line:
                    page_text_lines.append(text_line)

            page_text = "\n".join(page_text_lines)
            if page_text.strip():
                lines.append(page_text.strip())
    return "\n".join(lines)


def parse_text(file_bytes: bytes) -> str:
    """解析 UTF-8 文字文件，保留 Markdown／純文字原貌。"""
    from app.core.i18n import t

    try:
        return file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(t("rubric_parser.text_not_utf8")) from exc


def _terminate_process_tree(process: subprocess.Popen[bytes]) -> None:
    """連同 soffice fork 出來的子行程一起殺掉。

    只 kill 父行程的話，真正在轉檔的那個行程會變成孤兒繼續佔著 CPU；
    Windows 沒有 process group 的概念，退回單純 kill。
    """
    killpg = getattr(os, "killpg", None)
    getpgid = getattr(os, "getpgid", None)
    if killpg is not None and getpgid is not None:
        with contextlib.suppress(Exception):
            killpg(getpgid(process.pid), signal.SIGKILL)
            return
    with contextlib.suppress(Exception):
        process.kill()


def parse_doc(file_bytes: bytes) -> str:
    """透過隔離的 LibreOffice/soffice 將舊式 .doc 轉成純文字。"""
    from app.core.i18n import t

    converter = shutil.which("soffice") or shutil.which("libreoffice")
    if not converter:
        raise ValueError(t("rubric_parser.libreoffice_missing"))

    with tempfile.TemporaryDirectory(prefix="teacher-judge-doc-") as directory:
        input_path = Path(directory) / "source.doc"
        input_path.write_bytes(file_bytes)
        profile_dir = Path(directory) / "profile"
        profile_dir.mkdir()
        popen_kwargs: dict[str, Any] = {}
        if hasattr(os, "setsid"):
            # 自己一組 process group，逾時才殺得乾淨
            popen_kwargs["start_new_session"] = True
        process = subprocess.Popen(
            [
                converter,
                # 每次轉檔用獨立的使用者設定目錄：共用 profile 會讓並行轉檔
                # 互相搶鎖，也避免文件內容污染到下一次轉檔
                f"-env:UserInstallation={profile_dir.as_uri()}",
                "--headless",
                "--convert-to",
                "txt:Text",
                "--outdir",
                directory,
                str(input_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **popen_kwargs,
        )
        try:
            process.communicate(timeout=DOC_CONVERT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            _terminate_process_tree(process)
            with contextlib.suppress(Exception):
                process.communicate(timeout=5)
            raise ValueError(t("rubric_parser.doc_conversion_timeout")) from None
        output_path = Path(directory) / "source.txt"
        if process.returncode != 0 or not output_path.exists():
            raise ValueError(t("rubric_parser.doc_conversion_failed"))
        return parse_text(output_path.read_bytes())


def parse_document(filename: str, file_bytes: bytes) -> str:
    """根據副檔名選擇解析器，回傳純文字（Markdown 格式）。"""
    suffix = Path(filename).suffix.lower()
    if suffix in {".md", ".txt"}:
        return parse_text(file_bytes)
    elif suffix == ".doc":
        return parse_doc(file_bytes)
    elif suffix == ".docx":
        return parse_docx(file_bytes)
    elif suffix == ".pdf":
        return parse_pdf(file_bytes)
    else:
        from app.core.i18n import t

        raise ValueError(t("rubric_parser.unsupported_format", suffix=suffix))


# ──────────────────────────────────────────────────────
# python-docx 工具：按文件順序迭代段落 + 表格
# ──────────────────────────────────────────────────────


def _iter_block_items(doc):  # type: ignore
    """
    按文件原始順序，逐一 yield 段落或表格。
    python-docx 的 doc.paragraphs 和 doc.tables 是分開的，
    此函式利用 XML element 順序確保正確排列。
    """

    from docx.table import Table  # type: ignore

    # 遇到 w:sdt 時改走訪它的 w:sdtContent 裡的段落與表格，
    # 否則內容控制項包住的內容會被整塊略過（_iter_expanded_children
    # 會用棧展開，巢狀的控制項再深也不會爆掉呼叫棧）。
    for child in _iter_expanded_children(doc.element.body):
        tag = _local_tag(child)
        if tag == "p":
            yield {"type": "paragraph", "text": _inline_text(child)}
        elif tag == "tbl":
            yield {"type": "table", "table": Table(child, doc)}
