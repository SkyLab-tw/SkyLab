#!/usr/bin/env python3
"""在 backend 容器內為一次課程活動簽發短效的存取 token。

啟用 Cloudflare Turnstile 的部署上，provision-class.py 無法以帳密登入
（/login/access-token 需要 X-Turnstile-Token）；這支腳本直接在容器內用
平台自己的 ``app.core.security.create_access_token`` 簽發管理員與導師的
短效存取 token，workflow 再以環境變數（SKYLAB_ADMIN_TOKEN／TEACHER_TOKEN）
交給 provision-class.py，完全繞過登入端點。簽發時帶上該使用者的
``token_version``，否則後端的驗證會拒絕這個 token。

在 runner 上以 stdin 傳進容器執行（不必重打 image），執行方式和
seed-accounts.py 相同：

    docker exec -i -e SKYLAB_ADMIN_EMAIL -e TEACHER_EMAIL -e DRY_RUN \\
        "$BACKEND_CONTAINER" python - < scripts/class-event/issue-tokens.py

所有設定都走環境變數：

- SKYLAB_ADMIN_EMAIL      管理員帳號的 email（必填）
- TEACHER_EMAIL           導師帳號的 email（必填）
- DRY_RUN                 ``true`` 時 provision-class.py 只查映像、不以
                          導師身分操作；此時導師帳號「不存在」不算失敗，
                          只印管理員那一行（導師可能還沒由
                          seed-accounts.py 建立）。導師帳號存在但已刪除、
                          停用、註冊尚未核准或角色不對時仍失敗，因為
                          正式執行一定會遇到同一個問題。
- TOKEN_TTL_MINUTES       token 效期（分鐘，預設 180）。必須是
                          150～720 之間的整數：要比 workflow job 的上限
                          （150 分鐘）活得久，也不該簽出效期過長的
                          管理員 token。不合法時以非 0 結束。

輸出格式（workflow 會解析 stdout）：stdout 只印下面這些行，各佔一行，
除此之外 stdout 不可有任何其他內容；所有說明、警告與錯誤一律寫到
stderr，而且不可包含 token：

    SKYLAB_ADMIN_TOKEN=<token>
    TEACHER_TOKEN=<token>       # 只在簽發導師 token 時印

帳號必須存在、未刪除、註冊已核准、啟用中，且角色正確，否則以非 0
結束並在 stderr 寫明是哪個帳號、什麼原因。所有 token 都準備好之後
才一次印出，中途失敗時 stdout 保持為空。

token 等同該帳號的登入狀態：只能交給同一個 job 的後續步驟使用，
不可寫進日誌，也不可存成檔案或傳到其他 job。
"""

from __future__ import annotations

import os
import sys
from datetime import timedelta

from sqlmodel import Session

from app.core.db import engine
from app.core.security import create_access_token
from app.models import UserRole
from app.repositories import user as user_repo

DEFAULT_TOKEN_TTL_MINUTES = 180
MIN_TOKEN_TTL_MINUTES = 150
MAX_TOKEN_TTL_MINUTES = 720


def _required_env(name: str) -> str | None:
    """讀必填環境變數：去頭尾空白；缺失時寫 stderr 並回 None。"""
    value = os.environ.get(name, "").strip()
    if not value:
        print(f"缺少環境變數 {name}", file=sys.stderr)
        return None
    return value


def _parse_ttl_minutes() -> int | None:
    raw = os.environ.get("TOKEN_TTL_MINUTES")
    if raw is None or not raw.strip():
        return DEFAULT_TOKEN_TTL_MINUTES
    try:
        ttl = int(raw.strip())
    except ValueError:
        print(
            f"TOKEN_TTL_MINUTES 必須是 {MIN_TOKEN_TTL_MINUTES}～"
            f"{MAX_TOKEN_TTL_MINUTES} 之間的整數，收到 {raw.strip()!r}",
            file=sys.stderr,
        )
        return None
    if not MIN_TOKEN_TTL_MINUTES <= ttl <= MAX_TOKEN_TTL_MINUTES:
        print(
            f"TOKEN_TTL_MINUTES 必須介於 {MIN_TOKEN_TTL_MINUTES}～"
            f"{MAX_TOKEN_TTL_MINUTES} 分鐘，收到 {ttl}",
            file=sys.stderr,
        )
        return None
    return ttl


def _existing_account_problem(user, role: UserRole) -> str | None:
    """既有帳號能不能簽發 token；不能時回傳原因。

    這份檢查與 scripts/class-event/seed-accounts.py 的
    ``_existing_account_problem`` 必須保持一致：兩支腳本都以 stdin
    傳進容器執行、不能互相 import，所以各自保留一份，改了一邊要同步
    改另一邊。檢查順序與原因文字也比照 seed-accounts.py：
    ``get_user_by_email`` 不過濾 ``deleted_at``，已刪除的帳號也會被
    查到；停用、註冊尚未核准的帳號同樣登不進去。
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


def _issue_token(user, ttl_minutes: int) -> str:
    # 必須帶 token_version，否則後端 deps/auth 的檢查會拒絕這個 token。
    return create_access_token(
        user.id,
        expires_delta=timedelta(minutes=ttl_minutes),
        token_version=user.token_version,
    )


def main() -> int:
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() == "true"
    admin_email_raw = _required_env("SKYLAB_ADMIN_EMAIL")
    teacher_email_raw = _required_env("TEACHER_EMAIL")
    if admin_email_raw is None or teacher_email_raw is None:
        return 1
    ttl_minutes = _parse_ttl_minutes()
    if ttl_minutes is None:
        return 1
    admin_email = admin_email_raw.lower()
    teacher_email = teacher_email_raw.lower()

    # 先把要印的 token 都準備好，最後才一次印出：中途失敗時 stdout
    # 必須是空的，不可只印出一半。查詢或簽發的例外不吞掉，讓它往外拋。
    lines: list[str] = []
    with Session(engine) as session:
        admin = user_repo.get_user_by_email(session=session, email=admin_email)
        if admin is None:
            print(
                f"{admin_email}：找不到帳號，無法簽發管理員 token",
                file=sys.stderr,
            )
            return 1
        problem = _existing_account_problem(admin, UserRole.admin)
        if problem is not None:
            print(
                f"{admin_email}：{problem}，無法簽發管理員 token",
                file=sys.stderr,
            )
            return 1
        lines.append(f"SKYLAB_ADMIN_TOKEN={_issue_token(admin, ttl_minutes)}")

        teacher = user_repo.get_user_by_email(session=session, email=teacher_email)
        if teacher is None:
            if dry_run:
                # dry-run 不寫入帳號，導師可能還沒建立；provision-class.py
                # 的 dry-run 用不到導師 token，所以只說明、不算失敗。
                print(
                    f"{teacher_email}：找不到帳號，dry-run 不簽發導師 token",
                    file=sys.stderr,
                )
            else:
                print(
                    f"{teacher_email}：找不到帳號，無法簽發導師 token",
                    file=sys.stderr,
                )
                return 1
        else:
            problem = _existing_account_problem(teacher, UserRole.teacher)
            if problem is not None:
                print(
                    f"{teacher_email}：{problem}，無法簽發導師 token",
                    file=sys.stderr,
                )
                return 1
            lines.append(f"TEACHER_TOKEN={_issue_token(teacher, ttl_minutes)}")

    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
