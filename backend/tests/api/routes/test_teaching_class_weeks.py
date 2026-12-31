"""每週教材的存檔規則：檔案只能以 id 指定，移除時先進資源回收桶，永久刪除時
連磁碟檔一起清掉。

以前 ``PUT /weeks`` 直接把 client 送來的 ``storage_key`` 寫進資料庫，等於
任何老師都可以把別的班級的檔案掛進自己的週次；而且整批刪掉重建的寫法
會把磁碟上的舊檔留在原地。
"""

import uuid
from datetime import date, time
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.routes import teaching_classes as routes
from app.exceptions import BadRequestError, NotFoundError
from app.models import (
    AuditLog,
    TeachingClass,
    TeachingClassScheduleSlot,
    TeachingClassStatus,
    TeachingClassTaskFile,
    TeachingClassWeek,
)
from app.models.trash import get_with_trashed, with_trashed
from app.schemas.teaching_class import WeekFileIn
from app.services.teaching import class_lifecycle_service

TEACHER = SimpleNamespace(id=uuid.uuid4(), is_superuser=False, role="teacher")


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(
        engine,
        tables=[
            TeachingClass.__table__,  # type: ignore[arg-type]
            TeachingClassScheduleSlot.__table__,  # type: ignore[arg-type]
            TeachingClassWeek.__table__,  # type: ignore[arg-type]
            TeachingClassTaskFile.__table__,  # type: ignore[arg-type]
            AuditLog.__table__,  # type: ignore[arg-type]
        ],
    )
    with Session(engine) as session:
        yield session


@pytest.fixture(autouse=True)
def _task_file_root(monkeypatch, tmp_path):
    monkeypatch.setattr(routes.weekly_task_service, "TASK_FILE_ROOT", tmp_path)
    monkeypatch.setattr(routes, "_serialize", lambda _session, item: {"id": str(item.id)})
    return tmp_path


def _class(db: Session, *, status=TeachingClassStatus.active) -> TeachingClass:
    item = TeachingClass(
        owner_id=TEACHER.id,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 15),
        status=status,
    )
    db.add(item)
    db.flush()
    _slot(db, item, 1, time(13, 10), time(16, 0))
    db.commit()
    db.refresh(item)
    return item


def _slot(
    db: Session, item: TeachingClass, weekday: int, start: time, end: time
) -> TeachingClassScheduleSlot:
    slot = TeachingClassScheduleSlot(
        class_id=item.id, weekday=weekday, start_time=start, end_time=end
    )
    db.add(slot)
    db.flush()
    return slot


def _week(
    db: Session,
    item: TeachingClass,
    number: int,
    day: date,
    slot: TeachingClassScheduleSlot | None = None,
) -> TeachingClassWeek:
    """一次上課；沒指定時段就掛在班級原本的那一段（週二下午）。"""
    slot_id = (
        slot.id
        if slot is not None
        else db.exec(
            select(TeachingClassScheduleSlot.id).where(
                TeachingClassScheduleSlot.class_id == item.id,
                TeachingClassScheduleSlot.weekday == 1,
            )
        ).one()
    )
    week = TeachingClassWeek(
        class_id=item.id, slot_id=slot_id, week_number=number, session_date=day
    )
    db.add(week)
    db.commit()
    db.refresh(week)
    return week


def _file(db: Session, week: TeachingClassWeek, root, name: str) -> TeachingClassTaskFile:
    storage_key = f"{uuid.uuid4().hex}.task"
    (root / storage_key).write_bytes(b"lab")
    row = TeachingClassTaskFile(
        week_id=week.id, filename=name, storage_key=storage_key
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _body(week: TeachingClassWeek, *, files=(), title="Linux 權限"):
    return [
        routes.WeekIn(
            id=week.id,
            title=title,
            status="published",
            files=[WeekFileIn(id=file_id) for file_id in files],
        )
    ]


def test_week_content_is_updated_in_place_and_keeps_the_file(db, _task_file_root):
    item = _class(db)
    week = _week(db, item, 1, date(2026, 9, 8))
    task_file = _file(db, week, _task_file_root, "lab1.pdf")

    routes.replace_weeks(item.id, _body(week, files=[task_file.id]), db, TEACHER)

    rows = list(db.exec(select(TeachingClassWeek)).all())
    assert [(row.id, row.title) for row in rows] == [(week.id, "Linux 權限")]
    stored = db.exec(select(TeachingClassTaskFile)).one()
    assert stored.id == task_file.id
    assert (_task_file_root / stored.storage_key).exists()


def test_dropping_a_file_from_the_week_also_removes_it_from_disk(db, _task_file_root):
    item = _class(db)
    week = _week(db, item, 1, date(2026, 9, 8))
    task_file = _file(db, week, _task_file_root, "lab1.pdf")
    blob = _task_file_root / task_file.storage_key

    routes.replace_weeks(item.id, _body(week), db, TEACHER)

    # 移出清單只是移進資源回收桶：週次上看不到，紀錄與磁碟檔都留著，還原得回來
    assert db.exec(select(TeachingClassTaskFile)).all() == []
    trashed = get_with_trashed(db, TeachingClassTaskFile, task_file.id)
    assert trashed.trashed_by_id == TEACHER.id
    assert blob.exists()

    # 永久刪除才連磁碟檔一起清掉
    class_lifecycle_service.purge_task_file(db, trashed)
    assert db.exec(with_trashed(select(TeachingClassTaskFile))).all() == []
    assert not blob.exists()


def test_a_file_from_another_class_cannot_be_attached(db, _task_file_root):
    item = _class(db)
    week = _week(db, item, 1, date(2026, 9, 8))
    other = _class(db)
    other_week = _week(db, other, 1, date(2026, 9, 8))
    stolen = _file(db, other_week, _task_file_root, "secret.pdf")

    with pytest.raises(NotFoundError):
        routes.replace_weeks(item.id, _body(week, files=[stolen.id]), db, TEACHER)


def test_the_list_must_be_exactly_the_meetings_of_the_class(db, _task_file_root):
    """課次有哪幾列由課表決定：多一列、少一列、別班的列都不收。"""
    item = _class(db)
    first = _week(db, item, 1, date(2026, 9, 1))
    second = _week(db, item, 2, date(2026, 9, 8))
    other_week = _week(db, _class(db), 1, date(2026, 9, 1))

    for body in (
        _body(first),
        [*_body(first), *_body(second), *_body(other_week)],
        [*_body(first), *_body(other_week)],
        [*_body(first), *_body(first)],
    ):
        with pytest.raises(BadRequestError):
            routes.replace_weeks(item.id, body, db, TEACHER)

    assert [row.title for row in db.exec(select(TeachingClassWeek)).all()] == [""] * 3


def test_two_meetings_in_the_same_week_keep_their_own_content(db, _task_file_root):
    """一週上兩次：同一週的兩次各有自己的主題與教材，日期由課表決定。"""
    item = _class(db)
    thursday = _slot(db, item, 3, time(9, 10), time(12, 0))
    lecture = _week(db, item, 1, date(2026, 9, 1))
    lab = _week(db, item, 1, date(2026, 9, 3), thursday)
    handout = _file(db, lab, _task_file_root, "lab1.pdf")

    routes.replace_weeks(
        item.id,
        [
            *_body(lab, files=[handout.id], title="實作"),
            *_body(lecture, title="講課"),
        ],
        db,
        TEACHER,
    )

    rows = {row.id: row for row in db.exec(select(TeachingClassWeek)).all()}
    assert (rows[lecture.id].title, rows[lecture.id].session_date) == (
        "講課",
        date(2026, 9, 1),
    )
    assert (rows[lab.id].title, rows[lab.id].session_date) == (
        "實作",
        date(2026, 9, 3),
    )
    assert db.exec(select(TeachingClassTaskFile)).one().week_id == lab.id


def test_client_cannot_choose_the_storage_key():
    """WeekFileIn 只認 id；storage_key 連欄位都不存在。"""
    file_in = WeekFileIn.model_validate(
        {"id": str(uuid.uuid4()), "storage_key": "../../.env", "filename": "x.pdf"}
    )
    assert not hasattr(file_in, "storage_key")


def test_week_target_must_be_a_machine_of_the_class(db: Session) -> None:
    from app.models import TeachingClassMachineNode

    TeachingClassMachineNode.__table__.create(db.get_bind())  # type: ignore[attr-defined]
    item = _class(db)
    week_id = _week(db, item, 1, date(2026, 9, 1)).id
    db.add(
        TeachingClassMachineNode(
            class_id=item.id,
            node_key="web",
            source_type="custom",
            custom_image_ref="local:vztmpl/debian.tar.zst",
            name="web",
            role="web",
            resource_type="lxc",
            cpu=1,
            memory_mb=512,
            disk_gb=8,
        )
    )
    db.commit()

    with pytest.raises(BadRequestError):
        routes.replace_weeks(
            item.id,
            [routes.WeekIn(id=week_id, target_node_key="db")],
            db,
            TEACHER,
        )

    routes.replace_weeks(
        item.id,
        [routes.WeekIn(id=week_id, target_node_key=" web ")],
        db,
        TEACHER,
    )
    week = db.exec(select(TeachingClassWeek).where(TeachingClassWeek.class_id == item.id)).one()
    assert week.target_node_key == "web"


def test_blank_week_target_means_all_machines() -> None:
    week = routes.WeekIn(id=uuid.uuid4(), target_node_key="  ")
    assert week.target_node_key is None


def test_published_week_without_a_title_is_rejected_without_writing(db, _task_file_root):
    """已發布的週次主題不可空白：學生端直接用主題當標題，空白會顯示成沒有名稱的週次。"""
    item = _class(db)
    week = _week(db, item, 1, date(2026, 9, 8))
    week.title = "既有主題"
    db.add(week)
    db.commit()

    for title in ("", "   "):
        with pytest.raises(BadRequestError):
            routes.replace_weeks(
                item.id,
                [routes.WeekIn(id=week.id, title=title, status="published")],
                db,
                TEACHER,
            )

    db.expire_all()
    row = db.exec(
        select(TeachingClassWeek).where(TeachingClassWeek.class_id == item.id)
    ).one()
    assert (row.title, row.status) == ("既有主題", "draft")


def test_draft_week_may_have_a_blank_title(db, _task_file_root):
    item = _class(db)
    week = _week(db, item, 1, date(2026, 9, 8))

    routes.replace_weeks(
        item.id,
        [routes.WeekIn(id=week.id, title="", status="draft")],
        db,
        TEACHER,
    )

    db.expire_all()
    row = db.exec(
        select(TeachingClassWeek).where(TeachingClassWeek.class_id == item.id)
    ).one()
    assert (row.title, row.status) == ("", "draft")
