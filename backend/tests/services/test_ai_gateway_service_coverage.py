"""app/services/llm_gateway/ai_gateway_service.py 的補強測試（審核、金鑰管理、監控聚合）。"""

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, delete, select

from app.core.config import settings
from app.exceptions import AppError, BadRequestError, NotFoundError
from app.features.ai.config import settings as ai_api_settings
from app.models import (
    USAGE_SOURCE_API_KEY,
    USAGE_SOURCE_PLATFORM,
    AIAPICredential,
    AIAPIRequest,
    AIAPIRequestStatus,
    AIAPIUsage,
    User,
    UserRole,
)
from app.repositories import user as user_repo
from app.schemas import AIAPIRequestCreate, AIAPIRequestReview, UserCreate
from app.services.llm_gateway import ai_gateway_service as svc

# 監控測試的資料放在遠古時段，避免與同一測試庫其他資料互相干擾
WINDOW_START = datetime(2001, 3, 10, 0, 0, tzinfo=UTC)
WINDOW_END = datetime(2001, 3, 12, 0, 0, tzinfo=UTC)


def _user(db: Session, *, role: UserRole = UserRole.student) -> User:
    user = user_repo.create_user(
        session=db,
        user_create=UserCreate(
            email=f"b17-ai-{uuid.uuid4().hex[:10]}@example.com",
            password="strongpass123",
            full_name="B17 Coverage",
        ),
    )
    user.role = role
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _admin(db: Session) -> User:
    admin = user_repo.get_user_by_email(session=db, email=settings.FIRST_SUPERUSER)
    assert admin is not None
    return admin


def _request(db: Session, user: User) -> uuid.UUID:
    return svc.create_request(
        session=db,
        request_in=AIAPIRequestCreate(
            purpose="Gateway coverage test request purpose",
            api_key_name="b17",
            duration="30d",
        ),
        user=user,
    ).id


def _credential(db: Session, user: User) -> AIAPICredential:
    request_id = _request(db, user)
    svc.review_request(
        session=db,
        request_id=request_id,
        review_data=AIAPIRequestReview(
            status=AIAPIRequestStatus.approved, review_comment="  ok  "
        ),
        reviewer=_admin(db),
    )
    return db.exec(
        select(AIAPICredential).where(AIAPICredential.request_id == request_id)
    ).one()


@pytest.fixture
def usage_cleanup(db: Session) -> Iterator[list[uuid.UUID]]:
    user_ids: list[uuid.UUID] = []
    yield user_ids
    db.rollback()
    if user_ids:
        db.exec(delete(AIAPIUsage).where(AIAPIUsage.user_id.in_(user_ids)))  # type: ignore[attr-defined]
        db.commit()


# ---- 申請與審核 --------------------------------------------------------


def test_list_all_requests_with_and_without_status(db: Session) -> None:
    user = _user(db)
    request_id = _request(db, user)

    pending = svc.list_all_requests(
        session=db, status=AIAPIRequestStatus.pending, limit=1000
    )
    assert any(item.id == request_id for item in pending.data)
    assert pending.count >= 1
    everything = svc.list_all_requests(session=db, limit=1000)
    assert everything.count >= pending.count


def test_get_request_found_and_missing(db: Session) -> None:
    user = _user(db)
    request_id = _request(db, user)

    public = svc.get_request(session=db, request_id=request_id, current_user=user)
    assert public.id == request_id
    assert public.user_email == user.email

    with pytest.raises(NotFoundError):
        svc.get_request(session=db, request_id=uuid.uuid4(), current_user=user)


def test_review_unknown_request_is_not_found(db: Session) -> None:
    with pytest.raises(NotFoundError):
        svc.review_request(
            session=db,
            request_id=uuid.uuid4(),
            review_data=AIAPIRequestReview(status=AIAPIRequestStatus.rejected),
            reviewer=_admin(db),
        )
    db.rollback()


def test_approval_requires_public_base_url(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user(db)
    request_id = _request(db, user)
    monkeypatch.setattr(ai_api_settings, "ai_api_public_base_url", "   ")

    with pytest.raises(BadRequestError):
        svc.review_request(
            session=db,
            request_id=request_id,
            review_data=AIAPIRequestReview(status=AIAPIRequestStatus.approved),
            reviewer=_admin(db),
        )
    db.rollback()
    assert db.get(AIAPIRequest, request_id).status == AIAPIRequestStatus.pending  # type: ignore[union-attr]


# ---- 金鑰管理 ----------------------------------------------------------


def test_manageable_credential_not_found_paths(db: Session) -> None:
    user = _user(db)
    with pytest.raises(NotFoundError):
        svc.rotate_credential(session=db, credential_id=uuid.uuid4(), current_user=user)
    db.rollback()
    with pytest.raises(NotFoundError):
        svc.update_credential_name(
            session=db, credential_id=uuid.uuid4(), name="x", current_user=user
        )
    db.rollback()


def test_rotate_revoked_credential_is_rejected(db: Session) -> None:
    user = _user(db)
    credential = _credential(db, user)
    credential.revoked_at = datetime.now(UTC)
    db.add(credential)
    db.commit()

    with pytest.raises(BadRequestError):
        svc.rotate_credential(
            session=db, credential_id=credential.id, current_user=user
        )
    db.rollback()


def test_rotation_integrity_error_after_concurrent_rotation(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user(db)
    credential = _credential(db, user)
    original_rollback = db.rollback

    def fail_commit() -> None:
        raise IntegrityError("insert", {}, Exception("duplicate"))

    monkeypatch.setattr(db, "commit", fail_commit)
    # 不真的 rollback：讓 session.get 拿到「另一個交易已撤銷」的來源金鑰
    monkeypatch.setattr(db, "rollback", lambda: None)
    try:
        with pytest.raises(BadRequestError):
            svc.rotate_credential(
                session=db, credential_id=credential.id, current_user=user
            )
    finally:
        monkeypatch.undo()
        original_rollback()


def test_rotation_integrity_error_is_reraised_when_source_still_active(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user(db)
    credential = _credential(db, user)

    def fail_commit() -> None:
        raise IntegrityError("insert", {}, Exception("other"))

    monkeypatch.setattr(db, "commit", fail_commit)
    try:
        with pytest.raises(IntegrityError):
            svc.rotate_credential(
                session=db, credential_id=credential.id, current_user=user
            )
    finally:
        monkeypatch.undo()
        db.rollback()


def test_update_credential_name(db: Session) -> None:
    user = _user(db)
    credential = _credential(db, user)

    renamed = svc.update_credential_name(
        session=db, credential_id=credential.id, name="renamed", current_user=user
    )
    assert renamed.api_key_name == "renamed"

    svc.update_credential_name(
        session=db,
        credential_id=credential.id,
        name="by-admin",
        current_user=_admin(db),
    )
    db.refresh(credential)
    assert credential.api_key_name == "by-admin"

    credential.deleted_at = datetime.now(UTC)
    credential.revoked_at = credential.deleted_at
    db.add(credential)
    db.commit()
    with pytest.raises(NotFoundError):
        svc.update_credential_name(
            session=db, credential_id=credential.id, name="x", current_user=user
        )
    db.rollback()


def test_list_all_credentials_filters(db: Session) -> None:
    user = _user(db, role=UserRole.student)
    credential = _credential(db, user)
    since = credential.created_at - timedelta(seconds=1)

    active = svc.list_all_credentials(
        session=db,
        status="active",
        query=user.email,
        user_roles=["student"],
        created_after=since,
    )
    assert [item.id for item in active.data] == [credential.id]
    assert active.data[0].status == "active"
    assert active.active_count == 1

    inactive = svc.list_all_credentials(
        session=db,
        status="inactive",
        user_email=user.email,
        user_roles=["student"],
        created_after=since,
    )
    assert inactive.data == []
    assert inactive.total_count == 1


# ---- 日期工具 ----------------------------------------------------------


def test_as_date_accepts_datetime_date_and_string() -> None:
    assert svc._as_date(datetime(2026, 1, 2, 3, 4)) == date(2026, 1, 2)
    assert svc._as_date(date(2026, 1, 3)) == date(2026, 1, 3)
    assert svc._as_date("2026-01-04T00:00:00") == date(2026, 1, 4)


def test_daily_buckets_skip_zero_fill_for_huge_ranges() -> None:
    buckets = svc._daily_usage_buckets(
        [(date(2026, 1, 5), 2, 10, 5), ("2026-01-05", None, None, None)],
        start_date=datetime(2020, 1, 1, tzinfo=UTC),
        end_date=datetime(2026, 2, 1, tzinfo=UTC),
    )
    assert buckets == [
        {
            "date": date(2026, 1, 5),
            "requests": 2,
            "input_tokens": 10,
            "output_tokens": 5,
        }
    ]


def test_monitoring_bucket_datetime_parsing() -> None:
    naive = datetime(2026, 1, 1, 10)
    aware = datetime(2026, 1, 1, 10, tzinfo=UTC)
    assert svc._monitoring_bucket_datetime(naive) == aware
    assert svc._monitoring_bucket_datetime(aware) is aware
    assert svc._monitoring_bucket_datetime("2026-01-01 10:00:00") == aware
    assert svc._monitoring_bucket_datetime("2026-01-01T10:00:00Z") == aware
    assert svc._monitoring_bucket_datetime("not-a-date") is None
    assert svc._monitoring_bucket_datetime(12345) is None


def test_monitoring_overview_rejects_unknown_bucket(db: Session) -> None:
    with pytest.raises(ValueError):
        svc.get_monitoring_overview(session=db, bucket="week")


# ---- 監控聚合（真 PostgreSQL） ----------------------------------------


def _seed_monitoring_data(
    db: Session, cleanup: list[uuid.UUID]
) -> tuple[User, User, AIAPICredential]:
    proxy_user = _user(db)
    template_user = _user(db, role=UserRole.teacher)
    cleanup.extend([proxy_user.id, template_user.id])
    credential = _credential(db, proxy_user)
    at = WINDOW_START + timedelta(hours=5)
    previous = WINDOW_START - timedelta(hours=5)
    rows = [
        AIAPIUsage(
            user_id=proxy_user.id,
            source=USAGE_SOURCE_API_KEY,
            credential_id=credential.id,
            model_name="b17-proxy-model",
            call_type="chat_completion",
            input_tokens=10,
            output_tokens=5,
            request_duration_ms=100,
            status="success",
            created_at=at,
        ),
        AIAPIUsage(
            user_id=proxy_user.id,
            source=USAGE_SOURCE_API_KEY,
            credential_id=credential.id,
            model_name="b17-proxy-model",
            call_type="chat_completion",
            input_tokens=1,
            output_tokens=0,
            status="error",
            error_message="boom",
            created_at=at + timedelta(hours=1),
        ),
        AIAPIUsage(
            user_id=template_user.id,
            source=USAGE_SOURCE_PLATFORM,
            model_name="b17-template-model",
            call_type="recommend",
            preset="b17-preset",
            input_tokens=20,
            output_tokens=8,
            request_duration_ms=300,
            status="success",
            created_at=at,
        ),
        # 上一期（比較用）
        AIAPIUsage(
            user_id=proxy_user.id,
            source=USAGE_SOURCE_API_KEY,
            credential_id=credential.id,
            model_name="b17-proxy-model",
            call_type="chat_completion",
            input_tokens=2,
            output_tokens=2,
            request_duration_ms=50,
            status="error",
            created_at=previous,
        ),
    ]
    for row in rows:
        db.add(row)
    db.commit()
    return proxy_user, template_user, credential


def test_monitoring_overview_with_comparison(
    db: Session, usage_cleanup: list[uuid.UUID]
) -> None:
    _seed_monitoring_data(db, usage_cleanup)

    overview = svc.get_monitoring_overview(
        session=db, start_date=WINDOW_START, end_date=WINDOW_END, bucket="hour"
    )

    summary = overview["summary"]
    assert summary["total_calls"] == 3
    assert summary["failed_calls"] == 1
    assert summary["active_users"] == 2
    comparison = overview["comparison"]
    assert comparison["total_calls_delta"] == 2
    assert comparison["total_calls_percent"] == 200.0
    assert comparison["failed_calls_delta"] == 0
    assert comparison["error_rate_delta"] is not None
    assert comparison["avg_latency_ms_delta"] is not None
    assert [point["total_calls"] for point in overview["series"]] == [2, 1]
    first = overview["series"][0]
    assert first["proxy_calls"] == 1 and first["template_calls"] == 1
    assert first["avg_latency_ms"] == 200
    assert overview["series"][1]["avg_latency_ms"] is None
    models = {item["model_name"]: item for item in overview["model_breakdown"]}
    assert models["b17-proxy-model"]["failed_calls"] == 1
    assert models["b17-template-model"]["avg_latency_ms"] == 300


def test_monitoring_overview_without_template_by_day(
    db: Session, usage_cleanup: list[uuid.UUID]
) -> None:
    _seed_monitoring_data(db, usage_cleanup)

    overview = svc.get_monitoring_overview(
        session=db,
        start_date=WINDOW_START,
        end_date=WINDOW_END,
        bucket="day",
        include_template=False,
    )
    assert overview["summary"]["total_calls"] == 2
    assert [point["template_calls"] for point in overview["series"]] == [0]
    assert [item["model_name"] for item in overview["model_breakdown"]] == [
        "b17-proxy-model"
    ]

    stats = svc.get_monitoring_stats(
        session=db,
        start_date=WINDOW_START,
        end_date=WINDOW_END,
        include_template=False,
    )
    assert stats["template_total_calls"] == 0
    assert stats["models_used"] == ["b17-proxy-model"]
    assert stats["success_rate"] == 50


def test_monitoring_overview_skips_unparseable_buckets(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        svc,
        "_monitoring_bucket_rows",
        lambda **_: [("garbage", 1, 1, 0, 0, 0, 0)],
    )
    overview = svc.get_monitoring_overview(
        session=db,
        start_date=WINDOW_END + timedelta(days=1),
        end_date=WINDOW_END + timedelta(days=2),
    )
    assert overview["series"] == []
    assert overview["summary"]["total_calls"] == 0
    assert overview["comparison"]["error_rate_delta"] is None


def test_list_proxy_and_template_calls_with_filters(
    db: Session, usage_cleanup: list[uuid.UUID]
) -> None:
    proxy_user, template_user, credential = _seed_monitoring_data(db, usage_cleanup)

    proxy = svc.list_proxy_calls(
        session=db,
        user_id=proxy_user.id,
        model_name="b17-proxy",
        call_status="error",
        start_date=WINDOW_START,
        end_date=WINDOW_END,
    )
    assert proxy["count"] == 1
    [record] = proxy["data"]
    assert record["credential_id"] == credential.id
    assert record["user_email"] == proxy_user.email
    assert record["request_type"] == "chat_completion"

    template = svc.list_template_calls(
        session=db,
        user_id=template_user.id,
        call_type="recommend",
        preset="b17-preset",
        call_status="success",
        start_date=WINDOW_START,
        end_date=WINDOW_END,
    )
    assert template["count"] == 1
    assert template["data"][0]["preset"] == "b17-preset"
    assert template["data"][0]["e2e_output_tokens_per_second"] is None


def test_list_users_usage_rows_without_duration(
    db: Session, usage_cleanup: list[uuid.UUID]
) -> None:
    user = _user(db)
    usage_cleanup.append(user.id)
    credential = _credential(db, user)
    db.add(
        AIAPIUsage(
            user_id=user.id,
            source=USAGE_SOURCE_API_KEY,
            credential_id=credential.id,
            model_name="b17-nodur",
            call_type="chat_completion",
            status="success",
            created_at=WINDOW_END + timedelta(days=30),
        )
    )
    db.commit()
    window = (WINDOW_END + timedelta(days=29), WINDOW_END + timedelta(days=31))

    proxy_only = svc.list_users_usage(
        session=db,
        start_date=window[0],
        end_date=window[1],
        include_template=False,
    )
    assert proxy_only["data"][0]["avg_latency_ms"] is None
    combined = svc.list_users_usage(
        session=db, start_date=window[0], end_date=window[1]
    )
    assert combined["data"][0]["avg_latency_ms"] is None


# ---- SQLite 分桶後備 ---------------------------------------------------


@pytest.mark.parametrize("bucket", ["hour", "day"])
def test_monitoring_bucket_rows_sqlite_fallback(bucket: str) -> None:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    at = datetime(2026, 9, 9, 23, 30, tzinfo=UTC)
    try:
        with Session(engine) as session:
            session.add(
                AIAPIUsage(
                    source=USAGE_SOURCE_PLATFORM,
                    user_id=uuid.uuid4(),
                    call_type="chat",
                    model_name="m",
                    input_tokens=4,
                    output_tokens=2,
                    status="success",
                    created_at=at,
                )
            )
            session.commit()
            rows: list[Any] = svc._monitoring_bucket_rows(
                session=session,
                source=USAGE_SOURCE_PLATFORM,
                bucket=bucket,
                start_date=None,
                end_date=None,
            )
    finally:
        engine.dispose()

    expected = "2026-09-09 23:00:00" if bucket == "hour" else "2026-09-09 00:00:00"
    assert [row[0] for row in rows] == [expected]
    assert rows[0][1] == 1


# ---- 日期上下限：OverflowError 轉成 422 ---------------------------------


def test_default_usage_window_rejects_underflow_start() -> None:
    with pytest.raises(AppError) as exc_info:
        svc.default_usage_window(None, datetime.min.replace(tzinfo=UTC))
    assert exc_info.value.status_code == 422

    end = datetime(2026, 1, 31, tzinfo=UTC)
    assert svc.default_usage_window(None, end) == (end - timedelta(days=30), end)


def test_local_date_rejects_timezone_conversion_overflow() -> None:
    with pytest.raises(AppError) as exc_info:
        svc._local_date(
            datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC),
            ZoneInfo("Asia/Taipei"),
        )
    assert exc_info.value.status_code == 422
    with pytest.raises(AppError):
        svc._local_date(datetime.min.replace(tzinfo=UTC), ZoneInfo("America/New_York"))
    assert svc._local_date(
        datetime(2026, 9, 9, 23, 30, tzinfo=UTC), ZoneInfo("Asia/Taipei")
    ) == date(2026, 9, 10)


def test_daily_usage_buckets_rejects_end_date_overflow() -> None:
    with pytest.raises(AppError) as exc_info:
        svc._daily_usage_buckets(
            [],
            start_date=datetime(2026, 1, 1, tzinfo=UTC),
            end_date=datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC),
            zone=ZoneInfo("Asia/Taipei"),
        )
    assert exc_info.value.status_code == 422


def test_monitoring_overview_rejects_previous_period_underflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(svc, "get_monitoring_stats", lambda **_kwargs: {})
    monkeypatch.setattr(svc, "_monitoring_bucket_rows", lambda **_kwargs: [])
    monkeypatch.setattr(svc, "_monitoring_model_rows", lambda **_kwargs: [])
    with pytest.raises(AppError) as exc_info:
        svc.get_monitoring_overview(
            session=object(),  # type: ignore[arg-type]
            start_date=datetime.min.replace(tzinfo=UTC),
            end_date=datetime(2026, 1, 1, tzinfo=UTC),
            compare=True,
        )
    assert exc_info.value.status_code == 422


# ---- 服務層空白防護（繞過 schema 也擋得住） ------------------------------


def test_service_rejects_whitespace_only_request_and_name() -> None:
    with pytest.raises(BadRequestError):
        svc.create_request(
            session=None,  # type: ignore[arg-type]
            request_in=AIAPIRequestCreate.model_construct(
                purpose=" " * 10, api_key_name=" ", duration="30d"
            ),
            user=None,  # type: ignore[arg-type]
        )
    with pytest.raises(BadRequestError):
        svc.create_request(
            session=None,  # type: ignore[arg-type]
            request_in=AIAPIRequestCreate.model_construct(
                purpose="  abcdefg  ", api_key_name="ok", duration="30d"
            ),
            user=None,  # type: ignore[arg-type]
        )
    with pytest.raises(BadRequestError):
        svc.update_credential_name(
            session=None,  # type: ignore[arg-type]
            credential_id=uuid.uuid4(),
            name="   ",
            current_user=None,
        )


# ---- 清單預載申請人與審核人 ----------------------------------------------


def _sqlite_engine():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    return engine


def _sqlite_user(email: str, *, role: UserRole = UserRole.student) -> User:
    return User(
        email=email,
        hashed_password="test",
        full_name=email.split("@")[0],
        role=role,
    )


def test_list_all_requests_preloads_user_and_reviewer() -> None:
    engine = _sqlite_engine()
    user_selects: list[str] = []

    def _count_user_selects(conn, cursor, statement, parameters, context, executemany):
        if "FROM user" in statement:
            user_selects.append(statement)
        return statement, parameters

    try:
        with engine.connect() as connection:
            event.listen(connection, "before_cursor_execute", _count_user_selects)
            with Session(connection) as session:
                users = [
                    _sqlite_user(f"preload-{index}@example.com") for index in range(3)
                ]
                reviewer = _sqlite_user("reviewer@example.com", role=UserRole.admin)
                session.add_all([*users, reviewer])
                session.commit()
                session.add_all(
                    [
                        AIAPIRequest(
                            user_id=user.id,
                            purpose=f"預載測試用途編號 {index} 說明",
                            api_key_name=f"key-{index}",
                            duration="30d",
                            reviewer_id=reviewer.id if index == 0 else None,
                        )
                        for index, user in enumerate(users)
                    ]
                )
                session.commit()

                expected_emails = {user.email for user in users}
                second_user_id = users[1].id
                # 丟掉插入時留在 identity map 的物件，預載才需要真的查資料庫
                session.expunge_all()
                user_selects.clear()
                result = svc.list_all_requests(session=session, limit=100)
                assert result.count == 3
                assert {item.user_email for item in result.data} == expected_emails
                # user 與 reviewer 各一批預載；逐列 lazy 載入會是每個申請人各一次
                assert len(user_selects) == 2, user_selects

                mine = svc.list_requests_by_user(
                    session=session, user_id=second_user_id
                )
                assert [item.user_email for item in mine.data] == [
                    "preload-1@example.com"
                ]
    finally:
        engine.dispose()


def test_review_approval_for_deleted_applicant_is_actionable() -> None:
    engine = _sqlite_engine()
    try:
        with Session(engine) as session:
            applicant = _sqlite_user("deleted-applicant@example.com")
            reviewer = _sqlite_user("reviewer2@example.com", role=UserRole.admin)
            session.add_all([applicant, reviewer])
            session.commit()
            request = AIAPIRequest(
                user_id=applicant.id,
                purpose="已刪除申請人的待審申請說明文字",
                api_key_name="deleted-key",
                duration="30d",
            )
            session.add(request)
            session.commit()
            applicant.deleted_at = datetime.now(UTC)
            applicant.is_active = False
            session.add(applicant)
            session.commit()

            with pytest.raises(BadRequestError):
                svc.review_request(
                    session=session,
                    request_id=request.id,
                    review_data=AIAPIRequestReview(status=AIAPIRequestStatus.approved),
                    reviewer=reviewer,
                )
            session.rollback()
            assert (
                session.get(AIAPIRequest, request.id).status  # type: ignore[union-attr]
                == AIAPIRequestStatus.pending
            )

            rejected = svc.review_request(
                session=session,
                request_id=request.id,
                review_data=AIAPIRequestReview(status=AIAPIRequestStatus.rejected),
                reviewer=reviewer,
            )
            assert rejected.status == AIAPIRequestStatus.rejected
    finally:
        engine.dispose()


def test_list_all_requests_marks_deleted_applicant() -> None:
    """待審清單要標示申請人帳號已刪除的申請：還在清單裡，但看得出只能駁回。"""
    engine = _sqlite_engine()
    try:
        with Session(engine) as session:
            deleted = _sqlite_user("gone-applicant@example.com")
            normal = _sqlite_user("active-applicant@example.com")
            session.add_all([deleted, normal])
            session.commit()
            for applicant in (deleted, normal):
                session.add(
                    AIAPIRequest(
                        user_id=applicant.id,
                        purpose="刪除標示測試用途說明文字",
                        api_key_name=f"key-{applicant.id.hex[:6]}",
                        duration="30d",
                    )
                )
            session.commit()
            deleted.deleted_at = datetime.now(UTC)
            deleted.is_active = False
            session.add(deleted)
            session.commit()

            listed = svc.list_all_requests(
                session=session, status=AIAPIRequestStatus.pending
            )
            by_user = {item.user_id: item for item in listed.data}
            assert by_user[deleted.id].applicant_deleted is True
            assert by_user[normal.id].applicant_deleted is False
            assert listed.count >= 2
    finally:
        engine.dispose()


def test_list_all_credentials_search_treats_like_wildcards_as_literals() -> None:
    """憑證搜尋的底線與百分號是字面字元：user_1 不該帶出 user-1，100% 不該等同 100。"""
    engine = _sqlite_engine()
    try:
        with Session(engine) as session:
            at = datetime(2026, 9, 9, 12, tzinfo=UTC)
            users = [
                _sqlite_user(email)
                for email in (
                    "user_1@example.com",
                    "user-1@example.com",
                    "userA1@example.com",
                    "percent@example.com",
                    "plain@example.com",
                )
            ]
            session.add_all(users)
            session.commit()
            underscore = _seed_credential_for_last_used(
                session, users[0], prefix="ccai-user_1", created_at=at
            )
            _seed_credential_for_last_used(
                session, users[1], prefix="ccai-user-1", created_at=at
            )
            _seed_credential_for_last_used(
                session, users[2], prefix="ccai-userA1", created_at=at
            )
            percent = _seed_credential_for_last_used(
                session, users[3], prefix="100%key", created_at=at
            )
            _seed_credential_for_last_used(
                session, users[4], prefix="100key", created_at=at
            )
            session.commit()

            found = svc.list_all_credentials(session=session, query="user_1")
            assert [item.id for item in found.data] == [underscore.id]

            found = svc.list_all_credentials(session=session, query="100%")
            assert [item.id for item in found.data] == [percent.id]
    finally:
        engine.dispose()


def test_list_proxy_calls_model_search_treats_like_wildcards_as_literals() -> None:
    """呼叫紀錄的模型名稱搜尋同樣要把底線與百分號當字面字元。"""
    engine = _sqlite_engine()
    try:
        with Session(engine) as session:
            user = _sqlite_user("proxy-search@example.com")
            session.add(user)
            session.commit()
            credential = _seed_credential_for_last_used(
                session,
                user,
                prefix="ccai-proxy-search",
                created_at=datetime(2026, 9, 9, 12, tzinfo=UTC),
            )
            session.commit()
            for model_name in (
                "model_1",
                "model-1",
                "modelA1",
                "100%model",
                "100model",
            ):
                session.add(
                    AIAPIUsage(
                        user_id=user.id,
                        source=USAGE_SOURCE_API_KEY,
                        credential_id=credential.id,
                        model_name=model_name,
                        call_type="chat_completion",
                        status="success",
                        created_at=datetime(2026, 9, 9, 12, tzinfo=UTC),
                    )
                )
            session.commit()

            found = svc.list_proxy_calls(session=session, model_name="model_1")
            assert found["count"] == 1
            assert found["data"][0]["model_name"] == "model_1"

            found = svc.list_proxy_calls(session=session, model_name="100%")
            assert found["count"] == 1
            assert found["data"][0]["model_name"] == "100%model"
    finally:
        engine.dispose()


def test_list_calls_failed_includes_cancelled_and_excludes_success() -> None:
    """failed 要包含 error 與 cancelled，success 只列成功的；範本清單也要支援模型篩選。"""
    engine = _sqlite_engine()
    try:
        with Session(engine) as session:
            user = _sqlite_user("failed-status@example.com")
            session.add(user)
            session.commit()
            credential = _seed_credential_for_last_used(
                session,
                user,
                prefix="ccai-failed-status",
                created_at=datetime(2026, 9, 9, 12, tzinfo=UTC),
            )
            session.commit()
            at = datetime(2026, 9, 9, 12, tzinfo=UTC)
            for status in ("success", "error", "cancelled"):
                session.add(
                    AIAPIUsage(
                        user_id=user.id,
                        source=USAGE_SOURCE_API_KEY,
                        credential_id=credential.id,
                        model_name="failed-status-model",
                        call_type="chat_completion",
                        status=status,
                        created_at=at,
                    )
                )
            for model_name, status in (
                ("template-failed-model", "success"),
                ("template-failed-model", "error"),
                ("template-failed-model", "cancelled"),
                ("tmpl_1", "success"),
                ("tmpl-1", "success"),
            ):
                session.add(
                    AIAPIUsage(
                        user_id=user.id,
                        source=USAGE_SOURCE_PLATFORM,
                        model_name=model_name,
                        call_type="chat",
                        status=status,
                        created_at=at,
                    )
                )
            session.commit()

            failed = svc.list_proxy_calls(session=session, call_status="failed")
            assert failed["count"] == 2
            assert {row["status"] for row in failed["data"]} == {"error", "cancelled"}

            succeeded = svc.list_proxy_calls(session=session, call_status="success")
            assert succeeded["count"] == 1
            assert succeeded["data"][0]["status"] == "success"

            assert (
                svc.list_proxy_calls(session=session, call_status="error")["count"] == 1
            )

            template_failed = svc.list_template_calls(
                session=session, call_status="failed"
            )
            assert template_failed["count"] == 2
            assert {row["status"] for row in template_failed["data"]} == {
                "error",
                "cancelled",
            }

            by_model = svc.list_template_calls(
                session=session, model_name="template-failed"
            )
            assert by_model["count"] == 3

            literal = svc.list_template_calls(session=session, model_name="tmpl_1")
            assert literal["count"] == 1
            assert literal["data"][0]["model_name"] == "tmpl_1"
    finally:
        engine.dispose()


# ---- 管理員金鑰清單的最後使用時間只查本頁 ---------------------------------


def _seed_credential_for_last_used(
    session: Session, user: User, *, prefix: str, created_at: datetime
) -> AIAPICredential:
    request = AIAPIRequest(
        user_id=user.id,
        purpose=f"最後使用時間測試 {prefix}",
        api_key_name=prefix,
        duration="30d",
        status=AIAPIRequestStatus.approved,
    )
    session.add(request)
    session.flush()
    credential = AIAPICredential(
        user_id=user.id,
        request_id=request.id,
        base_url="https://example.com",
        api_key_encrypted="enc",
        api_key_prefix=prefix,
        api_key_name=prefix,
        created_at=created_at,
    )
    session.add(credential)
    session.flush()
    return credential


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def test_list_all_credentials_last_used_scoped_to_page() -> None:
    # 頁面只顯示兩把金鑰，最後使用時間的聚合不能掃整張 ai_api_usage
    engine = _sqlite_engine()
    try:
        with Session(engine) as session:
            user = _sqlite_user("last-used@example.com")
            session.add(user)
            session.commit()
            newest = _seed_credential_for_last_used(
                session,
                user,
                prefix="ccai-newest",
                created_at=datetime(2026, 9, 9, 12, tzinfo=UTC),
            )
            second = _seed_credential_for_last_used(
                session,
                user,
                prefix="ccai-second",
                created_at=datetime(2026, 9, 8, 12, tzinfo=UTC),
            )
            off_page = _seed_credential_for_last_used(
                session,
                user,
                prefix="ccai-offpage",
                created_at=datetime(2026, 9, 7, 12, tzinfo=UTC),
            )
            session.commit()

            def _usage_row(
                credential: AIAPICredential, created_at: datetime
            ) -> AIAPIUsage:
                return AIAPIUsage(
                    user_id=user.id,
                    source=USAGE_SOURCE_API_KEY,
                    credential_id=credential.id,
                    model_name="m",
                    call_type="chat_completion",
                    status="success",
                    created_at=created_at,
                )

            session.add_all(
                [
                    _usage_row(newest, datetime(2026, 9, 9, 15, tzinfo=UTC)),
                    _usage_row(newest, datetime(2026, 9, 9, 18, tzinfo=UTC)),
                    _usage_row(second, datetime(2026, 9, 8, 20, tzinfo=UTC)),
                    # 頁外金鑰的用量最多、時間也最新：若聚合沒限定本頁，
                    # 會把這些列也掃進來
                    _usage_row(off_page, datetime(2026, 9, 10, 9, tzinfo=UTC)),
                    _usage_row(off_page, datetime(2026, 9, 10, 10, tzinfo=UTC)),
                    _usage_row(off_page, datetime(2026, 9, 10, 11, tzinfo=UTC)),
                ]
            )
            session.commit()

            statements: list[str] = []

            def _capture(conn, cursor, statement, parameters, context, executemany):
                statements.append(statement)
                return statement, parameters

            event.listen(engine, "before_cursor_execute", _capture)
            result = svc.list_all_credentials(session=session, limit=2)

            assert result.count == 3
            assert [item.id for item in result.data] == [newest.id, second.id]
            by_id = {item.id: item for item in result.data}
            assert _as_utc(by_id[newest.id].last_used_at) == datetime(
                2026, 9, 9, 18, tzinfo=UTC
            )
            assert _as_utc(by_id[second.id].last_used_at) == datetime(
                2026, 9, 8, 20, tzinfo=UTC
            )

            usage_statements = [
                statement
                for statement in statements
                if "ai_api_usage" in statement.lower()
            ]
            assert usage_statements, "最後使用時間查詢應該有查 ai_api_usage"
            for statement in usage_statements:
                assert "credential_id" in statement.lower()
                assert " IN (" in statement.upper(), statement
    finally:
        engine.dispose()


# ---- 監控趨勢以瀏覽器時區切桶 ------------------------------------------------


@pytest.mark.parametrize("bucket", ["hour", "day"])
def test_monitoring_bucket_rows_sqlite_with_zone(bucket: str) -> None:
    engine = _sqlite_engine()
    try:
        with Session(engine) as session:
            session.add(
                AIAPIUsage(
                    source=USAGE_SOURCE_PLATFORM,
                    user_id=uuid.uuid4(),
                    call_type="chat",
                    model_name="m",
                    input_tokens=4,
                    output_tokens=2,
                    status="success",
                    # 2026-09-09 23:30 UTC = 2026-09-10 07:30 Asia/Taipei
                    created_at=datetime(2026, 9, 9, 23, 30, tzinfo=UTC),
                )
            )
            session.commit()
            rows: list[Any] = svc._monitoring_bucket_rows(
                session=session,
                source=USAGE_SOURCE_PLATFORM,
                bucket=bucket,
                start_date=None,
                end_date=datetime(2026, 9, 10, tzinfo=UTC),
                zone=ZoneInfo("Asia/Taipei"),
            )
    finally:
        engine.dispose()

    expected = "2026-09-10 07:00:00" if bucket == "hour" else "2026-09-10 00:00:00"
    assert [row[0] for row in rows] == [expected]
    assert rows[0][1] == 1


def test_monitoring_bucket_datetime_with_zone() -> None:
    taipei = ZoneInfo("Asia/Taipei")
    # naive 牆上時間是當地時間，要換回 UTC
    assert svc._monitoring_bucket_datetime(
        "2026-09-10 00:00:00", zone=taipei
    ) == datetime(2026, 9, 9, 16, tzinfo=UTC)
    assert svc._monitoring_bucket_datetime(
        datetime(2026, 9, 10, 7), zone=taipei
    ) == datetime(2026, 9, 9, 23, tzinfo=UTC)
    # 已帶時區的值不受 zone 影響
    assert svc._monitoring_bucket_datetime(
        "2026-09-10T07:00:00Z", zone=taipei
    ) == datetime(2026, 9, 10, 7, tzinfo=UTC)


class _PostgresCapturingSession:
    """假裝 PostgreSQL 的 session：把 _monitoring_bucket_rows 的語句留下來。"""

    def __init__(self) -> None:
        self.statements: list[Any] = []

    def get_bind(self) -> Any:
        return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    def exec(self, statement: Any) -> Any:
        self.statements.append(statement)
        return SimpleNamespace(all=lambda: [])


def test_monitoring_bucket_rows_postgres_expression_uses_zone() -> None:
    session = _PostgresCapturingSession()
    svc._monitoring_bucket_rows(
        session=session,  # type: ignore[arg-type]
        source=USAGE_SOURCE_API_KEY,
        bucket="day",
        start_date=None,
        end_date=None,
        zone=ZoneInfo("Asia/Taipei"),
    )
    assert len(session.statements) == 1
    sql = str(
        session.statements[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    # 先用 timezone() 換成當地牆上時間，再 date_trunc，不能直接對 UTC 切日
    assert "timezone" in sql.lower()
    assert "date_trunc" in sql.lower()
    assert "'Asia/Taipei'" in sql


def test_monitoring_overview_buckets_by_browser_timezone() -> None:
    engine = _sqlite_engine()
    try:
        with Session(engine) as session:
            session.add(
                AIAPIUsage(
                    source=USAGE_SOURCE_PLATFORM,
                    user_id=uuid.uuid4(),
                    model_name="m",
                    call_type="chat",
                    input_tokens=1,
                    output_tokens=1,
                    status="success",
                    # 台灣時間 2026-09-10 07:30，UTC 還是 9/9
                    created_at=datetime(2026, 9, 9, 23, 30, tzinfo=UTC),
                )
            )
            session.commit()
            overview = svc.get_monitoring_overview(
                session=session,
                start_date=datetime(2026, 9, 9, tzinfo=UTC),
                end_date=datetime(2026, 9, 10, tzinfo=UTC),
                bucket="day",
                tz="Asia/Taipei",
            )
    finally:
        engine.dispose()

    assert len(overview["series"]) == 1
    assert overview["series"][0]["total_calls"] == 1
    # 桶是「台北時間 9/10 午夜」這個瞬間，換回 UTC 是 9/9 16:00
    assert overview["series"][0]["bucket_start"] == datetime(2026, 9, 9, 16, tzinfo=UTC)
