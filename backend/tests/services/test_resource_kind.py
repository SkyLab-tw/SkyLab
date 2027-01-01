"""機器來源判定：Resource 沒有 source 欄位，四種來源要用組合推導，這裡鎖住規則。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from app.services.resource import kind
from tests.utils.fake_rows import Rows

ME = uuid.uuid4()
OTHER = uuid.uuid4()
CLASS = uuid.uuid4()


def _res(**kw):
    base = {
        "vmid": 100,
        "user_id": ME,
        "teaching_class_id": None,
        "allocation_scope": "personal",
        "request_id": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def test_orphaned_class_scope_still_counts_as_class() -> None:
    r = _res(teaching_class_id=None, allocation_scope="teaching_class")
    assert kind.classify(r) == "teaching_class"


def test_class_relation_ownership_beats_class_owner() -> None:
    r = _res(teaching_class_id=CLASS, allocation_scope="teaching_class", user_id=OTHER)
    assert kind.class_relation_for(r, viewer_id=ME, owned_class_ids={CLASS}) == "teacher"
    mine = _res(teaching_class_id=CLASS, allocation_scope="teaching_class", user_id=ME)
    assert kind.class_relation_for(mine, viewer_id=ME, owned_class_ids=set()) == "student"
    # 老師擁有自己班上的機器：是「分配給我的班級機」，不是學生機器
    assert kind.class_relation_for(mine, viewer_id=ME, owned_class_ids={CLASS}) == "student"
    assert kind.class_relation_for(mine, viewer_id=OTHER, owned_class_ids=set()) is None
    assert kind.class_relation_for(_res(), viewer_id=ME, owned_class_ids={CLASS}) is None


def test_classify_many_batches_lookups(monkeypatch) -> None:
    practice_req = uuid.uuid4()
    course_req = uuid.uuid4()
    monkeypatch.setattr(kind, "practice_request_ids", lambda session: {practice_req})
    monkeypatch.setattr(
        kind, "request_kinds", lambda session, ids: {course_req: "course"}
    )
    rows = [
        _res(vmid=1, request_id=practice_req),
        _res(vmid=2, request_id=course_req),
        _res(vmid=3),
        _res(vmid=4, teaching_class_id=CLASS, allocation_scope="teaching_class"),
    ]
    assert kind.classify_many(None, rows) == {  # type: ignore[arg-type]
        1: "quick_practice",
        2: "course",
        3: "personal",
        4: "teaching_class",
    }


class _FakeSession:
    """Returns queued result lists in call order."""

    def __init__(self, *results: list[Any]) -> None:
        self.results = list(results)
        self.statements: list[Any] = []

    def exec(self, stmt: Any) -> Rows:
        self.statements.append(stmt)
        return Rows(self.results.pop(0))


def test_request_kinds_empty_skips_query() -> None:
    session = _FakeSession()
    assert kind.request_kinds(session, [None, None]) == {}  # type: ignore[arg-type]
    assert session.statements == []


def test_request_kinds_drops_blank_kinds() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    session = _FakeSession([(a, "course"), (b, None)])
    assert kind.request_kinds(session, [a, None, b]) == {a: "course"}  # type: ignore[arg-type]


def test_user_display_names() -> None:
    assert kind.user_display_names(_FakeSession(), [None]) == {}  # type: ignore[arg-type,list-item]
    named, unnamed = uuid.uuid4(), uuid.uuid4()
    session = _FakeSession(
        [(named, "王小明", "ming@example.com"), (unnamed, None, "x@example.com")]
    )
    out = kind.user_display_names(session, [named, unnamed, named])  # type: ignore[arg-type]
    assert out == {named: "王小明", unnamed: "x@example.com"}
