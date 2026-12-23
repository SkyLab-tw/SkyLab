"""Roster CSV parsing shared by class rosters and user groups.

One account per row in the first column: an e-mail, or a 學號 that becomes
``<學號>@<student e-mail domain>`` (the administrator sets the domain in the
registration settings). An optional header row (email／學號／帳號) is skipped.

``normalize_email`` reads one roster entry as an address; class rosters use it
both to look accounts up and to reserve accounts for unregistered addresses.
"""

import csv
import io

from fastapi import UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlmodel import Session

from app.core.i18n import t
from app.exceptions import BadRequestError
from app.services.user import registration_policy_service

# 一行一個帳號，1 MB 已足夠放上萬筆
MAX_ROSTER_CSV_BYTES = 1024 * 1024
_HEADER_VALUES = {"email", "學號", "帳號"}
# 錯誤訊息裡最多列出幾個沒有網域可補的學號
_MAX_LISTED_STUDENT_IDS = 5
# 與 user.email 欄位長度相同
_MAX_EMAIL_LENGTH = 255


def _address_book_form(value: str) -> str | None:
    """通訊錄複製出來的「王小明 <s1@school.edu>」「<s1@school.edu>」裡角括號中的位址。

    只認「結尾是一對角括號、整格沒有別的角括號」，不是這種寫法回 None。前端
    ``classWeeks.parseStudentEmails`` 拆輸入框用同一條規則，兩邊讀出來的位址才
    一樣。用字串比對而不是正規表示式：這一格是老師貼上或上傳的內容，長度不受控，
    比對時間要跟長度成正比。
    """
    if not value.endswith(">") or value.count("<") != 1 or value.count(">") != 1:
        return None
    return value[value.index("<") + 1 : -1]


def normalize_email(raw: str) -> str | None:
    """名單上的一格讀成信箱（轉小寫）；讀不出信箱的回 None。

    找既有帳號和替信箱留帳號都只用這一支，同一格不會一邊查不到、一邊又建得
    起來。這裡只看「像不像一個信箱」，刻意不用 EmailStr：LDAP 帳號的信箱可能
    是它不收的 ``*.local`` 網域，那種帳號仍要找得到。要拿來新建帳號的信箱另外
    要過 ``roster_invite_service.can_reserve``。
    """
    value = raw.strip()
    named = _address_book_form(value)
    if named is not None:
        value = named.strip()
    value = value.lower()
    local, at, domain = value.partition("@")
    if (
        not (at and local and domain)
        or "@" in domain
        or len(value) > _MAX_EMAIL_LENGTH
        or any(char.isspace() for char in value)
    ):
        return None
    return value


def student_email_domain(session: Session) -> str | None:
    return registration_policy_service.get_policy(session).student_email_domain


async def read_roster_upload(file: UploadFile, session: Session) -> list[str]:
    try:
        raw = await file.read(MAX_ROSTER_CSV_BYTES + 1)
    finally:
        await file.close()
    if len(raw) > MAX_ROSTER_CSV_BYTES:
        raise BadRequestError(
            t(
                "teachingClasses.csvTooLarge",
                size=MAX_ROSTER_CSV_BYTES // (1024 * 1024),
            )
        )
    # 設定查詢是同步 DB 工作，不放在 event loop 上跑
    domain = await run_in_threadpool(student_email_domain, session)
    return parse_roster_csv(raw, student_email_domain=domain)


def parse_roster_csv(raw: bytes, *, student_email_domain: str | None) -> list[str]:
    content = None
    # UTF-8 要先試：Excel「CSV UTF-8」開頭的 BOM 加一個英文字母剛好是兩個
    # 合法的 Big5 字，先用 cp950 解不會報錯，第一格就被解成亂碼（標題列
    # 沒被跳過、或第一位學生被默默漏掉）。真正的 Big5 位元組幾乎一定不是
    # 合法的 UTF-8，所以舊的 cp950 檔案仍會落到第二順位解出來。
    for encoding in ("utf-8-sig", "cp950"):
        try:
            content = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if content is None:
        raise BadRequestError(t("teachingClasses.csvDecodeFailed"))
    emails = []
    bare_ids = []
    first_value = True
    try:
        for row in csv.reader(io.StringIO(content)):
            if not row:
                continue
            value = row[0].strip().lstrip("﻿").strip()
            if not value:
                continue
            # 標題列＝第一個有內容的列，不是檔案的第 0 列：開頭多了空白列時
            # 標題照樣要跳過，否則「email」會被當成一位學生
            if first_value:
                first_value = False
                if value.lower() in _HEADER_VALUES:
                    continue
            if "@" in value:
                emails.append(value)
            elif student_email_domain:
                emails.append(f"{value}@{student_email_domain}")
            else:
                bare_ids.append(value)
    except csv.Error as exc:
        # csv.reader is lazy: oversized fields and other CSV errors surface
        # during iteration, not when the reader is constructed.
        raise BadRequestError(t("teachingClasses.csvDecodeFailed")) from exc
    # 沒設定網域就不猜：整份退回，讓老師改填完整信箱或請管理員設定網域
    if bare_ids:
        raise BadRequestError(
            t(
                "teachingClasses.csvStudentIdNeedsDomain",
                ids=", ".join(bare_ids[:_MAX_LISTED_STUDENT_IDS]),
                count=len(bare_ids),
            )
        )
    return emails
