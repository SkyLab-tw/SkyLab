"""班級／使用者群組名單（``services/user/roster_csv``）的不變量。"""

from __future__ import annotations

import csv
import io
import re
import string

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from app.exceptions import BadRequestError
from app.services.user import roster_csv as rc

# 0bb606fd 之前用的正規表示式；改寫成字串比對時說「行為不變」
_OLD_NAMED_ADDRESS = re.compile(r"[^<>]*<([^<>]*)>")

# 名單格子會出現的字元：角括號、@、空白、換行、中文、全形空白
cell_chars = st.sampled_from(list("ab<>@ .\t\n學號\u3000A_-"))
raw_cells = st.text(alphabet=cell_chars, max_size=20) | st.text(max_size=20)

local_parts = st.text(alphabet=string.ascii_letters + string.digits + "._+-", min_size=1, max_size=12)
domains = st.text(alphabet=string.ascii_letters + string.digits + ".-", min_size=1, max_size=12)
addresses = st.builds(lambda local, domain: f"{local}@{domain}", local_parts, domains)
display_names = st.text(
    alphabet=st.characters(exclude_characters="<>", exclude_categories=("Cs",)),
    max_size=10,
)
padding = st.text(alphabet=" \t", max_size=3)


# ── 單格信箱 ──────────────────────────────────────────────────────────────


@given(value=raw_cells)
def test_address_book_form_matches_the_old_regex(value: str) -> None:
    """通訊錄格式的字串判斷，與原本的 ``[^<>]*<([^<>]*)>`` fullmatch 完全一致。

    Regression: 0bb606fd 為了避開 CodeQL 的多項式正規表示式警示改寫成字串比對，
    提交說明寫「等價的字串判斷……行為不變」；這裡對任意字串驗證兩者一致。
    """
    old = _OLD_NAMED_ADDRESS.fullmatch(value)
    assert rc._address_book_form(value) == (old.group(1) if old else None)


@given(raw=raw_cells)
def test_normalized_email_is_a_fixed_point(raw: str) -> None:
    """讀出來的信箱再讀一次不變；而且一定是一個 @、兩邊都有字、沒有空白、不超過 255 字。"""
    email = rc.normalize_email(raw)
    if email is None:
        return
    assert rc.normalize_email(email) == email
    assert email == email.lower()
    local, _, domain = email.partition("@")
    assert local and domain and "@" not in domain
    assert not any(ch.isspace() for ch in email)
    assert len(email) <= rc._MAX_EMAIL_LENGTH


@given(address=addresses, name=display_names, before=padding, after=padding)
def test_named_address_reads_as_the_bare_address(
    address: str, name: str, before: str, after: str
) -> None:
    """「姓名 <信箱>」「<信箱>」讀出來與直接填信箱相同。

    Regression: 30a3be8b 名單改由 normalize_email 統一讀信箱之後，通訊錄複製出來
    的格式才讀得出來；之前同一格在不同入口會一邊查不到、一邊又建得起帳號。
    """
    assume(len(address) <= rc._MAX_EMAIL_LENGTH)
    expected = rc.normalize_email(address)
    assert expected == address.lower()
    assert rc.normalize_email(f"{before}{name}<{address}>{after}") == expected
    assert rc.normalize_email(f"{name} < {address} >") == expected


@given(raw=st.text(alphabet=string.printable, max_size=30))
def test_ascii_case_does_not_matter(raw: str) -> None:
    """英文字母大小寫不影響讀出來的信箱（找帳號與留帳號才不會因大小寫分岔）。"""
    assert rc.normalize_email(raw.swapcase()) == rc.normalize_email(raw)


# ── 整份 CSV ──────────────────────────────────────────────────────────────

# 一格裡的內容不放換行（名單一格一個帳號），但可以有逗號、引號
csv_cells = st.text(
    alphabet=st.characters(
        exclude_categories=("Cs", "Cc"), exclude_characters="\u2028\u2029\x85"
    ),
    max_size=12,
)
email_cells = st.builds(lambda pad1, a, pad2: f"{pad1}{a}{pad2}", padding, addresses, padding)
headers = st.sampled_from(["email", "Email", "EMAIL", "學號", "帳號", " email "])


def _csv_bytes(rows: list[list[str]], encoding: str = "utf-8") -> bytes:
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return out.getvalue().encode(encoding)


@given(
    cells=st.lists(email_cells, max_size=8),
    extra=st.lists(csv_cells, max_size=2),
    header=st.one_of(st.none(), headers),
    bom=st.booleans(),
    domain=st.one_of(st.none(), domains),
)
def test_email_rosters_round_trip(
    cells: list[str],
    extra: list[str],
    header: str | None,
    bom: bool,
    domain: str | None,
) -> None:
    """全是信箱的名單：讀回來就是那些信箱（去掉前後空白、照順序），標題列與其他欄不影響。

    Regression: 3c4c25ac 原本先用 cp950 解碼，Excel「CSV UTF-8」開頭的 BOM 加一個
    英文字母剛好是兩個合法的 Big5 字，第一格被解成亂碼：標題列沒被跳過、或第一位
    學生被默默漏掉。
    """
    rows = ([[header, *extra]] if header else []) + [[cell, *extra] for cell in cells]
    raw = _csv_bytes(rows, "utf-8-sig" if bom else "utf-8")
    assert rc.parse_roster_csv(raw, student_email_domain=domain) == [
        cell.strip() for cell in cells
    ]


@given(
    ids=st.lists(
        st.text(alphabet=string.digits + string.ascii_uppercase, min_size=1, max_size=10),
        max_size=8,
    ),
    domain=domains,
    header=st.one_of(st.none(), headers),
)
def test_student_ids_get_the_configured_domain(
    ids: list[str], domain: str, header: str | None
) -> None:
    """只填學號的列補上管理員設定的網域，一列一筆、順序不變。"""
    rows = ([[header]] if header else []) + [[sid] for sid in ids]
    parsed = rc.parse_roster_csv(_csv_bytes(rows), student_email_domain=domain)
    assert parsed == [f"{sid}@{domain}" for sid in ids]


@given(
    emails=st.lists(email_cells, max_size=5),
    ids=st.lists(st.text(alphabet=string.digits, min_size=1, max_size=8), min_size=1, max_size=5),
    data=st.data(),
)
def test_bare_student_id_without_domain_rejects_the_whole_file(
    emails: list[str], ids: list[str], data: st.DataObject
) -> None:
    """沒設學號網域時，只要有一列只填學號就整份退回，不論那一列在哪裡。"""
    rows = data.draw(st.permutations([[e] for e in emails] + [[i] for i in ids]))
    with pytest.raises(BadRequestError):
        rc.parse_roster_csv(_csv_bytes(rows), student_email_domain=None)


@given(
    cells=st.lists(email_cells, min_size=1, max_size=6),
    header=st.one_of(st.none(), st.sampled_from(["學號", "帳號"])),
)
def test_big5_rosters_still_decode(cells: list[str], header: str | None) -> None:
    """舊的 cp950（Big5）檔案仍讀得出來：與同一份內容的 UTF-8 檔結果相同。

    只在 cp950 位元組不是合法 UTF-8 時成立（程式註解明說依賴這一點）；
    中文標題列「學號」「帳號」就是這種情況。
    """
    rows = ([[header]] if header else []) + [[cell] for cell in cells]
    big5 = _csv_bytes(rows, "cp950")
    try:
        big5.decode("utf-8")
        assume(header is None)
    except UnicodeDecodeError:
        pass
    assert rc.parse_roster_csv(big5, student_email_domain=None) == rc.parse_roster_csv(
        _csv_bytes(rows), student_email_domain=None
    )


@given(
    cells=st.lists(email_cells, max_size=6),
    blanks=st.lists(st.integers(0, 6), max_size=3),
    domain=st.one_of(st.none(), domains),
)
def test_blank_lines_between_accounts_are_ignored(
    cells: list[str], blanks: list[int], domain: str | None
) -> None:
    """帳號之間夾空白列不影響結果（不在最前面的情況）。"""
    rows: list[list[str]] = [["email"]] + [[c] for c in cells]
    expected = rc.parse_roster_csv(_csv_bytes(rows), student_email_domain=domain)
    for position in sorted(blanks, reverse=True):
        rows.insert(min(max(position, 1), len(rows)), [])
    assert rc.parse_roster_csv(_csv_bytes(rows), student_email_domain=domain) == expected


@given(
    cells=st.lists(email_cells, max_size=4),
    leading=st.integers(1, 3),
    header=headers,
    domain=domains,
)
def test_header_is_skipped_even_after_leading_blank_lines(
    cells: list[str], leading: int, header: str, domain: str
) -> None:
    """檔案開頭多了空白列，標題列（email／學號／帳號）仍要跳過。

    空白列在其他位置一律略過（``if not row: continue``），但標題判斷用的是
    含空白列在內的列號 ``index == 0``。反例：``b"\\nemail\\nA@b.c\\n"`` 在設了
    學號網域時讀成 ``["email@<網域>", "A@b.c"]``，替不存在的「email」帳號留名額；
    沒設網域時整份退回，錯誤訊息說「email」是只填學號的列。
    """
    rows = [[]] * leading + [[header]] + [[c] for c in cells]
    parsed = rc.parse_roster_csv(_csv_bytes(rows), student_email_domain=domain)
    assert parsed == [c.strip() for c in cells]
