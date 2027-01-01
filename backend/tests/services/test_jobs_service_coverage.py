"""jobs_service（任務聚合、清單與單筆明細）的分支覆蓋測試。"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.domain.resource_markers import (
    GPU_WAIT_LEGACY_WARNING,
    GPU_WAIT_MARKER,
    RESOURCE_DELETED_BY_USER_MARKER,
)
from app.models import (
    DeletionRequest,
    DeletionRequestStatus,
    SpecChangeRequest,
    SpecChangeRequestGpu,
    SpecChangeRequestStatus,
    SpecChangeType,
    TaskRecord,
    TaskRecordStatus,
    User,
    UserRole,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
)
from app.schemas.jobs import JobDetail, JobItem, JobKind, JobStatus
from app.services.jobs import jobs_service
from app.services.vm import spec_change_service

T0 = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)


def _admin() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), is_superuser=True, role="admin")


def _student(user_id: uuid.UUID | None = None) -> Any:
    return SimpleNamespace(
        id=user_id or uuid.uuid4(), is_superuser=False, role="student"
    )


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class _Session:
    """依 select 的實體回傳預設資料列；get() 從 objects 取。"""

    def __init__(
        self,
        rows: dict[Any, list[Any]] | None = None,
        objects: dict[tuple[Any, Any], Any] | None = None,
    ) -> None:
        self.rows = rows or {}
        self.objects = objects or {}
        self.entities: list[Any] = []
        self.statements: list[Any] = []
        self.rollbacks = 0

    def exec(self, stmt: Any) -> _Result:
        entity = stmt.column_descriptions[0]["entity"]
        self.entities.append(entity)
        self.statements.append(stmt)
        return _Result(self.rows.get(entity, []))

    def get(self, cls: Any, key: Any) -> Any:
        return self.objects.get((cls, key))

    def rollback(self) -> None:
        self.rollbacks += 1


def _job(status: JobStatus, minutes: int) -> JobItem:
    return JobItem(
        id=f"x:{uuid.uuid4()}",
        kind=JobKind.deletion,
        title="t",
        status=status,
        created_at=T0,
        updated_at=T0 + timedelta(minutes=minutes),
    )


# ─── 規格變更 ─────────────────────────────────────────────────────────────


def _spec(**overrides: Any) -> SpecChangeRequest:
    data: dict[str, Any] = {
        "vmid": 101,
        "user_id": uuid.uuid4(),
        "change_type": SpecChangeType.cpu,
        "reason": "need more",
        "created_at": T0,
    }
    data.update(overrides)
    return SpecChangeRequest(**data)


@pytest.mark.parametrize(
    ("overrides", "expected_status", "expected_message"),
    [
        ({"status": SpecChangeRequestStatus.pending}, JobStatus.pending, None),
        (
            {"status": SpecChangeRequestStatus.rejected},
            JobStatus.rejected,
            "申請已被駁回",
        ),
        ({"status": SpecChangeRequestStatus.cancelled}, JobStatus.cancelled, None),
        (
            {
                "status": SpecChangeRequestStatus.approved,
                "applied_at": T0,
                "apply_error": "auto start failed",
            },
            JobStatus.completed,
            "auto start failed",
        ),
        (
            {"status": SpecChangeRequestStatus.approved, "apply_error": "boom"},
            JobStatus.failed,
            "boom",
        ),
        (
            {"status": SpecChangeRequestStatus.approved, "apply_started_at": T0},
            JobStatus.running,
            "套用中：關機 → 改規格 → 開機",
        ),
        (
            {"status": SpecChangeRequestStatus.approved},
            JobStatus.pending,
            "已核准，等待申請人按「套用」",
        ),
    ],
)
def test_spec_change_job_status(
    overrides: dict[str, Any],
    expected_status: JobStatus,
    expected_message: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # apply_started_at 是 T0：把「現在」凍結在 T0 之後 5 分鐘（鎖定期內），
    # 套用中才算 running；鎖定期外會變成中斷（見 test_spec_apply_past_lock）。
    monkeypatch.setattr(jobs_service, "_now", lambda: T0 + timedelta(minutes=5))
    assert jobs_service._spec_change_job_status(_spec(**overrides)) == (
        expected_status,
        expected_message,
    )


def test_gpu_apply_job_text_mentions_move_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_service, "_now", lambda: T0 + timedelta(minutes=5))
    applying = {
        "change_type": SpecChangeType.gpu,
        "status": SpecChangeRequestStatus.approved,
        "apply_started_at": T0,
    }
    assert jobs_service._spec_change_job_status(
        _spec(**applying, target_node="pve-b")
    ) == (JobStatus.running, "套用中：關機 → 搬移到 pve-b → 調整顯卡 → 開機")
    assert jobs_service._spec_change_job_status(_spec(**applying)) == (
        JobStatus.running,
        "套用中：關機 → 調整顯卡 → 開機",
    )


def test_direct_gpu_change_job_title_says_admin_adjusted() -> None:
    direct = jobs_service._spec_change_to_job(
        _spec(
            change_type=SpecChangeType.gpu,
            status=SpecChangeRequestStatus.approved,
            direct=True,
        )
    )
    assert direct.title == "規格變更：VMID 101（gpu）（管理員直接調整）"
    requested = jobs_service._spec_change_to_job(
        _spec(change_type=SpecChangeType.gpu, status=SpecChangeRequestStatus.pending)
    )
    assert requested.title == "規格變更：VMID 101（gpu）"


# ─── 刪除 ─────────────────────────────────────────────────────────────────


def _deletion(**overrides: Any) -> DeletionRequest:
    data: dict[str, Any] = {"user_id": uuid.uuid4(), "vmid": 101, "created_at": T0}
    data.update(overrides)
    return DeletionRequest(**data)


@pytest.mark.parametrize(
    ("status", "progress", "completed"),
    [
        (DeletionRequestStatus.completed, 100, True),
        (DeletionRequestStatus.running, 50, False),
        (DeletionRequestStatus.pending, 0, False),
        (DeletionRequestStatus.failed, None, True),
    ],
)
def test_deletion_to_job_progress(
    status: DeletionRequestStatus, progress: int | None, completed: bool
) -> None:
    req = _deletion(
        status=status,
        name="vm-a",
        started_at=T0 + timedelta(minutes=1),
        completed_at=T0 + timedelta(minutes=2) if completed else None,
    )
    item = jobs_service._deletion_to_job(req, user_email="u@campus.edu")
    assert item.progress == progress
    assert item.title == "刪除 vm-a"
    assert item.user_email == "u@campus.edu"
    if completed:
        assert item.completed_at == T0 + timedelta(minutes=2)
        assert item.updated_at == T0 + timedelta(minutes=2)
    else:
        assert item.completed_at is None
        assert item.updated_at == T0 + timedelta(minutes=1)


def test_deletion_to_job_without_timestamps_falls_back_to_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_service, "_now", lambda: T0)
    req = _deletion(created_at=None)
    item = jobs_service._deletion_to_job(req)
    assert item.title == "刪除 VMID 101"
    assert item.created_at == T0
    assert item.updated_at == T0


def test_fetch_deletions_maps_user_email() -> None:
    with_user = _deletion(vmid=1)
    with_user.user = User(email="a@campus.edu", hashed_password="x")
    without_user = _deletion(vmid=2)
    session = _Session(rows={DeletionRequest: [with_user, without_user]})

    items = jobs_service._fetch_deletions(
        session,  # type: ignore[arg-type]
        user=_admin(),
        since=T0 - timedelta(days=1),
        own_only=True,
    )

    assert [i.user_email for i in items] == ["a@campus.edu", None]


def test_fetch_spec_changes_non_admin() -> None:
    student = _student()
    session = _Session(rows={SpecChangeRequest: [_spec(user_id=student.id)]})
    items = jobs_service._fetch_spec_changes(
        session,  # type: ignore[arg-type]
        user=student,
        since=T0 - timedelta(days=1),
    )
    assert len(items) == 1
    assert items[0].kind == JobKind.spec_change
    # 假 session 不看 WHERE 條件就回預放的列，所以要直接檢查兩支查詢
    # （進行中與歷史）都在 SQL 層以該學生的 id 限制 user_id。
    assert len(session.statements) == 2
    for stmt in session.statements:
        assert "user_id" in str(stmt.whereclause)
        assert student.id in stmt.compile().params.values()


# ─── TaskRecord ───────────────────────────────────────────────────────────


def test_parse_json_variants() -> None:
    assert jobs_service._parse_json(None) == {}
    assert jobs_service._parse_json("") == {}
    assert jobs_service._parse_json({"a": 1}) == {"a": 1}
    assert jobs_service._parse_json('{"a": 1}') == {"a": 1}
    assert jobs_service._parse_json("[1, 2]") == {}
    assert jobs_service._parse_json("not json") == {}


@pytest.mark.parametrize(
    ("kind", "payload", "expected"),
    [
        (JobKind.resource_reset, {"vmid": 101}, "重置：VMID 101"),
        (JobKind.resource_reset, {}, "重置"),
        (JobKind.batch_provision, {"job_id": "abcdef0123456789"}, "批次佈建：abcdef01"),
        (JobKind.batch_provision, {}, "批次佈建"),
        (JobKind.resource_backup, {"vmid": 7}, "備份：VMID 7"),
        (JobKind.resource_backup, {}, "備份"),
        (JobKind.resource_restore, {"vmid": 8}, "還原備份：VMID 8"),
        (JobKind.resource_restore, {}, "還原備份"),
        (JobKind.template, {}, "template"),
    ],
)
def test_queue_task_title(
    kind: JobKind, payload: dict[str, Any], expected: str
) -> None:
    assert jobs_service._queue_task_title(kind, payload) == expected


def _record(**overrides: Any) -> TaskRecord:
    data: dict[str, Any] = {
        "task_type": "template.convert",
        "user_id": uuid.uuid4(),
        "created_at": T0,
    }
    data.update(overrides)
    return TaskRecord(**data)


def test_task_record_to_job_template_titles() -> None:
    clone = jobs_service._task_record_to_job(
        _record(task_type="template.clone", payload={"hostname": "web-1"}),
        template_name="ubuntu",
    )
    assert clone.title == "克隆開通：web-1"
    assert clone.kind == JobKind.template

    named = jobs_service._task_record_to_job(
        _record(task_type="template.convert"), template_name="ubuntu"
    )
    assert named.title == "轉換範本：ubuntu"

    by_vmid = jobs_service._task_record_to_job(
        _record(task_type="template.delete", payload={"pve_vmid": 9000})
    )
    assert by_vmid.title == "刪除範本：VMID 9000"

    unknown = jobs_service._task_record_to_job(_record(task_type="template.weird"))
    assert unknown.title == "template.weird"


def test_fetch_task_records_queue_kind_for_student() -> None:
    owner_id = uuid.uuid4()
    template_id = uuid.uuid4()
    records = [
        _record(
            task_type="resource.reset",
            user_id=owner_id,
            template_id=template_id,
            payload={"vmid": 3},
        ),
        _record(task_type="resource.reset", user_id=owner_id),
    ]
    session = _Session(
        rows={
            TaskRecord: records,
            User: [SimpleNamespace(id=owner_id, email="o@campus.edu")],
            VMTemplate: [SimpleNamespace(id=template_id, name="tpl")],
        }
    )

    items = jobs_service._fetch_task_records(
        session,  # type: ignore[arg-type]
        user=_student(owner_id),
        since=T0 - timedelta(days=1),
        kind=JobKind.resource_reset,
    )

    assert [i.user_email for i in items] == ["o@campus.edu", "o@campus.edu"]
    assert items[0].meta["template_name"] == "tpl"
    assert items[1].meta["template_name"] is None
    # 進行中與歷史各查一次 TaskRecord，重複的列去重後仍是兩筆
    assert session.entities == [TaskRecord, TaskRecord, User, VMTemplate]


# ─── 聚合與清單 ───────────────────────────────────────────────────────────


def test_aggregate_skips_unknown_and_failed_fetchers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ok(
        session: Any, *, user: Any, since: Any, own_only: bool = False, lang: Any = None
    ) -> list[Any]:
        return [_job(JobStatus.pending, 1), _job(JobStatus.completed, 5)]

    def broken(session: Any, **kw: Any) -> list[Any]:
        raise RuntimeError("query failed")

    monkeypatch.setattr(
        jobs_service,
        "_FETCHERS",
        {JobKind.vm_request: ok, JobKind.deletion: broken},
    )
    session = _Session()

    items = jobs_service._aggregate_jobs(
        session=session,  # type: ignore[arg-type]
        user=_admin(),
        kinds=[JobKind.vm_request, JobKind.spec_change, JobKind.deletion],
        since=T0,
    )

    assert [i.status for i in items] == [JobStatus.completed, JobStatus.pending]
    assert session.rollbacks == 1


@pytest.fixture()
def fixed_jobs(monkeypatch: pytest.MonkeyPatch) -> list[JobItem]:
    jobs = [
        _job(JobStatus.pending, 1),
        _job(JobStatus.running, 2),
        _job(JobStatus.completed, 3),
        _job(JobStatus.failed, 4),
    ]
    monkeypatch.setattr(
        jobs_service,
        "_aggregate_jobs",
        lambda **kw: sorted(jobs, key=lambda j: j.updated_at, reverse=True),
    )
    return jobs


def test_list_jobs_active_only(fixed_jobs: list[JobItem]) -> None:
    resp = jobs_service.list_jobs(
        session=None,  # type: ignore[arg-type]
        user=_admin(),
        active_only=True,
        statuses=[JobStatus.failed],
    )
    assert resp.total == 2
    assert {i.status for i in resp.items} == {JobStatus.pending, JobStatus.running}


def test_list_jobs_status_filter(fixed_jobs: list[JobItem]) -> None:
    resp = jobs_service.list_jobs(
        session=None,  # type: ignore[arg-type]
        user=_admin(),
        statuses=[JobStatus.failed, JobStatus.completed],
    )
    assert resp.total == 2
    assert resp.active_count == 2
    assert {i.status for i in resp.items} == {JobStatus.failed, JobStatus.completed}


# ─── 單筆明細 ─────────────────────────────────────────────────────────────


def test_coerce_aware_naive() -> None:
    assert jobs_service._coerce_aware(datetime(2026, 1, 1)) == datetime(
        2026, 1, 1, tzinfo=timezone.utc
    )


def _vm_request(**overrides: Any) -> VMRequest:
    data: dict[str, Any] = {
        "user_id": uuid.uuid4(),
        "reason": "lab",
        "resource_type": "lxc",
        "hostname": "lab-1",
        "status": VMRequestStatus.approved,
        "vmid": 101,
        "created_at": T0,
    }
    data.update(overrides)
    return VMRequest(**data)


@pytest.mark.parametrize(
    ("kind", "detail"),
    [
        ("vm_request", jobs_service._detail_vm_request),
        ("spec_change", jobs_service._detail_spec_change),
        ("deletion", jobs_service._detail_deletion),
        ("template", jobs_service._detail_task_record),
    ],
)
def test_detail_invalid_and_missing_ids(kind: str, detail: Any) -> None:
    with pytest.raises(jobs_service.JobNotFoundError):
        detail(_Session(), "not-a-uuid", _admin())
    with pytest.raises(jobs_service.JobNotFoundError):
        detail(_Session(), str(uuid.uuid4()), _admin())


def test_detail_vm_request_failed_masks_error_for_non_admin_and_consumed() -> None:
    owner = uuid.uuid4()
    req = _vm_request(
        user_id=owner,
        expiry_date=date(2026, 12, 31),
        start_at=T0,
        end_at=T0 + timedelta(days=30),
        provisioning_status=VMProvisioningStatus.failed,
        provisioning_error="disk full",
    )
    detail = jobs_service._detail_vm_request(
        _Session(rows={VMRequest: [req]}),  # type: ignore[arg-type]
        str(req.id),
        _student(owner),
    )
    # 建機失敗時申請人只看到通用說明，錯誤原文只給管理員
    assert detail.error is None
    assert detail.item.message == "機器建立失敗，請聯絡管理員"
    assert "disk full" not in (detail.item.message or "")
    assert detail.extra["expiry_date"] == "2026-12-31"
    assert detail.extra["end_at"] == (T0 + timedelta(days=30)).isoformat()
    assert detail.extra["provisioning_status"] == "failed"

    admin_detail = jobs_service._detail_vm_request(
        _Session(rows={VMRequest: [req]}),  # type: ignore[arg-type]
        str(req.id),
        _admin(),
    )
    assert admin_detail.error == "disk full"
    assert admin_detail.item.message == "disk full"

    consumed = _vm_request(provisioning_error=RESOURCE_DELETED_BY_USER_MARKER)
    detail2 = jobs_service._detail_vm_request(
        _Session(rows={VMRequest: [consumed]}),  # type: ignore[arg-type]
        str(consumed.id),
        _admin(),
    )
    assert detail2.error is None
    assert detail2.extra["expiry_date"] is None


def test_detail_spec_change_success() -> None:
    req = _spec(
        status=SpecChangeRequestStatus.approved,
        applied_at=T0,
        requested_cpu=4,
    )
    detail = jobs_service._detail_spec_change(
        _Session(rows={SpecChangeRequest: [req]}),  # type: ignore[arg-type]
        str(req.id),
        _admin(),
    )
    assert detail.error is None
    assert detail.extra["requested_cpu"] == 4
    assert detail.extra["applied_at"] == T0.isoformat()
    assert detail.item.status == JobStatus.completed


def test_detail_deletion_with_and_without_user() -> None:
    req = _deletion(
        status=DeletionRequestStatus.failed,
        error_message="locked",
        completed_at=T0,
    )
    req.user = User(email="d@campus.edu", hashed_password="x")
    detail = jobs_service._detail_deletion(
        _Session(rows={DeletionRequest: [req]}),  # type: ignore[arg-type]
        str(req.id),
        _admin(),
    )
    assert detail.error == "locked"
    assert detail.item.user_email == "d@campus.edu"
    assert detail.extra["completed_at"] == T0.isoformat()
    assert detail.extra["started_at"] is None

    bare = _deletion()
    detail2 = jobs_service._detail_deletion(
        _Session(rows={DeletionRequest: [bare]}),  # type: ignore[arg-type]
        str(bare.id),
        _admin(),
    )
    assert detail2.item.user_email is None


def test_detail_task_record_with_template_and_owner() -> None:
    owner_id = uuid.uuid4()
    template_id = uuid.uuid4()
    record = _record(
        user_id=owner_id,
        template_id=template_id,
        result={"ok": True},
        status=TaskRecordStatus.failed,
        error="clone failed",
        started_at=T0,
        finished_at=T0 + timedelta(minutes=3),
    )
    session = _Session(
        objects={
            (TaskRecord, record.id): record,
            (User, owner_id): SimpleNamespace(email="o@campus.edu"),
            (VMTemplate, template_id): SimpleNamespace(name="ubuntu"),
        }
    )
    detail = jobs_service._detail_task_record(
        session,  # type: ignore[arg-type]
        str(record.id),
        _student(owner_id),
    )
    assert detail.error == "clone failed"
    assert detail.item.user_email == "o@campus.edu"
    assert detail.extra["template_name"] == "ubuntu"
    assert detail.extra["template_id"] == str(template_id)
    assert detail.extra["result"] == {"ok": True}
    assert detail.extra["raw_status"] == "failed"


@pytest.mark.parametrize(
    ("minutes_ago", "comment", "expected"),
    [
        (30, None, "排程開機時間已超時 30 分鐘，仍未開始建立"),
        (150, "waiting", "waiting\n排程開機時間已超時 2 小時，仍未開始建立"),
    ],
)
def test_vm_request_to_job_overdue_message(
    monkeypatch: pytest.MonkeyPatch,
    minutes_ago: int,
    comment: str | None,
    expected: str,
) -> None:
    monkeypatch.setattr(jobs_service, "_now", lambda: T0)
    req = _vm_request(
        vmid=None,
        status=VMRequestStatus.pending,
        start_at=T0 - timedelta(minutes=minutes_ago),
        review_comment=comment,
    )
    item = jobs_service._vm_request_to_job(req)
    assert item.meta["overdue"] is True
    assert item.message == expected


# ─── 成功但要注意的事（warning） ──────────────────────────────────────────
# 前端只在 completed 而且 warning 有值時改用警告通知；message 是一般的說明文字
# （審核意見、申請理由、結案說明），不拿來判斷


def test_task_record_warning_only_when_succeeded_with_result_warning() -> None:
    warned = jobs_service._task_record_to_job(
        _record(
            task_type="resource.reset",
            status=TaskRecordStatus.succeeded,
            result={"vmid": 101, "warning": "GPU was not restored"},
        )
    )
    assert warned.status == JobStatus.completed
    assert warned.warning == "GPU was not restored"

    plain = jobs_service._task_record_to_job(
        _record(
            task_type="resource.reset",
            status=TaskRecordStatus.succeeded,
            result={"vmid": 101},
        )
    )
    assert plain.status == JobStatus.completed
    assert plain.warning is None

    failed = jobs_service._task_record_to_job(
        _record(
            task_type="resource.restore",
            status=TaskRecordStatus.failed,
            error="restore failed",
            result={"warning": "GPU was not restored"},
        )
    )
    assert failed.status == JobStatus.failed
    assert failed.warning is None


def test_spec_change_warning_only_when_applied_with_apply_error() -> None:
    warned = jobs_service._spec_change_to_job(
        _spec(
            status=SpecChangeRequestStatus.approved,
            applied_at=T0,
            apply_error="auto start failed",
        )
    )
    assert warned.status == JobStatus.completed
    assert warned.warning == "auto start failed"

    # 終態的訊息只保留審核意見：只有申請理由時 message 是 None，
    # 理由已在詳情的 extra.reason，不拿來當任務訊息。
    commented = jobs_service._spec_change_to_job(
        _spec(
            status=SpecChangeRequestStatus.approved,
            applied_at=T0,
            review_comment="ok, go ahead",
        )
    )
    assert commented.status == JobStatus.completed
    assert commented.message == "ok, go ahead"
    assert commented.warning is None
    for overrides in (
        {"reason": "need more cores for the lab"},
        {
            "change_type": SpecChangeType.gpu,
            "direct": True,
            "reason": "Direct GPU change by admin",
        },
    ):
        applied = jobs_service._spec_change_to_job(
            _spec(status=SpecChangeRequestStatus.approved, applied_at=T0, **overrides)
        )
        assert applied.status == JobStatus.completed
        assert applied.message is None
        assert applied.warning is None

    failed = jobs_service._spec_change_to_job(
        _spec(status=SpecChangeRequestStatus.approved, apply_error="boom")
    )
    assert failed.status == JobStatus.failed
    assert failed.warning is None


def test_rejected_spec_change_without_review_comment_uses_localized_message() -> None:
    # 審核者沒寫意見時，訊息不能退到申請人自己的理由
    item = jobs_service._spec_change_to_job(
        _spec(
            status=SpecChangeRequestStatus.rejected,
            reason="專題要跑資料庫，需要更多記憶體",
            review_comment=None,
        )
    )
    assert item.status == JobStatus.rejected
    assert item.message == "申請已被駁回"
    assert "專題要跑資料庫" not in (item.message or "")

    assert (
        jobs_service._spec_change_to_job(
            _spec(
                status=SpecChangeRequestStatus.rejected,
                reason="專題要跑資料庫，需要更多記憶體",
                review_comment=None,
            ),
            lang="en",
        ).message
        == "Your request was rejected"
    )
    assert (
        jobs_service._spec_change_to_job(
            _spec(
                status=SpecChangeRequestStatus.rejected,
                reason="專題要跑資料庫，需要更多記憶體",
                review_comment=None,
            ),
            lang="ja",
        ).message
        == "申請が却下されました"
    )


def test_rejected_spec_change_keeps_review_comment() -> None:
    item = jobs_service._spec_change_to_job(
        _spec(
            status=SpecChangeRequestStatus.rejected,
            reason="專題要跑資料庫，需要更多記憶體",
            review_comment="規格超出配額",
        )
    )
    assert item.message == "規格超出配額"


def test_rejected_spec_change_job_status_translated_by_lang() -> None:
    req = _spec(status=SpecChangeRequestStatus.rejected)
    assert jobs_service._spec_change_job_status(req, lang="en") == (
        JobStatus.rejected,
        "Your request was rejected",
    )
    assert jobs_service._spec_change_job_status(req, lang="ja") == (
        JobStatus.rejected,
        "申請が却下されました",
    )


def test_vm_request_and_deletion_never_carry_warning() -> None:
    approved = jobs_service._vm_request_to_job(
        _vm_request(review_comment="approved, enjoy")
    )
    assert approved.status == JobStatus.completed
    assert approved.message == "approved, enjoy"
    assert approved.warning is None

    consumed = jobs_service._vm_request_to_job(
        _vm_request(provisioning_error=RESOURCE_DELETED_BY_USER_MARKER)
    )
    assert consumed.status == JobStatus.completed
    assert consumed.warning is None

    deleted = jobs_service._deletion_to_job(
        _deletion(status=DeletionRequestStatus.completed, completed_at=T0)
    )
    assert deleted.warning is None


def test_warning_is_part_of_the_serialized_job() -> None:
    """清單 API 與 /ws/jobs 都直接序列化 JobItem，warning 兩邊都會帶出去"""
    item = jobs_service._task_record_to_job(
        _record(
            task_type="resource.backup",
            status=TaskRecordStatus.succeeded,
            result={"warning": "GPU was not restored"},
        )
    )
    assert item.model_dump()["warning"] == "GPU was not restored"
    assert '"warning":null' in _job(JobStatus.completed, 1).model_dump_json()


def test_get_job_detail_dispatch_and_errors() -> None:
    with pytest.raises(jobs_service.JobNotFoundError):
        jobs_service.get_job_detail(session=_Session(), user=_admin(), job_id="nocolon")  # type: ignore[arg-type]
    with pytest.raises(jobs_service.JobNotFoundError):
        jobs_service.get_job_detail(
            session=_Session(),  # type: ignore[arg-type]
            user=_admin(),
            job_id="bogus:123",
        )

    record = _record(task_type="resource.restore", payload={"vmid": 9})
    session = _Session(objects={(TaskRecord, record.id): record})
    detail = jobs_service.get_job_detail(
        session=session,  # type: ignore[arg-type]
        user=_admin(),
        job_id=f"resource_restore:{record.id}",
    )
    assert detail.item.kind == JobKind.resource_restore
    assert detail.item.title == "還原備份：VMID 9"


# ─── 套用逾時鎖定期───────────────────────────────────────────────


def test_spec_apply_past_lock_is_interrupted_not_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_service, "_now", lambda: T0 + timedelta(minutes=31))
    req = _spec(status=SpecChangeRequestStatus.approved, apply_started_at=T0)
    assert jobs_service._spec_change_job_status(req) == (
        JobStatus.blocked,
        "套用已中斷，請重新套用",
    )


def test_gpu_apply_move_uses_longer_lock_then_interrupts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 搬移的顯卡調整鎖定期跟搬移上限（預設 7200 秒 + 10 分鐘 = 130 分鐘），
    # 31 分鐘後仍是套用中，131 分鐘後才算中斷。
    req = _spec(
        change_type=SpecChangeType.gpu,
        status=SpecChangeRequestStatus.approved,
        apply_started_at=T0,
        target_node="pve-b",
    )
    monkeypatch.setattr(jobs_service, "_now", lambda: T0 + timedelta(minutes=31))
    assert jobs_service._spec_change_job_status(req)[0] == JobStatus.running
    monkeypatch.setattr(jobs_service, "_now", lambda: T0 + timedelta(minutes=131))
    assert jobs_service._spec_change_job_status(req) == (
        JobStatus.blocked,
        "套用已中斷，請重新套用",
    )


def test_spec_apply_active_in_process_is_running_past_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_service, "_now", lambda: T0 + timedelta(hours=2))
    monkeypatch.setattr(
        jobs_service.background_tasks, "is_active", lambda _task_id: True
    )
    req = _spec(status=SpecChangeRequestStatus.approved, apply_started_at=T0)
    assert jobs_service._spec_change_job_status(req)[0] == JobStatus.running


# ─── 開機申請：重試後還欠一次開機──────────────────────────────────


def test_retry_pending_with_vmid_is_running_not_completed() -> None:
    # retry() 把 provisioning_status 設成 pending、清掉錯誤後重新送出開機，
    # 機器還沒開，不能立刻顯示完成。
    for provisioning_status in (
        VMProvisioningStatus.pending,
        VMProvisioningStatus.running,
    ):
        item = jobs_service._vm_request_to_job(
            _vm_request(
                vmid=101,
                provisioning_status=provisioning_status,
                provisioning_error=None,
            )
        )
        assert item.status == JobStatus.running
        assert item.progress == 60


def test_provisioning_completed_with_vmid_is_completed() -> None:
    item = jobs_service._vm_request_to_job(
        _vm_request(vmid=101, provisioning_status=VMProvisioningStatus.completed)
    )
    assert item.status == JobStatus.completed
    assert item.progress == 100


@pytest.mark.parametrize(
    "warning",
    [
        GPU_WAIT_MARKER,
        GPU_WAIT_LEGACY_WARNING,
    ],
)
def test_gpu_wait_with_vmid_shows_waiting_gpu(warning: str) -> None:
    item = jobs_service._vm_request_to_job(
        _vm_request(
            vmid=101,
            provisioning_status=VMProvisioningStatus.pending,
            resource_warning=warning,
        )
    )
    assert item.status == JobStatus.running
    assert item.message == "正在等待 GPU 釋出，機器尚未開機"


# ─── 排程超時：立即模式與已開始建置──────────────────────────────


def test_immediate_pending_request_is_not_overdue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_service, "_now", lambda: T0 + timedelta(minutes=10))
    # 立即模式的 start_at 是送單當下寫入的現在時間，與 created_at 相同。
    item = jobs_service._vm_request_to_job(
        _vm_request(status=VMRequestStatus.pending, vmid=None, start_at=T0)
    )
    assert item.meta["overdue"] is False
    assert item.message is None


def test_approved_overdue_counts_from_review_when_review_is_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_service, "_now", lambda: T0)
    item = jobs_service._vm_request_to_job(
        _vm_request(
            status=VMRequestStatus.approved,
            vmid=None,
            start_at=T0 - timedelta(minutes=30),
            reviewed_at=T0 - timedelta(minutes=5),
        )
    )
    assert item.meta["overdue"] is True
    assert item.meta["overdue_minutes"] == 5


def test_failed_after_provisioning_started_keeps_overdue_without_not_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_service, "_now", lambda: T0)
    item = jobs_service._vm_request_to_job(
        _vm_request(
            status=VMRequestStatus.approved,
            vmid=None,
            provisioning_status=VMProvisioningStatus.failed,
            provisioning_error="clone failed: storage full",
            start_at=T0 - timedelta(hours=41),
            provisioning_started_at=T0 - timedelta(hours=1),
        ),
        is_admin=True,
    )
    assert item.status == JobStatus.failed
    assert item.meta["overdue"] is True
    assert "clone failed" in (item.message or "")
    assert "排程開機時間已超時" in (item.message or "")
    assert "仍未開始建立" not in (item.message or "")


# ─── 建機失敗訊息優先序─────────────────────────────────────────


def test_failed_provisioning_message_prefers_error_over_review_comment() -> None:
    item = jobs_service._vm_request_to_job(
        _vm_request(
            status=VMRequestStatus.approved,
            provisioning_status=VMProvisioningStatus.failed,
            provisioning_error="Failed to execute provisioning: storage full",
            review_comment="同意，請於期末前歸還",
        ),
        is_admin=True,
    )
    assert item.status == JobStatus.failed
    assert item.message == "Failed to execute provisioning: storage full"


def test_rejected_request_message_keeps_review_comment() -> None:
    item = jobs_service._vm_request_to_job(
        _vm_request(
            status=VMRequestStatus.rejected,
            vmid=None,
            review_comment="規格超出配額",
        )
    )
    assert item.status == JobStatus.rejected
    assert item.message == "規格超出配額"


# ─── 標題與訊息依語言產生───────────────────────────────────────


def test_vm_request_title_translated_by_lang() -> None:
    req = _vm_request(hostname="web01", cores=2, memory=2048)
    assert jobs_service._vm_request_to_job(req, lang="en").title == (
        "VM request: web01 (2 cores / 2048 MB)"
    )
    assert jobs_service._vm_request_to_job(req, lang="ja").title == (
        "VM 申請：web01（2 cores / 2048 MB）"
    )
    assert jobs_service._vm_request_to_job(req).title == (
        "VM 申請：web01（2 cores / 2048 MB）"
    )


def test_other_job_titles_translated_by_lang() -> None:
    assert jobs_service._spec_change_to_job(_spec(), lang="en").title == (
        "Spec change: VMID 101 (cpu)"
    )
    direct = jobs_service._spec_change_to_job(
        _spec(status=SpecChangeRequestStatus.approved, direct=True), lang="en"
    )
    assert direct.title == "Spec change: VMID 101 (cpu) (directly adjusted by an admin)"
    assert (
        jobs_service._deletion_to_job(_deletion(), lang="en").title == "Delete VMID 101"
    )
    assert (
        jobs_service._queue_task_title(JobKind.resource_reset, {"vmid": 101}, lang="en")
        == "Reset: VMID 101"
    )
    clone = jobs_service._task_record_to_job(
        _record(task_type="template.convert"), template_name="ubuntu", lang="en"
    )
    assert clone.title == "Convert template: ubuntu"


def test_overdue_message_translated_by_lang(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_service, "_now", lambda: T0)
    req = _vm_request(
        status=VMRequestStatus.pending,
        vmid=None,
        start_at=T0 - timedelta(minutes=30),
    )
    assert jobs_service._vm_request_to_job(req, lang="en").message == (
        "The scheduled boot time has passed by 30 minutes, "
        "and provisioning has not started yet"
    )


# ─── 建機錯誤原文只給管理員───────────────────────────────────────


def _failed_provisioning_request() -> VMRequest:
    return _vm_request(
        status=VMRequestStatus.approved,
        vmid=None,
        provisioning_status=VMProvisioningStatus.failed,
        provisioning_error=(
            "Failed to execute provisioning: Failed to create VM: "
            "pve1.example.edu storage local-lvm is full"
        ),
        review_comment="同意，請於期末前歸還",
    )


def test_non_admin_failed_provisioning_gets_generic_message() -> None:
    item = jobs_service._vm_request_to_job(_failed_provisioning_request())
    assert item.status == JobStatus.failed
    assert item.message == "機器建立失敗，請聯絡管理員"
    assert "pve1.example.edu" not in (item.message or "")
    assert "Failed to execute provisioning" not in (item.message or "")


def test_admin_failed_provisioning_keeps_raw_error() -> None:
    item = jobs_service._vm_request_to_job(
        _failed_provisioning_request(), is_admin=True
    )
    assert item.message == (
        "Failed to execute provisioning: Failed to create VM: "
        "pve1.example.edu storage local-lvm is full"
    )


def test_non_admin_generic_message_translated_by_lang() -> None:
    assert (
        jobs_service._vm_request_to_job(
            _failed_provisioning_request(), lang="en"
        ).message
        == "The machine could not be created. Please contact an administrator."
    )
    assert (
        jobs_service._vm_request_to_job(
            _failed_provisioning_request(), lang="ja"
        ).message
        == "マシンを作成できませんでした。管理者にお問い合わせください。"
    )


def test_fetch_vm_requests_masks_error_for_student_but_not_admin() -> None:
    req = _failed_provisioning_request()
    session = _Session(rows={VMRequest: [req]})
    student_items = jobs_service._fetch_vm_requests(
        session,  # type: ignore[arg-type]
        user=_student(req.user_id),
        since=T0 - timedelta(days=1),
    )
    assert student_items[0].message == "機器建立失敗，請聯絡管理員"

    admin_items = jobs_service._fetch_vm_requests(
        session,  # type: ignore[arg-type]
        user=_admin(),
        since=T0 - timedelta(days=1),
    )
    assert admin_items[0].message == (
        "Failed to execute provisioning: Failed to create VM: "
        "pve1.example.edu storage local-lvm is full"
    )


# ─── 開機申請的完成時間────────────────────────────────────────────


def test_vm_request_times_use_provision_finished_at() -> None:
    reviewed = T0
    started = T0 + timedelta(days=9, hours=1)
    finished = started + timedelta(minutes=5)
    item = jobs_service._vm_request_to_job(
        _vm_request(
            status=VMRequestStatus.approved,
            vmid=101,
            provisioning_status=VMProvisioningStatus.completed,
            reviewed_at=reviewed,
            provisioning_started_at=started,
        ),
        provision_finished_at=finished,
    )
    assert item.status == JobStatus.completed
    assert item.completed_at == finished
    assert item.updated_at == finished


def test_vm_request_updated_uses_provisioning_start_without_finished() -> None:
    started = T0 + timedelta(days=9, hours=1)
    item = jobs_service._vm_request_to_job(
        _vm_request(
            status=VMRequestStatus.approved,
            vmid=101,
            provisioning_status=VMProvisioningStatus.completed,
            reviewed_at=T0,
            provisioning_started_at=started,
        )
    )
    # 沒有真正的結束時間時 completed_at 不拿審核時間冒充
    assert item.completed_at is None
    assert item.updated_at == started


def test_rejected_vm_request_completed_at_is_reviewed_at() -> None:
    item = jobs_service._vm_request_to_job(
        _vm_request(
            status=VMRequestStatus.rejected,
            vmid=None,
            reviewed_at=T0 + timedelta(hours=2),
            provisioning_started_at=T0 + timedelta(days=3),
        )
    )
    assert item.status == JobStatus.rejected
    assert item.completed_at == T0 + timedelta(hours=2)


def test_fetch_vm_requests_uses_provision_task_record_finished_at() -> None:
    finished = T0 + timedelta(days=9, hours=1, minutes=5)
    req = _vm_request(
        status=VMRequestStatus.approved,
        vmid=101,
        provisioning_status=VMProvisioningStatus.completed,
        reviewed_at=T0,
        provisioning_started_at=T0 + timedelta(days=9, hours=1),
    )
    record = _record(
        task_type="vm_request.provision",
        user_id=req.user_id,
        payload={"request_id": str(req.id)},
        status=TaskRecordStatus.succeeded,
        created_at=T0 + timedelta(days=9),
        finished_at=finished,
    )
    session = _Session(rows={VMRequest: [req], TaskRecord: [record]})
    items = jobs_service._fetch_vm_requests(
        session,  # type: ignore[arg-type]
        user=_student(req.user_id),
        since=T0 - timedelta(days=1),
    )
    assert items[0].completed_at == finished
    assert items[0].updated_at == finished


def test_detail_vm_request_uses_latest_provision_finished_at() -> None:
    reviewed = datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc)
    started = datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc)
    finished = datetime(2026, 7, 10, 9, 5, tzinfo=timezone.utc)
    req = _vm_request(
        status=VMRequestStatus.approved,
        vmid=101,
        provisioning_status=VMProvisioningStatus.completed,
        reviewed_at=reviewed,
        provisioning_started_at=started,
    )
    record = _record(
        task_type="vm_request.provision",
        user_id=req.user_id,
        payload={"request_id": str(req.id)},
        status=TaskRecordStatus.succeeded,
        created_at=started,
        finished_at=finished,
    )
    session = _Session(rows={VMRequest: [req], TaskRecord: [record]})
    detail = jobs_service._detail_vm_request(
        session,  # type: ignore[arg-type]
        str(req.id),
        _student(req.user_id),
    )
    assert detail.item.completed_at == finished
    assert detail.item.updated_at == finished


def test_detail_vm_request_without_provision_record_has_no_completed_at() -> None:
    req = _vm_request(
        status=VMRequestStatus.approved,
        vmid=101,
        provisioning_status=VMProvisioningStatus.completed,
        reviewed_at=datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc),
        provisioning_started_at=datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc),
    )
    detail = jobs_service._detail_vm_request(
        _Session(rows={VMRequest: [req]}),  # type: ignore[arg-type]
        str(req.id),
        _student(req.user_id),
    )
    assert detail.item.completed_at is None


# ─── detail_url 指向前端真的有的路徑──────────────────────────────


def test_detail_urls_use_jobs_job_param() -> None:
    vm_item = jobs_service._vm_request_to_job(_vm_request())
    assert vm_item.detail_url == f"/jobs?job=vm_request:{vm_item.id.split(':')[1]}"

    spec_item = jobs_service._spec_change_to_job(_spec())
    assert spec_item.detail_url == f"/jobs?job=spec_change:{spec_item.id.split(':')[1]}"

    deletion_item = jobs_service._deletion_to_job(_deletion())
    assert deletion_item.detail_url == (
        f"/jobs?job=deletion:{deletion_item.id.split(':')[1]}"
    )

    record = _record(task_type="resource.reset", payload={"vmid": 9})
    task_item = jobs_service._task_record_to_job(record)
    assert task_item.detail_url == f"/jobs?job={task_item.id}"


# ─── 規格調整的取消與套用失敗時間─────────────────────────────────


def test_cancelled_spec_change_uses_cancelled_at() -> None:
    cancelled_at = T0 + timedelta(days=3)
    item = jobs_service._spec_change_to_job(
        _spec(
            status=SpecChangeRequestStatus.cancelled,
            created_at=T0,
            cancelled_at=cancelled_at,
        )
    )
    assert item.status == JobStatus.cancelled
    assert item.completed_at == cancelled_at
    assert item.updated_at == cancelled_at

    reviewed_cancel = jobs_service._spec_change_to_job(
        _spec(
            status=SpecChangeRequestStatus.cancelled,
            created_at=T0,
            reviewed_at=T0,
            cancelled_at=cancelled_at,
        )
    )
    assert reviewed_cancel.completed_at == cancelled_at
    assert reviewed_cancel.updated_at == cancelled_at


def test_cancelled_spec_change_falls_back_to_reviewed_at_for_old_rows() -> None:
    item = jobs_service._spec_change_to_job(
        _spec(
            status=SpecChangeRequestStatus.cancelled,
            created_at=T0,
            reviewed_at=T0 + timedelta(hours=1),
        )
    )
    assert item.completed_at == T0 + timedelta(hours=1)


def test_failed_apply_uses_apply_started_at_not_reviewed_at() -> None:
    apply_started = T0 + timedelta(days=3)
    item = jobs_service._spec_change_to_job(
        _spec(
            status=SpecChangeRequestStatus.approved,
            reviewed_at=T0,
            apply_started_at=apply_started,
            apply_error="boom",
        )
    )
    assert item.status == JobStatus.failed
    assert item.completed_at == apply_started
    assert item.updated_at == apply_started

    without_started = jobs_service._spec_change_to_job(
        _spec(
            status=SpecChangeRequestStatus.approved,
            reviewed_at=T0,
            apply_error="boom",
        )
    )
    assert without_started.completed_at is None


def test_rejected_spec_change_completed_at_is_reviewed_at() -> None:
    item = jobs_service._spec_change_to_job(
        _spec(
            status=SpecChangeRequestStatus.rejected,
            reviewed_at=T0 + timedelta(hours=1),
        )
    )
    assert item.status == JobStatus.rejected
    assert item.completed_at == T0 + timedelta(hours=1)


# ─── 進行中的任務不受建立時間視窗與歷史上限影響──────────────────


class _WindowSession:
    """主查詢依是否有 LIMIT 分流：無 LIMIT 是進行中查詢、有 LIMIT 是歷史查詢。

    其他主體（User、VMTemplate、provision 的 TaskRecord）的查詢一律回
    other_rows 的資料。"""

    def __init__(
        self,
        *,
        primary: Any,
        active_rows: list[Any],
        history_rows: list[Any],
        other_rows: dict[Any, list[Any]] | None = None,
    ) -> None:
        self._primary = primary
        self._active_rows = active_rows
        self._history_rows = history_rows
        self._other_rows = other_rows or {}

    def exec(self, stmt: Any) -> _Result:
        entity = stmt.column_descriptions[0]["entity"]
        if entity is not self._primary:
            return _Result(list(self._other_rows.get(entity, [])))
        if "LIMIT" in str(stmt):
            return _Result(list(self._history_rows))
        return _Result(list(self._active_rows))

    def get(self, cls: Any, key: Any) -> Any:
        return None

    def rollback(self) -> None:
        pass


def test_fetch_vm_requests_keeps_old_active_requests() -> None:
    since = T0 + timedelta(days=30)
    active_req = _vm_request(
        status=VMRequestStatus.pending,
        vmid=None,
        created_at=T0,
    )
    history_req = _vm_request(
        status=VMRequestStatus.rejected,
        vmid=None,
        created_at=since + timedelta(days=1),
        reviewed_at=since + timedelta(days=1),
    )
    session = _WindowSession(
        primary=VMRequest, active_rows=[active_req], history_rows=[history_req]
    )
    items = jobs_service._fetch_vm_requests(
        session,  # type: ignore[arg-type]
        user=_admin(),
        since=since,
    )
    assert {item.id for item in items} == {
        f"vm_request:{active_req.id}",
        f"vm_request:{history_req.id}",
    }


def test_fetch_spec_changes_keeps_old_active_requests() -> None:
    since = T0 + timedelta(days=30)
    active = _spec(
        status=SpecChangeRequestStatus.approved,
        created_at=T0,
        reviewed_at=T0,
    )
    history = _spec(
        status=SpecChangeRequestStatus.rejected,
        created_at=since + timedelta(days=1),
        reviewed_at=since + timedelta(days=1),
    )
    session = _WindowSession(
        primary=SpecChangeRequest, active_rows=[active], history_rows=[history]
    )
    items = jobs_service._fetch_spec_changes(
        session,  # type: ignore[arg-type]
        user=_admin(),
        since=since,
    )
    assert {item.id for item in items} == {
        f"spec_change:{active.id}",
        f"spec_change:{history.id}",
    }


def test_fetch_deletions_keeps_old_active_requests() -> None:
    since = T0 + timedelta(days=30)
    active = _deletion(status=DeletionRequestStatus.running, created_at=T0)
    history = _deletion(
        status=DeletionRequestStatus.completed,
        created_at=since + timedelta(days=1),
        completed_at=since + timedelta(days=1),
    )
    session = _WindowSession(
        primary=DeletionRequest, active_rows=[active], history_rows=[history]
    )
    items = jobs_service._fetch_deletions(
        session,  # type: ignore[arg-type]
        user=_admin(),
        since=since,
    )
    assert {item.id for item in items} == {
        f"deletion:{active.id}",
        f"deletion:{history.id}",
    }


def test_fetch_task_records_keeps_old_active_tasks() -> None:
    since = T0 + timedelta(days=30)
    active = _record(
        task_type="resource.reset",
        status=TaskRecordStatus.running,
        created_at=T0,
        payload={"vmid": 1},
    )
    history = _record(
        task_type="resource.reset",
        status=TaskRecordStatus.succeeded,
        created_at=since + timedelta(days=1),
        finished_at=since + timedelta(days=1),
        payload={"vmid": 2},
    )
    session = _WindowSession(
        primary=TaskRecord, active_rows=[active], history_rows=[history]
    )
    items = jobs_service._fetch_task_records(
        session,  # type: ignore[arg-type]
        user=_admin(),
        since=since,
        kind=JobKind.resource_reset,
    )
    assert {item.id for item in items} == {
        f"resource_reset:{active.id}",
        f"resource_reset:{history.id}",
    }


# ─── 歷史查詢依最近變動時間排序（真 SQLite）───────────────────────────────


def _subset_session(*models: Any) -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine, tables=[model.__table__ for model in models])
    return Session(engine)


def _sqlite_admin(email: str = "admin@example.com") -> User:
    return User(email=email, hashed_password="x", role=UserRole.admin)


def test_fetch_deletions_keeps_recently_completed_over_older_history() -> None:
    now = datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc)
    session = _subset_session(User, DeletionRequest)
    owner = _sqlite_admin()
    session.add(owner)
    session.flush()
    recent = DeletionRequest(
        user_id=owner.id,
        vmid=9001,
        name="recent",
        status=DeletionRequestStatus.completed,
        created_at=now - timedelta(days=10),
        completed_at=now,
    )
    fillers = [
        DeletionRequest(
            user_id=owner.id,
            vmid=1000 + index,
            name=f"filler-{index}",
            status=DeletionRequestStatus.completed,
            created_at=now - timedelta(days=5),
            completed_at=now - timedelta(days=5),
        )
        for index in range(200)
    ]
    session.add_all([recent, *fillers])
    session.commit()

    items = jobs_service._fetch_deletions(
        session, user=owner, since=now - timedelta(days=7)
    )

    assert len(items) == 200
    assert f"deletion:{recent.id}" in {item.id for item in items}


def test_fetch_vm_requests_keeps_recently_failed_over_older_history() -> None:
    now = datetime(2026, 7, 10, 9, 5, tzinfo=timezone.utc)
    session = _subset_session(User, VMRequest, TaskRecord)
    owner = _sqlite_admin()
    session.add(owner)
    session.flush()
    recent = VMRequest(
        user_id=owner.id,
        reason="lab",
        resource_type="lxc",
        hostname="recent",
        status=VMRequestStatus.approved,
        provisioning_status=VMProvisioningStatus.failed,
        provisioning_error="Failed to execute provisioning: storage full",
        created_at=datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc),
        reviewed_at=datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc),
        provisioning_started_at=datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc),
    )
    fillers = [
        VMRequest(
            user_id=owner.id,
            reason="lab",
            resource_type="lxc",
            hostname=f"filler-{index}",
            status=VMRequestStatus.rejected,
            created_at=datetime(2026, 7, 5, 9, 0, tzinfo=timezone.utc),
            reviewed_at=datetime(2026, 7, 5, 9, 0, tzinfo=timezone.utc),
        )
        for index in range(200)
    ]
    session.add_all([recent, *fillers])
    session.commit()

    items = jobs_service._fetch_vm_requests(
        session, user=owner, since=now - timedelta(days=7)
    )

    assert len(items) == 200
    assert f"vm_request:{recent.id}" in {item.id for item in items}


# ─── 篩選值全都不認得時回空結果───────────────────────────────────


def test_aggregate_empty_kinds_returns_no_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ok(session: Any, **kw: Any) -> list[Any]:
        raise AssertionError("empty kinds should not fetch any source")

    monkeypatch.setattr(jobs_service, "_FETCHERS", {JobKind.vm_request: ok})
    assert (
        jobs_service._aggregate_jobs(
            session=_Session(),  # type: ignore[arg-type]
            user=_admin(),
            kinds=[],
            since=T0,
        )
        == []
    )


def test_list_jobs_empty_statuses_returns_no_items(
    fixed_jobs: list[JobItem],
) -> None:
    resp = jobs_service.list_jobs(
        session=None,  # type: ignore[arg-type]
        user=_admin(),
        statuses=[],
    )
    assert resp.total == 0
    assert resp.items == []
    # active_count 仍反映全部任務，不受篩選影響
    assert resp.active_count == 2


# ─── 進行中超過 limit 時仍保留已結束任務──────────────────────────


def test_build_recent_keeps_finished_when_actives_exceed_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finished = [
        _job(JobStatus.completed, 100),
        _job(JobStatus.failed, 99),
        _job(JobStatus.completed, 98),
    ]
    actives = [_job(JobStatus.pending, minute) for minute in range(25, 0, -1)]
    monkeypatch.setattr(
        jobs_service,
        "_aggregate_jobs",
        lambda **kw: sorted(
            [*finished, *actives], key=lambda j: j.updated_at, reverse=True
        ),
    )
    resp = jobs_service._build_recent_for_user(
        session=None,  # type: ignore[arg-type]
        user=_admin(),
        limit=20,
        own_only=False,
    )
    assert resp.total == 28
    assert resp.active_count == 25
    assert len(resp.items) == 28
    assert {j.id for j in finished} <= {j.id for j in resp.items}


# ─── GPU 規格詳情 ───────────────────────────────────────────────────────────


def test_detail_spec_change_gpu_includes_gpu_lists_and_target_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        spec_change_service,
        "_gpu_labels",
        lambda requests: {
            "gpu-a": ("RTX 4090", {}),
            "gpu-b": ("RTX 4090", {"nvidia-4": "NVIDIA H200-4C"}),
            "gpu-c": ("H200", {}),
        },
    )
    req = _spec(
        change_type=SpecChangeType.gpu,
        status=SpecChangeRequestStatus.approved,
        applied_at=T0,
        target_node="pve-b",
    )
    req.gpus = [
        SpecChangeRequestGpu(
            request_id=req.id,
            side="current",
            position=1,
            mapping_id="gpu-b",
            mdev_profile="nvidia-4",
        ),
        SpecChangeRequestGpu(
            request_id=req.id,
            side="current",
            position=0,
            mapping_id="gpu-a",
            mdev_profile=None,
        ),
        SpecChangeRequestGpu(
            request_id=req.id,
            side="requested",
            position=0,
            mapping_id="gpu-c",
            mdev_profile=None,
        ),
    ]
    detail = jobs_service._detail_spec_change(
        _Session(rows={SpecChangeRequest: [req]}),  # type: ignore[arg-type]
        str(req.id),
        _admin(),
    )
    assert detail.extra["current_gpus"] == [
        {"mapping_id": "gpu-a", "mdev_profile": None, "label": "RTX 4090"},
        {
            "mapping_id": "gpu-b",
            "mdev_profile": "nvidia-4",
            "label": "RTX 4090 · NVIDIA H200-4C",
        },
    ]
    assert detail.extra["requested_gpus"] == [
        {"mapping_id": "gpu-c", "mdev_profile": None, "label": "H200"}
    ]
    assert detail.extra["target_node"] == "pve-b"


def test_detail_spec_change_gpu_label_falls_back_to_mapping_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 型號查不到時 label 退回 mapping id；申請拿掉顯卡時 requested_gpus 仍是空清單
    monkeypatch.setattr(spec_change_service, "_gpu_labels", lambda requests: {})
    req = _spec(
        change_type=SpecChangeType.gpu,
        status=SpecChangeRequestStatus.approved,
        applied_at=T0,
    )
    req.gpus = [
        SpecChangeRequestGpu(
            request_id=req.id,
            side="current",
            position=0,
            mapping_id="gpu-a",
            mdev_profile="nvidia-4",
        )
    ]
    detail = jobs_service._detail_spec_change(
        _Session(rows={SpecChangeRequest: [req]}),  # type: ignore[arg-type]
        str(req.id),
        _admin(),
    )
    assert detail.extra["current_gpus"] == [
        {"mapping_id": "gpu-a", "mdev_profile": "nvidia-4", "label": "gpu-a · nvidia-4"}
    ]
    assert detail.extra["requested_gpus"] == []


def test_detail_spec_change_non_gpu_has_no_gpu_extra() -> None:
    req = _spec(
        status=SpecChangeRequestStatus.approved,
        applied_at=T0,
        requested_cpu=4,
    )
    detail = jobs_service._detail_spec_change(
        _Session(rows={SpecChangeRequest: [req]}),  # type: ignore[arg-type]
        str(req.id),
        _admin(),
    )
    assert "current_gpus" not in detail.extra
    assert "requested_gpus" not in detail.extra
    assert "target_node" not in detail.extra


# ─── 任務詳情不外流克隆密碼──────────────────────────────────────


def test_detail_task_record_strips_clone_password_secrets() -> None:
    owner_id = uuid.uuid4()
    record = _record(
        task_type="template.clone",
        user_id=owner_id,
        status=TaskRecordStatus.failed,
        error="node storage full",
        payload={
            "hostname": "web-1",
            "login_password_hash": "SECRET_HASH_123",
            "login_password_enc": "SECRET_ENC_456",
        },
        result={"vmid": 101, "login_password_enc": "SECRET_ENC_789"},
    )
    session = _Session(
        objects={
            (TaskRecord, record.id): record,
            (User, owner_id): SimpleNamespace(email="o@campus.edu"),
        }
    )
    detail = jobs_service._detail_task_record(
        session,  # type: ignore[arg-type]
        str(record.id),
        _student(owner_id),
    )
    assert detail.extra["payload"] == {"hostname": "web-1"}
    # 學生看自己的詳情時，result 裡的 VMID 也不能出現
    assert detail.extra["result"] == {}
    serialized = detail.model_dump_json()
    assert "SECRET_HASH_123" not in serialized
    assert "SECRET_ENC_456" not in serialized
    assert "SECRET_ENC_789" not in serialized


def test_student_titles_and_details_hide_vmid() -> None:
    # 非老師看自己的任務時，標題與詳情都不能洩漏 VMID
    assert (
        jobs_service._queue_task_title(
            JobKind.resource_backup, {"vmid": 101}, show_vmid=False
        )
        == "備份"
    )
    assert (
        jobs_service._spec_change_to_job(_spec(), show_vmid=False).title
        == "規格變更（cpu）"
    )
    assert jobs_service._deletion_to_job(_deletion(), show_vmid=False).title == "刪除"
    backup = jobs_service._task_record_to_job(
        _record(task_type="resource.backup", payload={"vmid": 101}),
        show_vmid=False,
    )
    assert backup.title == "備份"

    owner_id = uuid.uuid4()
    # 回應裡有隨機的 UUID 與時間，短的編號（例如 101）會剛好出現在裡面
    vmid = 987654321
    record = _record(
        task_type="resource.backup",
        user_id=owner_id,
        status=TaskRecordStatus.succeeded,
        payload={"vmid": vmid, "node": "pve1"},
        result={"vmid": vmid, "detail": {"resource_vmid": vmid, "ok": True}},
    )
    record.resource_vmid = vmid
    session = _Session(
        objects={
            (TaskRecord, record.id): record,
            (User, owner_id): SimpleNamespace(email="o@campus.edu"),
        }
    )
    detail = jobs_service._detail_task_record(
        session,  # type: ignore[arg-type]
        str(record.id),
        _student(owner_id),
    )
    assert detail.item.title == "備份"
    assert "resource_vmid" not in detail.extra
    assert detail.extra["payload"] == {"node": "pve1"}
    assert detail.extra["result"] == {"detail": {"ok": True}}
    assert str(vmid) not in detail.model_dump_json()

    admin_detail = jobs_service._detail_task_record(
        session,  # type: ignore[arg-type]
        str(record.id),
        _admin(),
    )
    assert admin_detail.item.title == f"備份：VMID {vmid}"
    assert admin_detail.extra["resource_vmid"] == vmid
    assert admin_detail.extra["payload"]["vmid"] == vmid


def test_student_detail_hides_vmid_in_restore_volid() -> None:
    # 還原備份的 payload 帶 volid，檔名本身就含 VMID，學生看不到
    owner_id = uuid.uuid4()
    record = _record(
        task_type="resource.restore",
        user_id=owner_id,
        status=TaskRecordStatus.succeeded,
        payload={
            "vmid": 101,
            "node": "pve1",
            "volid": "nas1:backup/vzdump-qemu-101-2026_12_01.vma.zst",
        },
    )
    session = _Session(
        objects={
            (TaskRecord, record.id): record,
            (User, owner_id): SimpleNamespace(email="o@campus.edu"),
        }
    )
    detail = jobs_service._detail_task_record(
        session,  # type: ignore[arg-type]
        str(record.id),
        _student(owner_id),
    )
    assert detail.extra["payload"] == {"node": "pve1"}
    assert "101" not in json.dumps(detail.extra, default=str)

    admin_detail = jobs_service._detail_task_record(
        session,  # type: ignore[arg-type]
        str(record.id),
        _admin(),
    )
    assert admin_detail.extra["payload"]["volid"] == (
        "nas1:backup/vzdump-qemu-101-2026_12_01.vma.zst"
    )


def test_student_detail_hides_allocated_vmid_in_clone_payload() -> None:
    # 範本克隆把 allocated_vmid 寫進 payload，學生看不到，管理員看得到
    owner_id = uuid.uuid4()
    record = _record(
        task_type="template.clone",
        user_id=owner_id,
        status=TaskRecordStatus.succeeded,
        payload={
            "hostname": "web-1",
            "allocated_vmid": 101,
            "allocated_node": "pve1",
        },
    )
    session = _Session(
        objects={
            (TaskRecord, record.id): record,
            (User, owner_id): SimpleNamespace(email="o@campus.edu"),
        }
    )
    detail = jobs_service._detail_task_record(
        session,  # type: ignore[arg-type]
        str(record.id),
        _student(owner_id),
    )
    assert detail.extra["payload"] == {"hostname": "web-1", "allocated_node": "pve1"}
    assert "101" not in json.dumps(detail.extra, default=str)

    admin_detail = jobs_service._detail_task_record(
        session,  # type: ignore[arg-type]
        str(record.id),
        _admin(),
    )
    assert admin_detail.extra["payload"]["allocated_vmid"] == 101


def test_rejected_and_awaiting_apply_are_not_failed_or_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_service, "_now", lambda: T0 + timedelta(minutes=31))
    # 駁回與等申請人套用都是正常流程，不能算成緊急的 failed／blocked
    assert (
        jobs_service._vm_request_to_job(
            _vm_request(status=VMRequestStatus.rejected, vmid=None)
        ).status
        == JobStatus.rejected
    )
    assert (
        jobs_service._spec_change_job_status(
            _spec(status=SpecChangeRequestStatus.rejected)
        )[0]
        == JobStatus.rejected
    )
    assert (
        jobs_service._spec_change_job_status(
            _spec(status=SpecChangeRequestStatus.approved)
        )[0]
        == JobStatus.pending
    )
    # 套用中斷仍是 blocked，首頁 failed／blocked 查詢才會列出它
    assert (
        jobs_service._spec_change_to_job(
            _spec(
                status=SpecChangeRequestStatus.approved,
                apply_started_at=T0,
                apply_error=None,
            )
        ).status
        == JobStatus.blocked
    )


def test_job_detail_has_no_output_field() -> None:
    # 詳情永遠沒有 output 內容，schema 不該保留這個永遠是 None 的欄位
    assert "output" not in JobDetail.model_fields
