"""開班老師自己那一套班級機器：班級不是「可以上課」時，老師照樣開得了。

老師對班上學生的機器一直不受班級狀態限制（走老師的分支）；他自己那一套機器
擁有者也是他，以前卻先進「機器是我的」那條學生的路，班級一離開 active（例如
partial_failed）就被當成學生擋下。學生的限制不變。

``services.resource.access``（主控台、開關機等）與 ``services.teaching.access``
（資源詳情各卡）是同一條規則，兩邊都驗。
"""

import uuid
from types import SimpleNamespace

import pytest

from app.exceptions import PermissionDeniedError
from app.models import Resource, TeachingClass, TeachingClassStatus, UserRole
from app.services.resource import access as resource_access
from app.services.teaching import access as teaching_access

VMID = 601


class _Session:
    def __init__(self, *, resource, teaching_class):
        self.resource = resource
        self.teaching_class = teaching_class

    def get(self, model, _key):
        if model is TeachingClass:
            return self.teaching_class
        if model is Resource:
            return self.resource
        return None


def _user(role: UserRole) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), role=role, is_superuser=False, email=f"{role.value}@x.edu"
    )


def _setup(monkeypatch, *, owner, machine_user, status):
    teaching_class = SimpleNamespace(id=uuid.uuid4(), owner_id=owner.id, status=status)
    resource = SimpleNamespace(
        vmid=VMID,
        user_id=machine_user.id,
        teaching_class_id=teaching_class.id,
        allocation_scope="teaching_class",
    )
    monkeypatch.setattr(
        resource_access.resource_repo,
        "get_resource_by_vmid",
        lambda **_kwargs: resource,
    )
    return _Session(resource=resource, teaching_class=teaching_class)


def _checks(session, user):
    return (
        lambda: resource_access.require_resource_ownership(
            session=session, user=user, vmid=VMID
        ),
        lambda: teaching_access.require_vm_teaching_access(session, user, VMID),
    )


@pytest.mark.parametrize(
    "status",
    [
        TeachingClassStatus.partial_failed,
        TeachingClassStatus.provisioning,
        TeachingClassStatus.pending_review,
    ],
)
def test_owner_opens_own_class_machine_when_class_is_not_active(monkeypatch, status):
    teacher = _user(UserRole.teacher)
    session = _setup(monkeypatch, owner=teacher, machine_user=teacher, status=status)

    for check in _checks(session, teacher):
        check()


def test_owner_still_opens_students_machines_when_class_is_not_active(monkeypatch):
    teacher = _user(UserRole.teacher)
    student = _user(UserRole.student)
    session = _setup(
        monkeypatch,
        owner=teacher,
        machine_user=student,
        status=TeachingClassStatus.partial_failed,
    )

    for check in _checks(session, teacher):
        check()


def test_student_is_still_blocked_when_class_is_not_active(monkeypatch):
    teacher = _user(UserRole.teacher)
    student = _user(UserRole.student)
    session = _setup(
        monkeypatch,
        owner=teacher,
        machine_user=student,
        status=TeachingClassStatus.partial_failed,
    )

    for check in _checks(session, student):
        with pytest.raises(PermissionDeniedError) as caught:
            check()
        # 仍是「不開放學生使用」，不是一般的沒有權限
        assert "學生" in caught.value.message


def test_student_opens_own_machine_while_class_is_active(monkeypatch):
    teacher = _user(UserRole.teacher)
    student = _user(UserRole.student)
    session = _setup(
        monkeypatch,
        owner=teacher,
        machine_user=student,
        status=TeachingClassStatus.active,
    )

    for check in _checks(session, student):
        check()


def test_another_teacher_enrolled_as_student_is_treated_as_a_student(monkeypatch):
    """其他老師當這個班的學生：對自己那一套機器跟學生一樣受班級狀態限制。"""
    owner = _user(UserRole.teacher)
    colleague = _user(UserRole.teacher)
    session = _setup(
        monkeypatch,
        owner=owner,
        machine_user=colleague,
        status=TeachingClassStatus.partial_failed,
    )

    for check in _checks(session, colleague):
        with pytest.raises(PermissionDeniedError):
            check()
