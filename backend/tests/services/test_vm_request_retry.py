"""重試申請：沒 vmid 的 clone 失敗照舊重送；已建好機器的開機失敗要重設狀態讓排程接手。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.i18n import t
from app.domain.resource_markers import RESOURCE_DELETED_MARKERS
from app.exceptions import (
    BadRequestError,
    NotFoundError,
    PermissionDeniedError,
    ProxmoxError,
)
from app.models import VMProvisioningStatus, VMRequestStatus
from app.services.resource import access as resource_access
from app.services.resource import resource_service as resource_service_module
from app.services.scheduling import coordinator
from app.services.vm import vm_request_service

# retry_env 的替身會換掉 start_window_state；用真實判斷的測試要在模組載入時
# 先把原函式存起來，測試裡再換回去。
_REAL_START_WINDOW_STATE = resource_service_module.start_window_state


class _FakeSession:
    def __init__(self, *_args: Any) -> None:
        self.commits = 0
        self.rollbacks = 0

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *_exc: Any) -> None:
        """測試替身。"""

    def add(self, _obj: Any) -> None:
        """測試替身。"""

    def commit(self) -> None:
        self.commits += 1

    def refresh(self, _obj: Any) -> None:
        """測試替身。"""

    def rollback(self) -> None:
        self.rollbacks += 1

    def expire_all(self) -> None:
        """測試替身。"""


def _request(**overrides: Any) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "status": VMRequestStatus.approved,
        "vmid": None,
        "provisioning_status": VMProvisioningStatus.failed,
        "provisioning_error": "boom",
        "resource_warning": None,
        "start_at": None,
        "end_at": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture
def retry_env(monkeypatch: pytest.MonkeyPatch):
    submitted: list[Any] = []
    monkeypatch.setattr(vm_request_service, "require_vm_request_cancel", lambda *_a: None)
    monkeypatch.setattr(vm_request_service, "_submit_provision", lambda _s, req: submitted.append(req))
    monkeypatch.setattr(vm_request_service, "_to_public", lambda req, **_k: req)
    # 預設放行已建好機器的管理權與時段檢查（不碰資料庫）；個別測試再覆寫。
    monkeypatch.setattr(resource_access, "require_resource_management", lambda **_kw: None)
    monkeypatch.setattr(
        resource_service_module, "start_window_state", lambda **_kw: (None, None, None)
    )

    def run(request: SimpleNamespace) -> tuple[Any, _FakeSession]:
        monkeypatch.setattr(
            vm_request_service.vm_request_repo, "get_vm_request_by_id", lambda **_kw: request
        )
        session = _FakeSession()
        result = vm_request_service.retry(
            session=session, request_id=request.id, current_user=SimpleNamespace(id=uuid.uuid4())
        )
        return result, session

    return run, submitted


def test_retry_without_vmid_resubmits_clone(retry_env) -> None:
    run, submitted = retry_env
    request = _request()

    run(request)

    assert submitted == [request]
    assert request.provisioning_status == VMProvisioningStatus.failed


def test_retry_existing_vm_resets_status_for_scheduler(retry_env) -> None:
    run, submitted = retry_env
    request = _request(vmid=482, provisioning_error="start failed")

    _, session = run(request)

    assert request.provisioning_status == VMProvisioningStatus.pending
    assert request.provisioning_error is None
    assert session.commits == 1
    assert submitted == [request]


def test_retry_existing_vm_rejects_when_caller_lost_management(
    monkeypatch: pytest.MonkeyPatch, retry_env
) -> None:
    """機器已轉移給別人：原申請人不能再用申請單重試把別人的機器開起來。"""
    run, submitted = retry_env

    def _deny(**_kw: Any) -> None:
        raise PermissionDeniedError("no manage permission")

    monkeypatch.setattr(resource_access, "require_resource_management", _deny)
    request = _request(vmid=482, provisioning_error="start failed")

    with pytest.raises(PermissionDeniedError):
        run(request)

    assert submitted == []
    assert request.provisioning_status == VMProvisioningStatus.failed


@pytest.mark.parametrize(
    "reason", ["window_ended", "window_not_started", "expired", "class_inactive"]
)
def test_retry_existing_vm_rejects_outside_start_window(
    monkeypatch: pytest.MonkeyPatch, retry_env, reason: str
) -> None:
    """已建好機器的重試要和一般開機共用 start_window_state 的時段判斷。"""
    run, submitted = retry_env
    monkeypatch.setattr(
        resource_service_module,
        "start_window_state",
        lambda **_kw: (reason, None, None),
    )
    request = _request(vmid=482, provisioning_error="start failed")

    with pytest.raises(BadRequestError):
        run(request)

    assert submitted == []
    assert request.provisioning_status == VMProvisioningStatus.failed


def test_retry_existing_vm_rejects_expired_with_real_start_window_state(
    monkeypatch: pytest.MonkeyPatch, retry_env
) -> None:
    """用真的 start_window_state：資源到期日已過時重試要擋下，不可入列開機。

    資源的 expiry_date 與申請單的 end_at 都是昨天，真的判斷會先回 expired
    （而不是 window_ended），重試必須依此擋下並保持 failed。
    """
    from datetime import UTC, datetime, timedelta

    run, submitted = retry_env
    yesterday = datetime.now(UTC) - timedelta(days=1)
    monkeypatch.setattr(
        resource_service_module, "start_window_state", _REAL_START_WINDOW_STATE
    )
    monkeypatch.setattr(
        resource_service_module.resource_repo,
        "get_resource_by_vmid",
        lambda **_kw: SimpleNamespace(
            teaching_class_id=None, expiry_date=yesterday.date()
        ),
    )
    request = _request(
        vmid=482,
        provisioning_error="start failed",
        start_at=yesterday - timedelta(days=1),
        end_at=yesterday,
    )

    with pytest.raises(BadRequestError) as exc:
        run(request)

    assert exc.value.status_code == 400
    assert exc.value.message == t("resource.start_expired")
    assert submitted == []
    assert request.provisioning_status == VMProvisioningStatus.failed


def test_retry_existing_vm_rejects_expired(
    monkeypatch: pytest.MonkeyPatch, retry_env
) -> None:
    """已到期的機器重試要擋下：不能把申請單設回 pending 讓排程直接開機。"""
    run, submitted = retry_env
    monkeypatch.setattr(
        resource_service_module,
        "start_window_state",
        lambda **_kw: ("expired", None, None),
    )
    request = _request(vmid=482, provisioning_error="start failed")

    with pytest.raises(BadRequestError) as exc:
        run(request)

    assert exc.value.status_code == 400
    assert exc.value.message == t("resource.start_expired")
    assert request.provisioning_status == VMProvisioningStatus.failed
    assert submitted == []


def test_retry_without_vmid_rejects_when_window_ended(retry_env) -> None:
    from datetime import UTC, datetime, timedelta

    run, submitted = retry_env
    request = _request(end_at=datetime.now(UTC) - timedelta(hours=1))

    with pytest.raises(BadRequestError):
        run(request)

    assert submitted == []
    assert request.provisioning_status == VMProvisioningStatus.failed


def test_retry_without_vmid_allows_future_window(retry_env) -> None:
    from datetime import UTC, datetime, timedelta

    run, submitted = retry_env
    request = _request(end_at=datetime.now(UTC) + timedelta(hours=1))

    run(request)

    assert submitted == [request]


def test_retry_rejects_request_consumed_by_resource_deletion(retry_env) -> None:
    run, submitted = retry_env
    request = _request(vmid=482, resource_warning=next(iter(RESOURCE_DELETED_MARKERS)))

    with pytest.raises(BadRequestError):
        run(request)

    assert submitted == []
    assert request.provisioning_status == VMProvisioningStatus.failed


def test_retry_rejects_request_that_did_not_fail(retry_env) -> None:
    run, submitted = retry_env

    with pytest.raises(BadRequestError):
        run(_request(vmid=482, provisioning_status=VMProvisioningStatus.completed))

    assert submitted == []


def test_retry_returns_despite_provision_enqueue_failure(
    monkeypatch: pytest.MonkeyPatch, retry_env, caplog: pytest.LogCaptureFixture
) -> None:
    """入列失敗只記 ERROR：重試照常回傳，不能讓使用者誤以為重試沒生效。"""
    import logging

    run, submitted = retry_env

    def fail_submit(_session, _request):
        raise RuntimeError("redis unavailable")

    monkeypatch.setattr(vm_request_service, "_submit_provision", fail_submit)
    request = _request()

    with caplog.at_level(logging.ERROR, logger="app.services.vm.vm_request_service"):
        result, _session = run(request)

    assert result is request
    assert submitted == []
    assert any(
        record.levelno == logging.ERROR
        and "Failed to enqueue provisioning" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize(
    ("vmid", "error", "should_mark"),
    [
        (482, ProxmoxError("start failed"), True),
        (482, NotFoundError("gone"), False),
        (None, ProxmoxError("clone failed"), False),
    ],
)
def test_immediate_start_failure_marks_only_existing_vm_restarts(
    monkeypatch: pytest.MonkeyPatch, vmid: int | None, error: Exception, should_mark: bool
) -> None:
    request = _request(vmid=vmid, provisioning_status=VMProvisioningStatus.pending)
    marked: list[str] = []
    monkeypatch.setattr(coordinator, "Session", _FakeSession)
    monkeypatch.setattr(coordinator.vm_request_repo, "get_vm_request_by_id", lambda **_kw: request)

    def _raise(**_kw: Any) -> bool:
        raise error

    monkeypatch.setattr(coordinator, "_ensure_request_running", _raise)
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marked.append(kw["message"])
    )

    assert coordinator.process_single_request_start(request.id) is False
    assert marked == ([str(error)] if should_mark else [])
