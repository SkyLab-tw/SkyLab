#!/usr/bin/env python3
"""在 backend 容器內直接建立一次課程活動的導師與學生帳號。

用系統自己的 User model 與密碼雜湊（pwdlib Argon2）寫入資料庫，建出來的
帳號和從 API 建的完全相同，但不會寄出含密碼的開通信。已存在的帳號一律沿用、
不改密碼；已刪除、停用或註冊尚未核准的帳號，以及角色不符時直接失敗，
不去動別人的帳號。

在 runner 上以 stdin 傳進容器執行（不必重打 image）：

    docker exec -i -e STUDENT_COUNT -e STUDENT_EMAIL_PATTERN ... <backend> \
        python - < scripts/class-event/seed-accounts.py

所有設定都走環境變數，密碼不會出現在指令列或 log：

- STUDENT_COUNT             學生人數（預設 50）
- STUDENT_EMAIL_PATTERN     例如 ``student{n:03d}@gmail.com``
- STUDENT_PASSWORD_PATTERN  格式 ``<前綴>{n:03d}<後綴>``，前後綴自訂、不要寫進 repo（放 GitHub Secret）
- TEACHER_EMAIL             例如 ``teacher001@gmail.com``
- TEACHER_PASSWORD          導師密碼（放 GitHub Secret）
- DRY_RUN                   ``true`` 時只列出會建立哪些帳號
"""

from __future__ import annotations

import os
import sys

from pydantic import ValidationError
from sqlmodel import Session

from app.core.db import engine
from app.models import UserRole
from app.repositories import user as user_repo
from app.schemas import UserCreate
from app.services.user import audit_service


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None or not value.strip():
        sys.exit(f"缺少環境變數 {name}")
    return value.strip()


def _planned_accounts() -> list[tuple[str, str, UserRole, str]]:
    count = int(_env("STUDENT_COUNT", "50"))
    if not 1 <= count <= 500:
        sys.exit(f"STUDENT_COUNT 必須介於 1～500，收到 {count}")
    email_pattern = _env("STUDENT_EMAIL_PATTERN")
    password_pattern = _env("STUDENT_PASSWORD_PATTERN")
    accounts = [
        (
            _env("TEACHER_EMAIL").lower(),
            _env("TEACHER_PASSWORD"),
            UserRole.teacher,
            "導師",
        )
    ]
    for n in range(1, count + 1):
        accounts.append(
            (
                email_pattern.format(n=n).lower(),
                password_pattern.format(n=n),
                UserRole.student,
                f"學生 {n:03d}",
            )
        )
    emails = [email for email, *_ in accounts]
    if len(set(emails)) != len(emails):
        sys.exit("帳號樣板產生了重複的 email，請確認 STUDENT_EMAIL_PATTERN 含 {n}")
    return accounts


def _existing_account_problem(user, role: UserRole) -> str | None:
    """既有帳號能不能直接沿用；不能沿用時回傳原因。

    ``get_user_by_email`` 不過濾 ``deleted_at``，已刪除的帳號也會被查到；
    停用、註冊尚未核准的帳號同樣登不進去、也加不進班級名單。若只看角色，
    這些帳號會被計入「沿用既有」並回傳 0，問題要等 provision-class.py
    送出建機前才被發現，導師帳號停用時甚至不會在這一步被發現。
    """
    if getattr(user, "deleted_at", None) is not None:
        return "帳號已刪除"
    status = getattr(user, "registration_status", "approved")
    if status == "pending_email":
        return "尚未完成註冊（pending_email）"
    if status != "approved":
        return f"註冊尚未核准（{status}）"
    if not getattr(user, "is_active", True):
        return "帳號已停用"
    if user.role != role:
        return f"現有角色 {user.role.value}，需要 {role.value}"
    return None


def main() -> int:
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() == "true"
    accounts = _planned_accounts()
    created = existing = 0
    conflicts: list[str] = []

    with Session(engine) as session:
        for email, password, role, full_name in accounts:
            user = user_repo.get_user_by_email(session=session, email=email)
            if user is not None:
                problem = _existing_account_problem(user, role)
                if problem is not None:
                    conflicts.append(f"{email}（{problem}）")
                else:
                    existing += 1
                continue
            try:
                user_in = UserCreate(
                    email=email, password=password, role=role, full_name=full_name
                )
            except ValidationError as exc:
                sys.exit(f"{email} 不符合帳號格式：{exc.errors()[0]['msg']}")
            if dry_run:
                print(f"[dry-run] 會建立 {role.value:<7} {email}")
                created += 1
                continue
            user_repo.create_user(session=session, user_create=user_in)
            audit_service.log_action(
                session=session,
                user_id=None,
                action="user_create",
                details=f"Created user: {email}, role: {role.value} (class-event seed)",
                commit=False,
            )
            session.commit()
            created += 1

    verb = "會建立" if dry_run else "已建立"
    print(f"帳號：{verb} {created} 個，沿用既有 {existing} 個，共 {len(accounts)} 個")
    if conflicts:
        print("以下帳號無法沿用，未做任何修改：", file=sys.stderr)
        for line in conflicts:
            print(f"  - {line}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
