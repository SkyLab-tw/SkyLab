"""延長到期日／改成無期限的申請：驗證與核准即生效。

「目前到期」是 ``resources.expiry_date``（TTL）與核准使用時段 ``vm_requests.end_at``
取較早者；自己申請的機器通常只有後者，延期要同時把時段迄往後推，改成無期限
則兩個都拿掉（見 ``expiry_service``）。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.i18n import t
from app.exceptions import BadRequestError
from app.models import SpecChangeType
from app.schemas.spec_change_request import SpecChangeRequestCreate
from app.services.proxmox import gpu_assignment_service
from app.services.resource import expiry_service
from app.services.vm import spec_change_service as scs


class _Session:
    def __init__(self, resource):
        self._resource = resource
        self.added = []

    def get(self, model, key):
        return self._resource

    def add(self, obj):
        self.added.append(obj)


def _request_in(
    requested: date | None, timezone: str | None = None
) -> SpecChangeRequestCreate:
    return SpecChangeRequestCreate(
        vmid=150,
        change_type=SpecChangeType.expiry,
        reason="期末專題需要多跑兩週",
        requested_expiry_date=requested,
        timezone=timezone,
    )


def _window(end_date: date) -> SimpleNamespace:
    """核准使用時段的申請：end_at 落在 end_date 當天（模擬表單的 end-of-day）。"""
    return SimpleNamespace(
        id=uuid.uuid4(),
        vmid=150,
        start_at=datetime.now(timezone.utc) - timedelta(days=30),
        end_at=datetime.combine(end_date, datetime.min.time(), tzinfo=timezone.utc)
        + timedelta(hours=15, minutes=59, seconds=59),
    )


@pytest.fixture()
def window(monkeypatch: pytest.MonkeyPatch) -> dict[str, SimpleNamespace | None]:
    """預設沒有核准時段；測試把 ``holder["request"]`` 換掉就能模擬有時段的機器。"""
    holder: dict[str, SimpleNamespace | None] = {"request": None}
    monkeypatch.setattr(
        expiry_service.vm_request_repo,
        "get_window_request_for_vmid",
        lambda *, session, vmid, source_request_id=None: holder["request"],
    )
    monkeypatch.setattr(
        expiry_service.vm_request_repo,
        "get_unprovisioned_gpu_requests_overlapping_window",
        lambda **kwargs: [],
    )
    return holder


@pytest.fixture()
def resource(monkeypatch: pytest.MonkeyPatch, window) -> SimpleNamespace:
    res = SimpleNamespace(
        vmid=150,
        expiry_date=date.today() + timedelta(days=10),
        expiry_notified_at="notified",
        scheduled_deletion_at="scheduled",
        auto_stop_at="stop-at",
        auto_stop_reason="ttl_expired",
    )
    monkeypatch.setattr(
        expiry_service.resource_repo, "get_resource_by_vmid", lambda *, session, vmid: res
    )
    # scheduled_deletion_at 有值但沒有排在佇列裡的刪除單（收回 TTL 刪除單見 test_expiry_service）
    monkeypatch.setattr(
        expiry_service.deletion_service, "list_active_for_vmids", lambda **_kwargs: {}
    )
    return res


def test_expiry_requires_date(resource: SimpleNamespace) -> None:
    with pytest.raises(BadRequestError):
        scs._validate_expiry_request(
            session=None, vmid=150, request_in=_request_in(None)
        )


def test_expiry_must_be_after_current(resource: SimpleNamespace) -> None:
    with pytest.raises(BadRequestError):
        scs._validate_expiry_request(
            session=None, vmid=150, request_in=_request_in(resource.expiry_date)
        )


def test_expiry_must_be_future_and_within_limit(resource: SimpleNamespace) -> None:
    resource.expiry_date = None
    # 生產端以 UTC 日期判斷未來；本機是 UTC+8，凌晨時 date.today() 已比
    # UTC 日期晚一天，寫 date.today() 會誤判為未來。用 UTC 日期取邊界。
    utc_today = datetime.now(timezone.utc).date()
    with pytest.raises(BadRequestError):
        scs._validate_expiry_request(
            session=None, vmid=150, request_in=_request_in(utc_today)
        )
    with pytest.raises(BadRequestError):
        scs._validate_expiry_request(
            session=None,
            vmid=150,
            request_in=_request_in(
                utc_today + timedelta(days=scs.EXPIRY_MAX_EXTENSION_DAYS + 1)
            ),
        )


def test_valid_expiry_returns_current(resource: SimpleNamespace) -> None:
    current = scs._validate_expiry_request(
        session=None,
        vmid=150,
        request_in=_request_in(resource.expiry_date + timedelta(days=30)),
    )
    assert current == resource.expiry_date


def test_create_schema_timezone_must_be_a_known_zone() -> None:
    created = _request_in(date.today() + timedelta(days=30), timezone="Asia/Taipei")
    assert created.timezone == "Asia/Taipei"
    assert _request_in(date.today() + timedelta(days=30)).timezone is None
    with pytest.raises(ValidationError):
        _request_in(date.today() + timedelta(days=30), timezone="UTC+8")


def test_submission_current_expiry_uses_applicant_timezone(
    resource: SimpleNamespace, window
) -> None:
    """時段迄點是 UTC 19:00（台灣隔天 03:00）：帶時區送單時目前到期要報台灣那天。"""
    resource.expiry_date = None
    utc_day = datetime.now(timezone.utc).date()
    window["request"] = SimpleNamespace(
        id=uuid.uuid4(),
        vmid=150,
        start_at=datetime.now(timezone.utc) - timedelta(days=30),
        end_at=datetime(utc_day.year, utc_day.month, utc_day.day, 19, tzinfo=timezone.utc),
    )
    requested = utc_day + timedelta(days=30)

    assert (
        scs._validate_expiry_request(
            session=None, vmid=150, request_in=_request_in(requested)
        )
        == utc_day
    )
    assert (
        scs._validate_expiry_request(
            session=None,
            vmid=150,
            request_in=_request_in(requested, timezone="Asia/Taipei"),
        )
        == utc_day + timedelta(days=1)
    )


def test_apply_extension_resets_ttl_state(resource: SimpleNamespace) -> None:
    session = _Session(resource)
    new_date = date.today() + timedelta(days=60)
    db_request = SimpleNamespace(
        resource_vmid=150,
        requested_expiry_date=new_date,
        applied_at=None,
        apply_error="old",
    )

    scs._apply_expiry_extension(session, db_request)

    assert resource.expiry_date == new_date
    assert resource.expiry_notified_at is None
    assert resource.scheduled_deletion_at is None
    assert resource.auto_stop_at is None
    assert resource.auto_stop_reason is None
    assert db_request.applied_at is not None
    assert db_request.apply_error is None


def test_apply_extension_rejects_date_that_has_passed(
    resource: SimpleNamespace,
) -> None:
    """送單時還在未來、核准時已過的延期不能寫成已套用。"""
    session = _Session(resource)
    past = datetime.now(timezone.utc).date() - timedelta(days=1)
    db_request = SimpleNamespace(
        resource_vmid=150,
        requested_expiry_date=past,
        applied_at=None,
        apply_error=None,
    )
    with pytest.raises(BadRequestError) as raised:
        scs._apply_expiry_extension(session, db_request)
    assert raised.value.message == t("spec_change.expiry_must_be_future")
    assert db_request.applied_at is None
    assert resource.expiry_date != past


def test_apply_extension_without_resource_fails() -> None:
    session = _Session(None)
    db_request = SimpleNamespace(
        resource_vmid=150, requested_expiry_date=date.today(), applied_at=None
    )
    with pytest.raises(BadRequestError):
        scs._apply_expiry_extension(session, db_request)


# ---------------------------------------------------------------------------
# 核准使用時段（自己申請的機器沒有 expiry_date，過期＝時段結束）
# ---------------------------------------------------------------------------


def test_window_only_machine_uses_window_end_as_current(
    resource: SimpleNamespace, window
) -> None:
    resource.expiry_date = None
    ended = date.today() - timedelta(days=3)
    window["request"] = _window(ended)

    # 已結束的時段仍可延，但要比時段迄日晚；比今天早的一律擋
    with pytest.raises(BadRequestError):
        scs._validate_expiry_request(
            session=None, vmid=150, request_in=_request_in(ended)
        )
    current = scs._validate_expiry_request(
        session=None,
        vmid=150,
        request_in=_request_in(date.today() + timedelta(days=14)),
    )
    assert current == ended


def test_effective_expiry_is_the_earlier_of_the_two(
    resource: SimpleNamespace, window
) -> None:
    window_end = date.today() + timedelta(days=5)
    window["request"] = _window(window_end)
    assert window_end < resource.expiry_date

    with pytest.raises(BadRequestError):
        scs._validate_expiry_request(
            session=None, vmid=150, request_in=_request_in(window_end)
        )
    current = scs._validate_expiry_request(
        session=None,
        vmid=150,
        request_in=_request_in(window_end + timedelta(days=1)),
    )
    assert current == window_end


def test_apply_extends_window_without_adding_expiry_date(
    resource: SimpleNamespace, window
) -> None:
    resource.expiry_date = None
    resource.auto_stop_reason = None
    resource.auto_stop_at = None
    request = _window(date.today() - timedelta(days=3))
    window["request"] = request
    session = _Session(resource)
    new_date = date.today() + timedelta(days=30)
    db_request = SimpleNamespace(
        resource_vmid=150, requested_expiry_date=new_date, applied_at=None, apply_error=None
    )

    scs._apply_expiry_extension(session, db_request)

    # 時段迄推到申請日期的最後一刻；不補 expiry_date（免得被拉進 TTL 刪除流程）
    assert request.end_at.date() == new_date
    assert request.end_at.hour == 23 and request.end_at.minute == 59
    assert resource.expiry_date is None
    assert request in session.added
    assert db_request.applied_at is not None


def test_apply_moves_both_clocks_but_never_backwards(
    resource: SimpleNamespace, window
) -> None:
    window_end = date.today() + timedelta(days=5)
    request = _window(window_end)
    window["request"] = request
    session = _Session(resource)

    # 申請日期介於兩者之間：只有較早的時段迄往後推，到期日不能被縮短
    between = resource.expiry_date - timedelta(days=2)
    original_expiry = resource.expiry_date
    scs._apply_expiry_extension(
        session,
        SimpleNamespace(resource_vmid=150, requested_expiry_date=between, applied_at=None, apply_error=None),
    )
    assert request.end_at.date() == between
    assert resource.expiry_date == original_expiry

    # 申請日期晚於兩者：兩個都推
    later = original_expiry + timedelta(days=20)
    scs._apply_expiry_extension(
        session,
        SimpleNamespace(resource_vmid=150, requested_expiry_date=later, applied_at=None, apply_error=None),
    )
    assert request.end_at.date() == later
    assert resource.expiry_date == later


def _card_attached(monkeypatch: pytest.MonkeyPatch, *mapping_ids: str) -> None:
    """PVE 上這台（vmid 150）實際掛的顯卡。

    預設容量檢查回「放不下」，讓既有的衝突測試照舊被擋；要測有剩餘
    名額時在測試裡再換 free_slots_by_node。
    """
    monkeypatch.setattr(
        gpu_assignment_service,
        "attached_mapping_ids",
        lambda vmid: list(mapping_ids) if vmid == 150 else [],
    )
    monkeypatch.setattr(
        gpu_assignment_service,
        "list_vm_gpus",
        lambda node, vmid: [
            gpu_assignment_service.VmGpu(
                slot=slot, mapping_id=mapping_id, mdev_profile=None, raw=""
            )
            for slot, mapping_id in enumerate(mapping_ids)
        ]
        if vmid == 150
        else [],
    )
    monkeypatch.setattr(
        gpu_assignment_service,
        "free_slots_by_node",
        lambda mapping_id, **_kwargs: {"node-a": -1},
    )
    monkeypatch.setattr(
        gpu_assignment_service, "usage_unreadable_nodes", lambda _node: frozenset()
    )
    monkeypatch.setattr(
        expiry_service.proxmox_service,
        "find_resource",
        lambda vmid, **_kw: {"node": "node-a", "type": "qemu", "vmid": vmid},
    )


def test_gpu_window_conflict_blocks_validation_and_apply(
    resource: SimpleNamespace, window, monkeypatch: pytest.MonkeyPatch
) -> None:
    resource.expiry_date = None
    request = _window(date.today() - timedelta(days=1))
    window["request"] = request
    _card_attached(monkeypatch, "gpu-h200-0")
    other = _window(date.today() + timedelta(days=40))
    captured: dict[str, object] = {}

    def fake_overlap(**kwargs):
        captured.update(kwargs)
        return [other]

    monkeypatch.setattr(
        expiry_service.vm_request_repo,
        "get_unprovisioned_gpu_requests_overlapping_window",
        fake_overlap,
    )
    new_date = date.today() + timedelta(days=30)

    with pytest.raises(BadRequestError):
        scs._validate_expiry_request(
            session=None, vmid=150, request_in=_request_in(new_date)
        )
    assert captured["gpu_mapping_id"] == "gpu-h200-0"
    assert captured["exclude_request_id"] == request.id
    assert captured["window_start"] == request.end_at

    with pytest.raises(BadRequestError):
        scs._apply_expiry_extension(
            _Session(resource),
            SimpleNamespace(resource_vmid=150, requested_expiry_date=new_date, applied_at=None, apply_error=None),
        )
    # 衝突時什麼都不該動
    assert request.end_at.date() == date.today() - timedelta(days=1)


@pytest.mark.parametrize("no_expiry", [False, True])
def test_expiry_origin_still_excludes_the_machines_own_request(
    resource: SimpleNamespace,
    window,
    monkeypatch: pytest.MonkeyPatch,
    no_expiry: bool,
) -> None:
    """時段沒有結束時間、靠到期日結束：起點是到期日那天的最後一刻，但仍排除這台
    自己的申請（不論它有沒有結束時間），不會撞到自己建機時的預約。"""
    own = _window(date.today())
    own.end_at = None
    window["request"] = own
    _card_attached(monkeypatch, "gpu-h200-0")
    captured: dict[str, object] = {}

    def fake_overlap(**kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(
        expiry_service.vm_request_repo,
        "get_unprovisioned_gpu_requests_overlapping_window",
        fake_overlap,
    )

    scs._validate_expiry_request(
        session=None,
        vmid=150,
        request_in=(
            _no_expiry_request()
            if no_expiry
            else _request_in(resource.expiry_date + timedelta(days=20))
        ),
    )

    assert captured["exclude_request_id"] == own.id
    assert captured["window_start"] == expiry_service.end_of_day(resource.expiry_date)


def test_gpu_window_with_spare_capacity_passes_validation(
    resource: SimpleNamespace, window, monkeypatch: pytest.MonkeyPatch
) -> None:
    """有重疊預約但本節點還有名額時，送單驗證放行（不是只要有預約就擋）。"""
    resource.expiry_date = None
    request = _window(date.today() - timedelta(days=1))
    window["request"] = request
    _card_attached(monkeypatch, "gpu-h200-0")
    other = _window(date.today() + timedelta(days=40))
    monkeypatch.setattr(
        expiry_service.vm_request_repo,
        "get_unprovisioned_gpu_requests_overlapping_window",
        lambda **kwargs: [other],
    )
    monkeypatch.setattr(
        gpu_assignment_service,
        "free_slots_by_node",
        lambda mapping_id, **kwargs: {"node-a": 1},
    )

    current = scs._validate_expiry_request(
        session=None,
        vmid=150,
        request_in=_request_in(date.today() + timedelta(days=30)),
    )

    assert current == request.end_at.date()


def test_non_gpu_window_skips_gpu_check(
    resource: SimpleNamespace, window, monkeypatch: pytest.MonkeyPatch
) -> None:
    resource.expiry_date = None
    window["request"] = _window(date.today() - timedelta(days=1))

    def boom(**kwargs):  # pragma: no cover - 被呼叫就是錯
        raise AssertionError("non-GPU machines must not query GPU reservations")

    monkeypatch.setattr(
        expiry_service.vm_request_repo, "get_unprovisioned_gpu_requests_overlapping_window", boom
    )
    scs._validate_expiry_request(
        session=None,
        vmid=150,
        request_in=_request_in(date.today() + timedelta(days=7)),
    )


def test_window_of_deleted_machine_is_ignored(
    resource: SimpleNamespace, window
) -> None:
    """舊機器刪除後申請單保留 vmid；VMID 被新機器回收時不能拿它的時段當目前到期。"""
    from app.domain.resource_markers import RESOURCE_DELETED_BY_USER_MARKER

    resource.expiry_date = None
    consumed = _window(date.today() + timedelta(days=20))
    consumed.resource_warning = RESOURCE_DELETED_BY_USER_MARKER
    window["request"] = consumed

    current = scs._validate_expiry_request(
        session=None,
        vmid=150,
        request_in=_request_in(date.today() + timedelta(days=7)),
    )
    assert current is None


def test_gpu_conflict_with_open_ended_reservation_is_reported(
    resource: SimpleNamespace, window, monkeypatch: pytest.MonkeyPatch
) -> None:
    """對方的預約沒有結束時間（無期限）時也要能回報，訊息給的是對方從哪天開始。"""
    resource.expiry_date = None
    window["request"] = _window(date.today() - timedelta(days=1))
    _card_attached(monkeypatch, "gpu-h200-0")
    other = _window(date.today() + timedelta(days=40))
    other.start_at = _taipei_midnight_as_utc(20)
    other.end_at = None
    monkeypatch.setattr(
        expiry_service.vm_request_repo,
        "get_unprovisioned_gpu_requests_overlapping_window",
        lambda **kwargs: [other],
    )

    with pytest.raises(BadRequestError) as raised:
        scs._validate_expiry_request(
            session=None,
            vmid=150,
            request_in=_request_in(
                date.today() + timedelta(days=30), timezone="Asia/Taipei"
            ),
        )
    # 對方從台灣當地 20 天後 00:00 開始（UTC 前一天 16:00）：訊息要報台灣那天
    assert (date.today() + timedelta(days=20)).isoformat() in raised.value.message


def _taipei_midnight_as_utc(day_offset: int) -> datetime:
    """台灣 ``day_offset`` 天後 00:00，在 UTC 是前一天 16:00（表單選當地 00:00 的寫法）。"""
    utc_day = date.today() + timedelta(days=day_offset - 1)
    return datetime(utc_day.year, utc_day.month, utc_day.day, 16, tzinfo=timezone.utc)


def test_submission_gpu_conflict_date_uses_applicant_timezone(
    resource: SimpleNamespace, window, monkeypatch: pytest.MonkeyPatch
) -> None:
    """對方從台灣某天 00:00 開始用（UTC 前一天 16:00）：送單衝突訊息要報台灣那天。"""
    resource.expiry_date = None
    window["request"] = _window(date.today() - timedelta(days=1))
    _card_attached(monkeypatch, "gpu-h200-0")
    other = _window(date.today() + timedelta(days=40))
    other.start_at = _taipei_midnight_as_utc(20)
    other.end_at = None
    monkeypatch.setattr(
        expiry_service.vm_request_repo,
        "get_unprovisioned_gpu_requests_overlapping_window",
        lambda **kwargs: [other],
    )

    with pytest.raises(BadRequestError) as raised:
        scs._validate_expiry_request(
            session=None,
            vmid=150,
            request_in=_request_in(
                date.today() + timedelta(days=30), timezone="Asia/Taipei"
            ),
        )
    assert raised.value.message == t(
        "spec_change.expiry_gpu_reserved",
        date=(date.today() + timedelta(days=20)).isoformat(),
    )


def test_submission_no_expiry_gpu_conflict_date_uses_applicant_timezone(
    resource: SimpleNamespace, window, monkeypatch: pytest.MonkeyPatch
) -> None:
    """送單改成無期限撞到預約時，衝突訊息的日期也要按申請人的時區換算。"""
    resource.expiry_date = None
    window["request"] = _window(date.today() + timedelta(days=5))
    _card_attached(monkeypatch, "gpu-h200-0")
    other = _window(date.today() + timedelta(days=400))
    other.start_at = _taipei_midnight_as_utc(20)
    other.end_at = None
    monkeypatch.setattr(
        expiry_service.vm_request_repo,
        "get_unprovisioned_gpu_requests_overlapping_window",
        lambda **kwargs: [other],
    )

    with pytest.raises(BadRequestError) as raised:
        scs._validate_expiry_request(
            session=None,
            vmid=150,
            request_in=_no_expiry_request(timezone="Asia/Taipei"),
        )
    assert raised.value.message == t(
        "spec_change.no_expiry_gpu_reserved",
        date=(date.today() + timedelta(days=20)).isoformat(),
    )


def test_apply_no_expiry_gpu_conflict_date_uses_reviewer_timezone(
    resource: SimpleNamespace, window, monkeypatch: pytest.MonkeyPatch
) -> None:
    """核准改成無期限撞到預約時，衝突訊息的日期也要按核准者的時區換算。"""
    resource.expiry_date = None
    request = _window(date.today() + timedelta(days=5))
    window["request"] = request
    _card_attached(monkeypatch, "gpu-h200-0")
    other = _window(date.today() + timedelta(days=400))
    other.start_at = _taipei_midnight_as_utc(20)
    other.end_at = None
    monkeypatch.setattr(
        expiry_service.vm_request_repo,
        "get_unprovisioned_gpu_requests_overlapping_window",
        lambda **kwargs: [other],
    )

    with pytest.raises(BadRequestError) as raised:
        scs._apply_expiry_extension(
            _Session(resource),
            SimpleNamespace(
                resource_vmid=150,
                requested_expiry_date=None,
                requested_no_expiry=True,
                applied_at=None,
                apply_error=None,
            ),
            tz="Asia/Taipei",
        )
    assert raised.value.message == t(
        "spec_change.no_expiry_gpu_reserved",
        date=(date.today() + timedelta(days=20)).isoformat(),
    )
    assert request.end_at is not None


def test_extension_cancels_the_stop_scheduled_for_the_old_window_end(
    resource: SimpleNamespace, window
) -> None:
    """時段結束時排程器排的關機（期限＝舊迄點）在延期後不成立；別的自動關機不動。"""
    resource.expiry_date = None
    request = _window(date.today() - timedelta(days=1))
    window["request"] = request
    new_date = date.today() + timedelta(days=30)

    def _extend() -> None:
        scs._apply_expiry_extension(
            _Session(resource),
            SimpleNamespace(
                resource_vmid=150, requested_expiry_date=new_date, applied_at=None, apply_error=None
            ),
        )

    # 上課時段排的 window_grace：期限不是舊迄點，留著
    course_stop = request.end_at + timedelta(minutes=30)
    resource.auto_stop_reason = "window_grace"
    resource.auto_stop_at = course_stop
    old_end_at = request.end_at
    _extend()
    assert resource.auto_stop_at == course_stop

    request.end_at = old_end_at
    resource.auto_stop_at = old_end_at
    _extend()
    assert resource.auto_stop_at is None
    assert resource.auto_stop_reason is None


# ---------------------------------------------------------------------------
# 改成無期限
# ---------------------------------------------------------------------------


def _no_expiry_request(timezone: str | None = None) -> SpecChangeRequestCreate:
    return SpecChangeRequestCreate(
        vmid=150,
        change_type=SpecChangeType.expiry,
        reason="研究室長期服務，不再設到期日",
        requested_no_expiry=True,
        timezone=timezone,
    )


def test_no_expiry_request_cannot_carry_a_date_or_another_change_type() -> None:
    with pytest.raises(ValueError):
        SpecChangeRequestCreate(
            vmid=150,
            change_type=SpecChangeType.expiry,
            reason="研究室長期服務，不再設到期日",
            requested_no_expiry=True,
            requested_expiry_date=date.today() + timedelta(days=30),
        )
    with pytest.raises(ValueError):
        SpecChangeRequestCreate(
            vmid=150,
            change_type=SpecChangeType.cpu,
            reason="研究室長期服務，不再設到期日",
            requested_cpu=4,
            requested_no_expiry=True,
        )


def test_no_expiry_needs_a_machine_that_expires(
    resource: SimpleNamespace, window
) -> None:
    assert (
        scs._validate_expiry_request(
            session=None, vmid=150, request_in=_no_expiry_request()
        )
        == resource.expiry_date
    )

    # 沒有到期日、時段也沒有結束時間：已經是無期限
    resource.expiry_date = None
    open_ended = _window(date.today())
    open_ended.end_at = None
    window["request"] = open_ended
    with pytest.raises(BadRequestError) as raised:
        scs._validate_expiry_request(
            session=None, vmid=150, request_in=_no_expiry_request()
        )
    assert raised.value.message == t("spec_change.already_no_expiry")


def test_no_expiry_is_blocked_by_any_later_gpu_reservation(
    resource: SimpleNamespace, window, monkeypatch: pytest.MonkeyPatch
) -> None:
    resource.expiry_date = None
    request = _window(date.today() + timedelta(days=5))
    window["request"] = request
    _card_attached(monkeypatch, "gpu-h200-0")
    other = _window(date.today() + timedelta(days=400))
    other.start_at = _taipei_midnight_as_utc(390)
    captured: dict[str, object] = {}

    def fake_overlap(**kwargs):
        captured.update(kwargs)
        return [other]

    monkeypatch.setattr(
        expiry_service.vm_request_repo,
        "get_unprovisioned_gpu_requests_overlapping_window",
        fake_overlap,
    )

    with pytest.raises(BadRequestError) as raised:
        scs._validate_expiry_request(
            session=None,
            vmid=150,
            request_in=_no_expiry_request(timezone="Asia/Taipei"),
        )
    # 沒有結束時間：舊迄點之後的預約都算衝突
    assert captured["window_start"] == request.end_at
    assert captured["window_end"] == request.end_at + timedelta(days=3650)
    # 對方從台灣當地 390 天後 00:00 開始（UTC 前一天 16:00）：訊息要報台灣那天
    assert raised.value.message == t(
        "spec_change.no_expiry_gpu_reserved",
        date=(date.today() + timedelta(days=390)).isoformat(),
    )

    with pytest.raises(BadRequestError):
        scs._apply_expiry_extension(
            _Session(resource),
            SimpleNamespace(
                resource_vmid=150,
                requested_expiry_date=None,
                requested_no_expiry=True,
                applied_at=None,
                apply_error=None,
            ),
        )
    assert request.end_at is not None


def test_apply_no_expiry_clears_both_clocks(resource: SimpleNamespace, window) -> None:
    request = _window(date.today() - timedelta(days=2))
    window["request"] = request
    # 時段已經結束：排程器排的關機還掛著
    resource.auto_stop_reason = "window_grace"
    resource.auto_stop_at = request.end_at
    session = _Session(resource)
    db_request = SimpleNamespace(
        resource_vmid=150,
        requested_expiry_date=None,
        requested_no_expiry=True,
        applied_at=None,
        apply_error="old",
    )

    scs._apply_expiry_extension(session, db_request)

    assert resource.expiry_date is None
    assert request.end_at is None
    assert request in session.added
    assert resource.expiry_notified_at is None
    assert resource.scheduled_deletion_at is None
    assert resource.auto_stop_at is None
    assert resource.auto_stop_reason is None
    assert db_request.applied_at is not None
    assert db_request.apply_error is None


def test_describe_changes_for_no_expiry() -> None:
    request = SimpleNamespace(
        requested_cpu=None,
        requested_memory=None,
        requested_disk=None,
        current_expiry_date=date(2026, 12, 31),
        requested_expiry_date=None,
        requested_no_expiry=True,
    )
    assert scs._describe_changes(request) == ["Expiry: 2026-12-31 -> unlimited"]
