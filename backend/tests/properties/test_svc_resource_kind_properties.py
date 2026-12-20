"""機器來源判定（``services/resource/kind``）的不變量。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest import mock

from hypothesis import given
from hypothesis import strategies as st

from app.services.resource import kind

KINDS = {"personal", "shared", "teaching_class", "quick_practice", "course"}
REQUEST_KINDS = [None, "quick_template", "course", "custom", "template", ""]

class_ids = st.sampled_from([uuid.UUID(int=i) for i in range(1, 5)])
user_ids = st.sampled_from([uuid.UUID(int=i) for i in range(10, 14)])
resources = st.builds(
    SimpleNamespace,
    teaching_class_id=st.one_of(st.none(), class_ids),
    allocation_scope=st.sampled_from([None, "personal", "teaching_class"]),
    user_id=user_ids,
    request_id=st.one_of(st.none(), st.sampled_from([uuid.UUID(int=i) for i in range(20, 24)])),
    vmid=st.integers(100, 999),
)


@given(
    resource=st.one_of(st.none(), resources),
    is_practice=st.booleans(),
    request_kind=st.sampled_from(REQUEST_KINDS),
)
def test_classification_precedence(
    resource: SimpleNamespace | None, is_practice: bool, request_kind: str | None
) -> None:
    """班級標記優先於快速練習，快速練習優先於課程；都不是就是個人申請。"""
    result = kind.classify(resource, is_practice=is_practice, request_kind=request_kind)
    assert result in KINDS
    # 「共享給我」是觀看者與機器的關係，不是機器本身的來源
    assert result != "shared"
    if resource is None:
        assert result == "personal"
        return
    in_class = bool(resource.teaching_class_id) or (
        resource.allocation_scope == "teaching_class"
    )
    assert (result == "teaching_class") == in_class
    if not in_class:
        practice = is_practice or request_kind == "quick_template"
        assert (result == "quick_practice") == practice
        if not practice:
            assert result == ("course" if request_kind == "course" else "personal")


@given(resource=resources, viewer=user_ids, owned=st.sets(class_ids, max_size=4))
def test_own_class_machine_is_never_labelled_a_student_machine(
    resource: SimpleNamespace, viewer: uuid.UUID, owned: set[uuid.UUID]
) -> None:
    """班級機分給觀看者本人時一律是「分配給我」（student），不論他是不是這班的老師。

    Regression: 73213a3b 原本先判斷「班級擁有者」，老師擁有自己班上的機器時被標成
    學生機器、旁邊再寫老師自己的名字。
    """
    resource.user_id = viewer
    relation = kind.class_relation_for(resource, viewer_id=viewer, owned_class_ids=owned)
    assert relation == ("student" if resource.teaching_class_id else None)


@given(
    resource=resources,
    viewer=user_ids,
    owned=st.sets(class_ids, max_size=4),
    more=st.sets(class_ids, max_size=4),
)
def test_class_relation_rules(
    resource: SimpleNamespace,
    viewer: uuid.UUID,
    owned: set[uuid.UUID],
    more: set[uuid.UUID],
) -> None:
    """不是班級機一律 None；別人的班級機只有在我開的班才是 teacher；多開幾班只會多看到。"""
    relation = kind.class_relation_for(resource, viewer_id=viewer, owned_class_ids=owned)
    if not resource.teaching_class_id:
        assert relation is None
        return
    if resource.user_id != viewer:
        assert relation == ("teacher" if resource.teaching_class_id in owned else None)
    wider = kind.class_relation_for(
        resource, viewer_id=viewer, owned_class_ids=owned | more
    )
    if relation is not None:
        assert wider == relation
    assert kind.class_relation_for(None, viewer_id=viewer, owned_class_ids=owned) is None


@given(
    batch=st.lists(resources, max_size=6, unique_by=lambda r: r.vmid),
    practice_ids=st.sets(st.sampled_from([uuid.UUID(int=i) for i in range(20, 24)])),
    kinds_by_request=st.dictionaries(
        st.sampled_from([uuid.UUID(int=i) for i in range(20, 24)]),
        st.sampled_from(["quick_template", "course", "custom"]),
    ),
)
def test_batch_classification_agrees_with_single(
    batch: list[SimpleNamespace],
    practice_ids: set[uuid.UUID],
    kinds_by_request: dict[uuid.UUID, str],
) -> None:
    """一次判定多台（兩個批次查詢）與逐台判定的結果相同。"""
    with (
        mock.patch.object(kind, "practice_request_ids", return_value=practice_ids),
        mock.patch.object(
            kind,
            "request_kinds",
            side_effect=lambda _session, ids: {
                rid: kinds_by_request[rid]
                for rid in ids
                if rid is not None and rid in kinds_by_request
            },
        ),
    ):
        result = kind.classify_many(session=None, resources=batch)  # type: ignore[arg-type]
    assert set(result) == {r.vmid for r in batch}
    for r in batch:
        assert result[r.vmid] == kind.classify(
            r,
            is_practice=r.request_id in practice_ids,
            request_kind=kinds_by_request.get(r.request_id) if r.request_id else None,
        )
