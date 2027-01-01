"""班級名單的加入：用 Email／CSV 指名、從群組匯入、可以上課後補加。

兩件事各只有一個答案，這裡每個入口都照用：

- 信箱怎麼讀：``roster_csv.normalize_email``。找既有帳號（不分大小寫）和替
  信箱留帳號（``roster_invite_service.invite_students``）都用它，同一格不會
  一邊查不到、一邊又留了一個同信箱的帳號。
- 誰能進名單：``class_lifecycle_service.roster_refusal``。

路由只做權限檢查、呼叫這裡，再把結果和班級一起回給前端。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.core.i18n import t
from app.exceptions import BadRequestError
from app.models import TeachingClass, TeachingClassStatus, TeachingClassStudent, User
from app.repositories import user as user_repo
from app.services.teaching import class_late_join_service
from app.services.teaching.class_lifecycle_service import (
    GROUP_IMPORT_ROLES,
    ROSTER_ROLES,
    roster_refusal,
)
from app.services.user import roster_csv, roster_invite_service, user_group_service

logger = logging.getLogger(__name__)

#: 同一個信箱有不只一個沒刪除的帳號（只差在大小寫的舊資料）：不挑其中一個，
#: 列在 unavailable 讓管理員處理
DUPLICATE_ACCOUNTS = "duplicate"


@dataclass
class RosterResult:
    """一次加入的結果，欄位就是加入學生端點回應裡名單的那幾欄。

    - ``not_found``：沒有帳號、可以改用「先加入名單」的信箱
    - ``invalid_role``：管理員帳號、開這個班的人（群組匯入再加上老師帳號）
    - ``invalid_email``：讀不出信箱、或不能拿來留帳號的值
    - ``unavailable``：有帳號但現在不能加入的，``{"email", "reason"}``；reason 是
      ``roster_refusal`` 的 deleted／inactive／pending_review／rejected，或
      ``DUPLICATE_ACCOUNTS``
    """

    added: int = 0
    not_found: list[str] = field(default_factory=list)
    invalid_role: list[str] = field(default_factory=list)
    invalid_email: list[str] = field(default_factory=list)
    unavailable: list[dict[str, str]] = field(default_factory=list)
    invited: list[str] = field(default_factory=list)
    invite_available: bool = False

    def as_response(self) -> dict[str, Any]:
        return asdict(self)


def add_students(
    session: Session,
    *,
    item: TeachingClass,
    emails: list[str],
    invite: bool,
    actor: Any,
) -> RosterResult:
    """用 Email 指名加入名單（CSV 匯入也走這裡）。

    準備中的班級只加進名單；可以上課的班級走補加，加入的學生立刻建機；其他
    狀態不能加入（封存的班級不會再變成可以上課，回名單已鎖定）。
    """
    if item.status == TeachingClassStatus.active:
        return _add_late(session, item=item, emails=emails, invite=invite, actor=actor)
    if item.status == TeachingClassStatus.archived:
        raise BadRequestError(t("teachingClasses.studentsLocked"))
    if item.status != TeachingClassStatus.planning:
        raise BadRequestError(t("teachingClasses.lateJoinOnlyWhenActive"))
    return _add_planning(session, item=item, emails=emails, invite=invite, actor=actor)


def import_group(
    session: Session, *, item: TeachingClass, group_id: uuid.UUID
) -> RosterResult:
    """把管理員建的群組（例如某一班）的成員一次加進準備中班級的名單。

    只複製匯入當下的成員：之後群組再異動不會改到這個班級。和逐筆輸入同一套
    規則，只是角色只收學生（``GROUP_IMPORT_ROLES``）：群組裡常有導師，整批帶
    進來會替他也建一套機器；要讓老師修課就用 Email 或 CSV 指名加入。
    """
    _lock_planning_class(session, item)
    members = user_group_service.get_member_users(session=session, group_id=group_id)
    enrolled = _enrolled_user_ids(session, item.id)
    result = RosterResult()
    joinable: list[User] = []
    for user in members:
        reason = roster_refusal(
            item, user, unregistered_ok=True, roles=GROUP_IMPORT_ROLES
        )
        _place(result, joinable, enrolled, user.email, user, reason)
    result.added = _enroll(session, item, joinable)
    session.commit()
    return result


def remove_from_planning_rosters(session: Session, user_id: uuid.UUID) -> int:
    """帳號被刪除時，把他從還在準備中的班級名單拿掉（和老師在準備中移除學生一樣）。

    準備中的班級還沒建機，送出時建機的對象就是名單列：留著的話會替已刪除、沒有人
    能登入的帳號建一套機器（例如管理員關掉註冊後，刪掉老師先加入名單的帳號）。
    已經送出的班級不動，那些名單列是上課紀錄；能刪帳號就代表他名下已經沒有機器。
    不 commit，跟刪除帳號同一個交易。
    """
    rows = session.exec(
        select(TeachingClassStudent)
        .join(
            TeachingClass, col(TeachingClass.id) == col(TeachingClassStudent.class_id)
        )
        .where(
            TeachingClassStudent.user_id == user_id,
            TeachingClass.status == TeachingClassStatus.planning,
        )
    ).all()
    for row in rows:
        session.delete(row)
    return len(rows)


def _add_planning(
    session: Session,
    *,
    item: TeachingClass,
    emails: list[str],
    invite: bool,
    actor: Any,
) -> RosterResult:
    _lock_planning_class(session, item)
    enrolled = _enrolled_user_ids(session, item.id)
    result = RosterResult()
    joinable = _resolve(session, item, emails, result, enrolled, unregistered_ok=True)
    # 學生還沒註冊也要先建機：老師確認信箱沒打錯後再送一次，替這些信箱留帳號
    if invite and result.not_found:
        created, invalid, taken = roster_invite_service.invite_students(
            session=session,
            emails=result.not_found,
            actor_id=actor.id,
            class_id=item.id,
        )
        result.not_found = []
        result.invalid_email.extend(invalid)
        for user in created:
            enrolled.add(user.id)
            joinable.append(user)
            result.invited.append(user.email)
        # 查完到留帳號之間剛好有人用這些信箱註冊了：照同一套規則再判斷一次
        joinable.extend(
            _resolve(session, item, taken, result, enrolled, unregistered_ok=True)
        )
    result.added = _enroll(session, item, joinable)
    session.commit()
    # 找不到的信箱能不能改用「先加入名單」：平台沒開放任何註冊途徑時不行
    result.invite_available = bool(
        result.not_found
    ) and roster_invite_service.invite_available(session)
    return result


def _add_late(
    session: Session,
    *,
    item: TeachingClass,
    emails: list[str],
    invite: bool,
    actor: Any,
) -> RosterResult:
    """可以上課的班級補加學生：名單列與建機由 ``class_late_join_service`` 一次寫入。

    只加入已經完成註冊、能用的帳號：還沒註冊的帳號會在學生註冊前就拿到機器。
    所以不邀請找不到的信箱，別處先替信箱留下、還沒完成註冊的帳號也和找不到
    一樣退回在 ``not_found``，不建任何東西；``invite_available`` 一律是 False，
    帶 ``invite`` 直接拒絕。
    """
    if invite:
        raise BadRequestError(t("teachingClasses.lateJoinInviteNotAllowed"))
    enrolled = _enrolled_user_ids(session, item.id)
    result = RosterResult()
    joinable = _resolve(session, item, emails, result, enrolled, unregistered_ok=False)
    if joinable:
        result.added = class_late_join_service.add_students(
            session, item=item, users=joinable, actor=actor
        )
    return result


def _resolve(
    session: Session,
    item: TeachingClass,
    values: list[str],
    result: RosterResult,
    enrolled: set[uuid.UUID],
    *,
    unregistered_ok: bool,
) -> list[User]:
    """把名單上的值讀成帳號，回傳可以加入、還不在名單上的；其餘記進 ``result``。

    同一個人寫了兩次（大小寫、通訊錄格式不同）只算一次。``enrolled`` 是名單上
    的 user id，回傳的帳號會加進去。
    """
    # 讀出來的信箱 → 老師寫的原樣（第一次出現的那個），格式錯誤時回原樣才認得出來
    wanted: dict[str, str] = {}
    for raw in values:
        value = raw.strip()
        if not value:
            continue
        email = roster_csv.normalize_email(value)
        if email is None:
            _note(result.invalid_email, value)
        else:
            wanted.setdefault(email, value)
    accounts = user_repo.users_by_email_ignoring_case(session=session, emails=wanted)
    joinable: list[User] = []
    for email, value in wanted.items():
        found = accounts.get(email, [])
        live = [user for user in found if user.deleted_at is None]
        if len(live) > 1:
            logger.warning(
                "Roster email %s matches %s accounts; not adding any of them",
                email,
                len(live),
            )
            result.unavailable.append({"email": email, "reason": DUPLICATE_ACCOUNTS})
            continue
        if not found:
            # 找不到的信箱會被當成可以先加入名單：留不了帳號的值算格式錯誤
            if roster_invite_service.can_reserve(email):
                _note(result.not_found, email)
            else:
                _note(result.invalid_email, value)
            continue
        # 已刪除的帳號仍佔著信箱：只剩刪除的就照「已刪除」回，不當成找不到
        user = live[0] if live else found[0]
        reason = roster_refusal(
            item, user, unregistered_ok=unregistered_ok, roles=ROSTER_ROLES
        )
        _place(result, joinable, enrolled, email, user, reason)
    return joinable


def _place(
    result: RosterResult,
    joinable: list[User],
    enrolled: set[uuid.UUID],
    email: str,
    user: User,
    reason: str | None,
) -> None:
    """依 ``roster_refusal`` 的答案把帳號放進可加入或回應的對應欄位。"""
    if reason is None:
        if user.id not in enrolled:
            enrolled.add(user.id)
            joinable.append(user)
    elif reason in ("owner", "role"):
        _note(result.invalid_role, email)
    elif reason == "unregistered":
        # 補加不收還沒完成註冊的帳號：和找不到的信箱一樣退回
        _note(result.not_found, email)
    else:
        result.unavailable.append({"email": email, "reason": reason})


def _note(bucket: list[str], value: str) -> None:
    if value not in bucket:
        bucket.append(value)


def _enrolled_user_ids(session: Session, class_id: uuid.UUID) -> set[uuid.UUID]:
    """名單上的 user id（含老師自己那一列）。"""
    return set(
        session.exec(
            select(TeachingClassStudent.user_id).where(
                TeachingClassStudent.class_id == class_id
            )
        ).all()
    )


def _lock_planning_class(session: Session, item: TeachingClass) -> None:
    """鎖住班級列並重讀狀態；不是準備中或已鎖定就拒絕。

    兩個請求同時加入同一班時，後一個要等前一個 commit 才讀得到名單：
    不加鎖的話兩邊都讀到沒有對方的學生，後 commit 的那個撞
    ``uq_teaching_class_student`` 整批以 500 失敗。用排他列鎖和送出建機
    （``provision_class``）一前一後：送出建機先 commit ``locked_at`` 再逐節點
    送工作，那段期間狀態仍是 planning，只看 status 會把人加進已經預留完的
    名單之外。SQLite 沒有列鎖，只會重讀。鎖要持有到呼叫端 commit，呼叫端
    不可中途 commit（``roster_invite_service.invite_students`` 不 commit）。
    """
    session.refresh(item, with_for_update=True)
    if item.status != TeachingClassStatus.planning or item.locked_at is not None:
        raise BadRequestError(t("teachingClasses.studentsLocked"))


def _enrollment_exists(
    session: Session, class_id: uuid.UUID, user_id: uuid.UUID
) -> bool:
    """名單上是不是已經有這位學生的列。"""
    return (
        session.exec(
            select(TeachingClassStudent).where(
                TeachingClassStudent.class_id == class_id,
                TeachingClassStudent.user_id == user_id,
            )
        ).first()
        is not None
    )


def _enroll(session: Session, item: TeachingClass, users: list[User]) -> int:
    """把可加入的學生寫進名單，回傳實際新增幾列。

    寫入前逐筆重查名單：呼叫端讀名單和寫入之間若仍有並行插入（例如鎖
    還沒生效的舊交易），已在名單上的學生不再重複寫入撞唯一鍵。重查仍可能
    漏掉剛 commit 的列，所以每筆用儲存點寫入並 flush：撞上
    ``uq_teaching_class_student`` 時只回滾這一筆，跳過已在名單上的人，
    不讓整批（包括同批先留的待註冊帳號）一起以 500 失敗。其他完整性錯誤
    （例如外鍵）不能當成重複：儲存點回滾後重查名單，真的已在名單上才
    跳過，否則記 ERROR 並重新拋出，不讓學生無聲沒加入。
    """
    added = 0
    for user in users:
        if _enrollment_exists(session, item.id, user.id):
            continue
        try:
            with session.begin_nested():
                session.add(TeachingClassStudent(class_id=item.id, user_id=user.id))
                session.flush()
        except IntegrityError:
            if _enrollment_exists(session, item.id, user.id):
                continue
            logger.exception(
                "Failed to enroll user %s in teaching class %s", user.id, item.id
            )
            raise
        added += 1
    return added
