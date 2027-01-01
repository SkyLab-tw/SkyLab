"""Branch coverage for app.ai.teacher_judge.file_service."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlmodel import Session

from app.ai.teacher_judge import file_service
from app.ai.teacher_judge.schemas import TeacherJudgeRubricAnalysis
from app.core.i18n import translate
from app.core.request_context import RequestContext, set_request_context
from app.models.teacher_judge_file import TeacherJudgeFile, TeacherJudgeFileStatus
from app.models.teacher_judge_script_artifact import TeacherJudgeScriptArtifact
from app.models.teacher_judge_session import (
    TeacherJudgeSession,
    TeacherJudgeSessionStatus,
)
from tests.ai.teacher_judge.helpers import make_session


@pytest.fixture
def data_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(file_service, "DATA_ROOT", root)
    return root


def _file(
    db: Session,
    class_id: uuid.UUID,
    *,
    filename: str | None = "rubric.pdf",
    **kwargs: Any,
) -> TeacherJudgeFile:
    item = TeacherJudgeFile(
        teaching_class_id=class_id,
        original_filename=filename,
        file_hash="a" * 64 if filename else None,
        template_key="linux",
        analysis_json={"items": []},
        **kwargs,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def _http_status(exc: pytest.ExceptionInfo[HTTPException]) -> int:
    return exc.value.status_code


def test_unlink_if_exists_removes_files_and_logs_errors(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "x.txt"
    target.write_text("x")
    file_service._unlink_if_exists(target)
    assert not target.exists()

    directory = tmp_path / "dir"
    directory.mkdir()
    with caplog.at_level("WARNING", logger=file_service.logger.name):
        file_service._unlink_if_exists(directory)
    assert "Failed to remove Teacher Judge file path" in caplog.text


def test_copy_filename_exhausted() -> None:
    names = ["rubric.pdf", *(f"rubric ({index}).pdf" for index in range(2, 1000))]
    fake = SimpleNamespace(exec=lambda statement: SimpleNamespace(all=lambda: names))
    with pytest.raises(HTTPException) as exc:
        file_service._copy_filename(
            session=fake,  # type: ignore[arg-type]
            teaching_class_id=uuid.uuid4(),
            original_filename="rubric.pdf",
        )
    assert _http_status(exc) == 409


def test_list_get_and_download_errors(data_root: Path) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    uploaded = _file(db, class_id)
    created = _file(db, class_id, filename=None, source_type="created")

    listed = file_service.list_files(session=db, teaching_class_id=class_id)
    assert {row.id for row in listed} == {str(uploaded.id), str(created.id)}

    with pytest.raises(HTTPException) as missing:
        file_service.get_file(
            session=db, teaching_class_id=uuid.uuid4(), file_id=uploaded.id
        )
    assert _http_status(missing) == 404

    with pytest.raises(HTTPException) as no_document:
        file_service.get_file_download(
            session=db, teaching_class_id=class_id, file_id=created.id
        )
    assert _http_status(no_document) == 409

    with pytest.raises(HTTPException) as no_bytes:
        file_service.get_file_download(
            session=db, teaching_class_id=class_id, file_id=uploaded.id
        )
    assert _http_status(no_bytes) == 404

    assert file_service.source_file_snapshot(
        session=db, teaching_class_id=class_id, file_id=None
    ) == (None, {})


def _analysis(*items: dict[str, Any]) -> TeacherJudgeRubricAnalysis:
    return TeacherJudgeRubricAnalysis.model_validate({"items": list(items)})


def test_update_file_analysis_rejects_replaced_and_stale_revision() -> None:
    db = make_session()
    class_id = uuid.uuid4()
    replaced = _file(
        db, class_id, filename="old.pdf", status=TeacherJudgeFileStatus.replaced
    )
    with pytest.raises(HTTPException) as exc:
        file_service.update_file_analysis(
            session=db,
            teaching_class_id=class_id,
            file_id=replaced.id,
            analysis=_analysis(),
        )
    assert _http_status(exc) == 409

    active = _file(db, class_id)
    with pytest.raises(HTTPException) as stale:
        file_service.update_file_analysis(
            session=db,
            teaching_class_id=class_id,
            file_id=active.id,
            analysis=_analysis(),
            expected_revision=5,
        )
    assert stale.value.detail["code"] == "teacher_judge_analysis_revision_conflict"


def test_update_file_analysis_machine_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    active = _file(db, class_id)
    monkeypatch.setattr(
        file_service,
        "load_class_machine_nodes",
        lambda session, teaching_class_id: [SimpleNamespace(node_key="web")],
    )

    def update(*items: dict[str, Any]) -> HTTPException:
        with pytest.raises(HTTPException) as exc:
            file_service.update_file_analysis(
                session=db,
                teaching_class_id=class_id,
                file_id=active.id,
                analysis=_analysis(*items),
            )
        return exc.value

    unknown_node = update(
        {"id": "a", "title": "A", "detectable": "auto", "target_node_key": "ghost"}
    )
    assert unknown_node.detail["code"] == "teacher_judge_target_node_not_in_class"
    assert unknown_node.detail["target_node_keys"] == ["ghost"]

    missing_target = update({"id": "b", "title": "B", "detectable": "auto"})
    assert missing_target.detail["code"] == "teacher_judge_target_node_required"
    assert missing_target.detail["item_ids"] == ["b"]

    monkeypatch.setattr(
        file_service, "rubric_item_machine_issues", lambda item: ["bad peer"]
    )
    contract = update({"title": "Untitled", "detectable": "manual", "id": ""})
    assert contract.detail["code"] == "teacher_judge_machine_contract_invalid"
    assert contract.detail["items"] == {"Untitled": ["bad peer"]}


def test_update_file_analysis_lost_race_to_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = iter(
        [
            SimpleNamespace(
                id=uuid.uuid4(),
                status=TeacherJudgeFileStatus.active,
                analysis_revision=1,
                analysis_json={"items": []},
            ),
            SimpleNamespace(
                id=uuid.uuid4(),
                status=TeacherJudgeFileStatus.replaced,
                analysis_revision=2,
                analysis_json={"items": []},
            ),
        ]
    )
    monkeypatch.setattr(file_service, "get_file", lambda **kwargs: next(files))
    monkeypatch.setattr(
        file_service, "load_class_machine_nodes", lambda session, class_id: []
    )
    monkeypatch.setattr(file_service, "analysis_write_issues", lambda *args: [])
    rolled_back: list[bool] = []
    fake_session = SimpleNamespace(
        execute=lambda statement: SimpleNamespace(rowcount=0),
        exec=lambda statement: SimpleNamespace(first=lambda: None),
        rollback=lambda: rolled_back.append(True),
    )
    with pytest.raises(HTTPException) as exc:
        file_service.update_file_analysis(
            session=fake_session,  # type: ignore[arg-type]
            teaching_class_id=uuid.uuid4(),
            file_id=uuid.uuid4(),
            analysis=_analysis(),
        )
    assert _http_status(exc) == 409
    assert rolled_back == [True]


def test_create_blank_file_validation() -> None:
    db = make_session()
    with pytest.raises(HTTPException) as blank:
        file_service.create_blank_file(
            session=db,
            teaching_class_id=uuid.uuid4(),
            created_by=None,
            display_name="   ",
            environment_keys=[],
        )
    assert _http_status(blank) == 422
    with pytest.raises(HTTPException) as unsupported:
        file_service.create_blank_file(
            session=db,
            teaching_class_id=uuid.uuid4(),
            created_by=None,
            display_name="Rubric",
            environment_keys=["windows"],
        )
    assert _http_status(unsupported) == 422


def test_clone_file_asset_rejects_invalid_sources(data_root: Path) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    source = _file(db, class_id)

    with pytest.raises(HTTPException) as other_class:
        file_service.clone_file_asset(
            session=db, source=source, teaching_class_id=uuid.uuid4(), created_by=None
        )
    assert _http_status(other_class) == 404

    incomplete = _file(db, class_id, filename="incomplete.pdf")
    incomplete.file_hash = None
    with pytest.raises(HTTPException) as no_hash:
        file_service.clone_file_asset(
            session=db, source=incomplete, teaching_class_id=class_id, created_by=None
        )
    assert _http_status(no_hash) == 409

    with pytest.raises(HTTPException) as missing_bytes:
        file_service.clone_file_asset(
            session=db, source=source, teaching_class_id=class_id, created_by=None
        )
    assert _http_status(missing_bytes) == 404


def test_clone_file_asset_cleans_up_when_copy_fails(
    data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    source = _file(db, class_id)
    file_service._stored_path(source.id, "rubric.pdf").write_bytes(b"pdf")

    def broken_copy(src: Path, dst: Path) -> None:
        Path(dst).write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(file_service.shutil, "copyfile", broken_copy)
    with pytest.raises(OSError, match="disk full"):
        file_service.clone_file_asset(
            session=db, source=source, teaching_class_id=class_id, created_by=None
        )
    leftovers = sorted(path.name for path in data_root.iterdir())
    assert leftovers == [f"{source.id}.pdf"]


def test_stage_restore_finalize_and_discard(data_root: Path) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    file = _file(db, class_id)
    stored = file_service._stored_path(file.id, "rubric.pdf")
    deleted = file_service._deleted_path(file.id, "rubric.pdf")
    stored.write_bytes(b"pdf")
    deleted.write_bytes(b"stale")
    artifact = TeacherJudgeScriptArtifact(
        teaching_class_id=class_id,
        name="script",
        template_key="linux",
        rubric_snapshot_json={},
        script_content="print(1)",
        policy_check_result_json={},
        ai_review_result_json={},
        source_file_id=file.id,
    )
    db.add(artifact)
    db.commit()

    stage = file_service.stage_file_delete(session=db, file=file)

    assert stage.path == stored
    assert not stored.exists()
    assert deleted.read_bytes() == b"pdf"
    assert artifact.source_file_id is None

    file_service.restore_file_delete(stage)
    assert stored.read_bytes() == b"pdf"
    assert not deleted.exists()

    file_service.restore_file_delete(stage)  # nothing staged any more

    # Finalize runs after the owning transaction commits and must remove the
    # staged bytes; calling it after restore above would only touch a path
    # that is already gone, so stage a fresh file and verify both paths.
    second = _file(db, class_id, filename="second.pdf")
    second_stored = file_service._stored_path(second.id, "second.pdf")
    second_deleted = file_service._deleted_path(second.id, "second.pdf")
    second_stored.write_bytes(b"second")
    finalize_stage = file_service.stage_file_delete(session=db, file=second)
    assert not second_stored.exists()
    assert second_deleted.read_bytes() == b"second"
    file_service.finalize_file_delete(finalize_stage)
    assert not second_stored.exists()
    assert not second_deleted.exists()

    file_service.discard_file_asset(file)
    assert not stored.exists()


def test_clone_and_download_success(data_root: Path) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    source = _file(db, class_id)
    file_service._stored_path(source.id, "rubric.pdf").write_bytes(b"pdf")

    path, name = file_service.get_file_download(
        session=db, teaching_class_id=class_id, file_id=source.id
    )
    assert (path.read_bytes(), name) == (b"pdf", "rubric.pdf")
    assert file_service._file_snapshot(None) == {}

    clone = file_service.clone_file_asset(
        session=db, source=source, teaching_class_id=class_id, created_by=None
    )
    assert clone.original_filename == "rubric (2).pdf"
    assert file_service._stored_path(clone.id, "rubric (2).pdf").read_bytes() == b"pdf"


def _attach_session(
    db: Session,
    class_id: uuid.UUID,
    file_id: uuid.UUID,
    status: TeacherJudgeSessionStatus,
) -> None:
    db.add(
        TeacherJudgeSession(
            teaching_class_id=class_id,
            title="檢查",
            status=status,
            selected_file_id=file_id,
        )
    )
    db.commit()


def test_update_file_analysis_rejects_archived_session() -> None:
    db = make_session()
    class_id = uuid.uuid4()
    active = _file(db, class_id)
    _attach_session(db, class_id, active.id, TeacherJudgeSessionStatus.archived)

    with pytest.raises(HTTPException) as exc:
        file_service.update_file_analysis(
            session=db,
            teaching_class_id=class_id,
            file_id=active.id,
            analysis=_analysis(),
        )
    assert _http_status(exc) == 409
    assert exc.value.detail == translate("session.archived_readonly", "zh-TW")
    db.refresh(active)
    assert active.analysis_revision == 1


def test_update_file_analysis_allows_active_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    active = _file(db, class_id)
    _attach_session(db, class_id, active.id, TeacherJudgeSessionStatus.active)
    monkeypatch.setattr(
        file_service, "load_class_machine_nodes", lambda session, class_id: []
    )
    monkeypatch.setattr(file_service, "analysis_write_issues", lambda *args: [])

    updated = file_service.update_file_analysis(
        session=db,
        teaching_class_id=class_id,
        file_id=active.id,
        analysis=_analysis(),
    )
    assert updated.analysis_revision == 2


def test_update_file_analysis_validation_messages_are_localized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    active = _file(db, class_id)
    monkeypatch.setattr(
        file_service,
        "load_class_machine_nodes",
        lambda session, teaching_class_id: [SimpleNamespace(node_key="web")],
    )
    set_request_context(RequestContext(language="en"))
    try:

        def message_for(*items: dict[str, Any]) -> str:
            with pytest.raises(HTTPException) as exc:
                file_service.update_file_analysis(
                    session=db,
                    teaching_class_id=class_id,
                    file_id=active.id,
                    analysis=_analysis(*items),
                )
            return exc.value.detail["message"]

        unknown = message_for(
            {"id": "a", "title": "A", "detectable": "auto", "target_node_key": "ghost"}
        )
        assert unknown == translate("file.target_node_not_in_class", "en")
        assert "target_node_key" not in unknown

        missing = message_for({"id": "b", "title": "B", "detectable": "auto"})
        assert missing == translate("file.target_node_required", "en")

        monkeypatch.setattr(
            file_service, "rubric_item_machine_issues", lambda item: ["bad peer"]
        )
        machine = message_for({"title": "Untitled", "detectable": "manual", "id": ""})
        assert machine == translate("file.machine_contract_invalid", "en")
        assert "peer token" not in machine

        monkeypatch.setattr(file_service, "rubric_item_machine_issues", lambda item: [])
        monkeypatch.setattr(
            file_service, "analysis_write_issues", lambda *args: ["bad step"]
        )
        contract = message_for({"id": "c", "title": "C", "detectable": "manual"})
        assert contract == translate("file.check_plan_contract_invalid", "en")
        assert "Collector" not in contract and "Assertion" not in contract
    finally:
        set_request_context(RequestContext())

    for lang in ("en", "ja"):
        for key in (
            "file.target_node_not_in_class",
            "file.target_node_required",
            "file.machine_contract_invalid",
            "file.check_plan_contract_invalid",
        ):
            assert translate(key, lang) != key


def test_copy_filename_truncates_long_stem() -> None:
    fake = SimpleNamespace(exec=lambda statement: SimpleNamespace(all=lambda: []))
    candidate = file_service._copy_filename(
        session=fake,  # type: ignore[arg-type]
        teaching_class_id=uuid.uuid4(),
        original_filename="a" * 251 + ".pdf",
    )
    assert len(candidate) <= 255
    assert candidate.endswith(" (2).pdf")


def test_clone_file_asset_truncates_long_display_name() -> None:
    db = make_session()
    class_id = uuid.uuid4()
    source = _file(
        db,
        class_id,
        filename=None,
        source_type="created",
        display_name="名" * 255,
    )
    clone = file_service.clone_file_asset(
        session=db, source=source, teaching_class_id=class_id, created_by=None
    )
    assert len(clone.display_name) == 255
    assert clone.display_name.endswith("（副本）")


def test_clone_uploaded_file_truncates_long_filename(data_root: Path) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    long_name = "a" * 251 + ".pdf"
    source = _file(db, class_id, filename=long_name)
    file_service._stored_path(source.id, long_name).write_bytes(b"pdf")
    clone = file_service.clone_file_asset(
        session=db, source=source, teaching_class_id=class_id, created_by=None
    )
    assert clone.original_filename is not None
    assert len(clone.original_filename) <= 255
    assert clone.original_filename.endswith(".pdf")


def test_stage_file_delete_restores_file_when_db_step_fails(data_root: Path) -> None:
    db = make_session()
    class_id = uuid.uuid4()
    file = _file(db, class_id)
    stored = file_service._stored_path(file.id, "rubric.pdf")
    stored.write_bytes(b"pdf")

    def failing_exec(statement: object) -> object:
        raise RuntimeError("db down")

    fake_session = SimpleNamespace(exec=failing_exec, delete=lambda item: None)
    with pytest.raises(RuntimeError, match="db down"):
        file_service.stage_file_delete(session=fake_session, file=file)  # type: ignore[arg-type]
    assert stored.read_bytes() == b"pdf"
    assert not file_service._deleted_path(file.id, "rubric.pdf").exists()
