"""Split from tests/test_teacher_judge_script_artifacts.py: script runs (snapshot/execute/save)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlmodel import Session

from app import models
from app.ai.teacher_judge import (
    script_executor_service,
    script_run_service,
    target_ip_resolver,
)
from app.ai.teacher_judge.script_policy import (
    validate_managed_script_output,
)
from app.models.teacher_judge_script_artifact import TeacherJudgeScriptStatus
from app.models.teacher_judge_script_run import (
    TeacherJudgeScriptRunStatus,
    TeacherJudgeScriptRunTargetScope,
)
from app.repositories import resource as resource_repo
from tests.ai.teacher_judge.helpers import (
    activate_script,
    make_session,
)

SAFE_SCRIPT = """
import json
import platform
from datetime import datetime, timezone

print(json.dumps({
    "schema_version": "teacher_judge_result.v1",
    "metadata": {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(),
    },
    "summary": "ok",
    "checks": [],
    "errors": [],
}, ensure_ascii=False))
""".strip()


def _resource(*, vmid: int, user_id: uuid.UUID) -> models.Resource:
    return models.Resource(
        vmid=vmid,
        user_id=user_id,
        environment_type="linux",
        ssh_private_key_encrypted="encrypted-key",
        created_at=datetime.now(timezone.utc),
    )


def _add_resource(
    session: Session, *, vmid: int, user_id: uuid.UUID, ip: str | None = "10.0.0.10"
) -> models.Resource:
    """Add a resource, plus its cached IP row when the test expects a cache hit."""
    resource = _resource(vmid=vmid, user_id=user_id)
    session.add(resource)
    if ip is not None:
        session.add(
            models.ResourceNetwork(
                resource_vmid=vmid,
                ip_address=ip,
                source="proxmox",
                cached_at=datetime.now(timezone.utc),
            )
        )
    return resource


def _valid_result_json() -> str:
    return json.dumps(
        {
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": "linux",
            },
            "summary": "ok",
            "checks": [
                {
                    "id": "runtime.python",
                    "title": "Python runtime",
                    "status": "pass",
                    "evidence": "python3 exists",
                    "raw": "Python 3.11",
                }
            ],
            "errors": [],
        }
    )


def test_create_script_run_snapshots_only_running_class_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = make_session()
    teaching_class_id = uuid.uuid4()
    user_id = uuid.uuid4()
    artifact = models.TeacherJudgeScriptArtifact(
        teaching_class_id=teaching_class_id,
        name="rubric.pdf",
        template_key="linux",
        rubric_snapshot_json={},
        script_content=SAFE_SCRIPT,
        status=TeacherJudgeScriptStatus.approved,
        policy_check_result_json={"approved": True},
        ai_review_result_json={"approved": True},
    )
    _add_resource(session, vmid=101, user_id=user_id)
    activate_script(session, artifact)
    session.commit()
    session.refresh(artifact)

    monkeypatch.setattr(
        script_run_service,
        "_class_member_by_vmid",
        lambda *, session, teaching_class_id: {
            101: {
                "user_id": str(user_id),
                "email": "student@example.com",
                "full_name": "Student",
            }
        },
    )
    monkeypatch.setattr(
        script_run_service,
        "_running_resources_by_vmid",
        lambda: {
            101: {"vmid": 101, "type": "lxc", "status": "running", "node": "pve1"}
        },
    )

    run = script_run_service.create_script_run(
        session=session,
        teaching_class_id=teaching_class_id,
        artifact_id=artifact.id,
        target_scope=TeacherJudgeScriptRunTargetScope.manual,
        target_vmids=[101],
        started_by=user_id,
    )

    assert run.status == "pending"
    assert run.started_by == str(user_id)
    assert run.target_snapshot_json["targets"][0]["name"] == "101"
    assert run.target_snapshot_json["targets"][0]["resource_type"] == "lxc"
    assert run.target_snapshot_json["targets"][0]["proxmox_node"] == "pve1"
    assert run.target_snapshot_json["targets"][0]["user"]["full_name"] == "Student"
    assert run.progress_json["targets"][0]["status"] == "queued"
    assert run.progress_json["targets"][0]["user"]["email"] == "student@example.com"


def test_create_script_run_falls_back_to_live_ip_when_cache_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = make_session()
    teaching_class_id = uuid.uuid4()
    user_id = uuid.uuid4()
    artifact = models.TeacherJudgeScriptArtifact(
        teaching_class_id=teaching_class_id,
        name="rubric.pdf",
        template_key="linux",
        rubric_snapshot_json={},
        script_content=SAFE_SCRIPT,
        status=TeacherJudgeScriptStatus.approved,
        policy_check_result_json={"approved": True},
        ai_review_result_json={"approved": True},
    )
    _add_resource(session, vmid=131, user_id=user_id, ip=None)
    activate_script(session, artifact)
    session.commit()
    session.refresh(artifact)

    monkeypatch.setattr(
        script_run_service,
        "_class_member_by_vmid",
        lambda *, session, teaching_class_id: {
            131: {
                "user_id": str(user_id),
                "email": "student@example.com",
                "full_name": "Student",
            }
        },
    )
    monkeypatch.setattr(
        script_run_service,
        "_running_resources_by_vmid",
        lambda: {131: {"vmid": 131, "type": "lxc", "status": "running", "node": "pve"}},
    )
    monkeypatch.setattr(
        target_ip_resolver.proxmox_ops,
        "get_ip_address",
        lambda node, vmid, resource_type: "10.0.0.131",
    )

    run = script_run_service.create_script_run(
        session=session,
        teaching_class_id=teaching_class_id,
        artifact_id=artifact.id,
        target_scope=TeacherJudgeScriptRunTargetScope.manual,
        target_vmids=[131],
        started_by=user_id,
    )

    assert run.target_snapshot_json["targets"][0]["ip_address"] == "10.0.0.131"
    assert (
        resource_repo.get_cached_ip_address(session=session, vmid=131) == "10.0.0.131"
    )


def test_create_script_run_records_stopped_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = make_session()
    teaching_class_id = uuid.uuid4()
    user_id = uuid.uuid4()
    artifact = models.TeacherJudgeScriptArtifact(
        teaching_class_id=teaching_class_id,
        name="rubric.pdf",
        template_key="linux",
        rubric_snapshot_json={},
        script_content=SAFE_SCRIPT,
        status=TeacherJudgeScriptStatus.approved,
        policy_check_result_json={"approved": True},
        ai_review_result_json={"approved": True},
    )
    _add_resource(session, vmid=101, user_id=user_id)
    activate_script(session, artifact)
    session.commit()
    session.refresh(artifact)

    monkeypatch.setattr(
        script_run_service,
        "_class_member_by_vmid",
        lambda *, session, teaching_class_id: {
            101: {"user_id": str(user_id), "email": "s@example.com", "full_name": None}
        },
    )
    monkeypatch.setattr(
        script_run_service,
        "_running_resources_by_vmid",
        lambda: {101: {"vmid": 101, "type": "qemu", "status": "stopped", "node": "pve1"}},
    )
    monkeypatch.setattr(
        script_executor_service.proxmox_ops, "get_status", lambda *args: {"status": "stopped"},
    )

    run = script_run_service.create_script_run(
        session=session,
        teaching_class_id=teaching_class_id,
        artifact_id=artifact.id,
        target_scope=TeacherJudgeScriptRunTargetScope.manual,
        target_vmids=[101],
        started_by=None,
    )
    assert run.target_snapshot_json["targets"] == []
    target = run.target_results_json["targets"][0]
    assert target["reason_code"] == "vm_powered_off"
    assert target["status"] == "failed"
    assert target["parsed_result"] is None
    assert run.progress_json["done"] == 1


def test_create_script_run_rejects_target_without_ssh_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = make_session()
    teaching_class_id = uuid.uuid4()
    user_id = uuid.uuid4()
    artifact = models.TeacherJudgeScriptArtifact(
        teaching_class_id=teaching_class_id,
        name="rubric.pdf",
        template_key="linux",
        rubric_snapshot_json={},
        script_content=SAFE_SCRIPT,
        status=TeacherJudgeScriptStatus.approved,
        policy_check_result_json={"approved": True},
        ai_review_result_json={"approved": True},
    )
    resource = _add_resource(session, vmid=101, user_id=user_id)
    resource.ssh_private_key_encrypted = None
    activate_script(session, artifact)
    session.commit()
    session.refresh(artifact)

    monkeypatch.setattr(
        script_run_service,
        "_class_member_by_vmid",
        lambda *, session, teaching_class_id: {
            101: {"user_id": str(user_id), "email": "s@example.com", "full_name": None}
        },
    )
    monkeypatch.setattr(
        script_run_service,
        "_running_resources_by_vmid",
        lambda: {101: {"vmid": 101, "type": "qemu", "status": "running"}},
    )

    with pytest.raises(HTTPException) as exc_info:
        script_run_service.create_script_run(
            session=session,
            teaching_class_id=teaching_class_id,
            artifact_id=artifact.id,
            target_scope=TeacherJudgeScriptRunTargetScope.manual,
            target_vmids=[101],
            started_by=None,
        )

    assert exc_info.value.status_code == 400
    assert "SSH" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_execute_script_run_saves_valid_target_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = make_session()
    teaching_class_id = uuid.uuid4()
    user_id = uuid.uuid4()
    artifact = models.TeacherJudgeScriptArtifact(
        teaching_class_id=teaching_class_id,
        name="rubric.pdf",
        template_key="linux",
        rubric_snapshot_json={},
        script_content=SAFE_SCRIPT,
        status=TeacherJudgeScriptStatus.approved,
        policy_check_result_json={"approved": True},
        ai_review_result_json={"approved": True},
    )
    _add_resource(session, vmid=101, user_id=user_id)
    activate_script(session, artifact)
    session.commit()
    session.refresh(artifact)

    monkeypatch.setattr(script_executor_service, "engine", session.get_bind())
    monkeypatch.setattr(script_executor_service, "decrypt_value", lambda _value: "KEY")
    monkeypatch.setattr(
        script_run_service,
        "_class_member_by_vmid",
        lambda *, session, teaching_class_id: {
            101: {"user_id": str(user_id), "email": "s@example.com", "full_name": "S"}
        },
    )
    monkeypatch.setattr(
        script_run_service,
        "_running_resources_by_vmid",
        lambda: {
            101: {"vmid": 101, "type": "lxc", "status": "running", "node": "pve1"}
        },
    )
    monkeypatch.setattr(
        script_executor_service,
        "_live_running_by_vmid",
        lambda: {
            101: {"vmid": 101, "type": "lxc", "status": "running", "node": "pve1"}
        },
    )
    monkeypatch.setattr(
        script_executor_service,
        "_execute_target_script",
        lambda *, target, script_content: script_executor_service.RemoteScriptResult(
            exit_code=0,
            result_json_text=_valid_result_json(),
            stderr_text="",
        ),
    )
    run = script_run_service.create_script_run(
        session=session,
        teaching_class_id=teaching_class_id,
        artifact_id=artifact.id,
        target_scope=TeacherJudgeScriptRunTargetScope.manual,
        target_vmids=[101],
        started_by=user_id,
    )

    await script_executor_service.execute_script_run(uuid.UUID(run.id))

    session.expire_all()
    stored_run = session.get(models.TeacherJudgeScriptRun, uuid.UUID(run.id))
    assert stored_run is not None
    assert stored_run.status.value == "completed"
    assert stored_run.progress_json["stage"] == "completed"
    assert stored_run.result_summary_json["valid_json"] == 1
    assert stored_run.results_document["schema_version"] == "teacher_judge_run_results.v2"
    assert stored_run.results_document["targets"][0]["status"] == "completed"
    assert stored_run.results_document["targets"][0]["reason_code"] == "success"
    assert stored_run.results_document["targets"][0]["proxmox_node"] == "pve1"
    assert stored_run.results_document["targets"][0]["resource_type"] == "lxc"
    assert stored_run.results_document["targets"][0]["user"]["full_name"] == "S"
    assert stored_run.results_document["targets"][0]["validation"]["valid"] is True
    assert (
        stored_run.results_document["targets"][0]["parsed_result"]["schema_version"]
        == "teacher_judge_result.v1"
    )
    check = stored_run.results_document["targets"][0]["parsed_result"]["checks"][0]
    assert check["title"] == "Python runtime"
    assert check["status"] == "pass"
    assert check["raw"] == "Python 3.11"
    assert "ai_judgement" not in stored_run.results_document["targets"][0]


@pytest.mark.asyncio
async def test_execute_script_run_preserves_targets_when_final_save_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = make_session()
    teaching_class_id = uuid.uuid4()
    user_id = uuid.uuid4()
    artifact = models.TeacherJudgeScriptArtifact(
        teaching_class_id=teaching_class_id,
        name="rubric.pdf",
        template_key="linux",
        rubric_snapshot_json={},
        script_content=SAFE_SCRIPT,
        status=TeacherJudgeScriptStatus.approved,
        policy_check_result_json={"approved": True},
        ai_review_result_json={"approved": True},
    )
    _add_resource(session, vmid=101, user_id=user_id)
    activate_script(session, artifact)
    session.commit()
    session.refresh(artifact)

    monkeypatch.setattr(script_executor_service, "engine", session.get_bind())
    monkeypatch.setattr(script_executor_service, "decrypt_value", lambda _value: "KEY")
    monkeypatch.setattr(
        script_run_service,
        "_class_member_by_vmid",
        lambda *, session, teaching_class_id: {
            101: {"user_id": str(user_id), "email": "s@example.com", "full_name": "S"}
        },
    )
    monkeypatch.setattr(
        script_run_service,
        "_running_resources_by_vmid",
        lambda: {
            101: {"vmid": 101, "type": "lxc", "status": "running", "node": "pve1"}
        },
    )
    monkeypatch.setattr(
        script_executor_service,
        "_live_running_by_vmid",
        lambda: {
            101: {"vmid": 101, "type": "lxc", "status": "running", "node": "pve1"}
        },
    )
    monkeypatch.setattr(
        script_executor_service,
        "_execute_target_script",
        lambda *, target, script_content: script_executor_service.RemoteScriptResult(
            exit_code=0,
            result_json_text=_valid_result_json(),
            stderr_text="",
        ),
    )

    monkeypatch.setattr(
        script_executor_service,
        "_save_results",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("save unavailable")),
    )

    run = script_run_service.create_script_run(
        session=session,
        teaching_class_id=teaching_class_id,
        artifact_id=artifact.id,
        target_scope=TeacherJudgeScriptRunTargetScope.manual,
        target_vmids=[101],
        started_by=user_id,
    )

    await script_executor_service.execute_script_run(uuid.UUID(run.id))

    session.expire_all()
    stored_run = session.get(models.TeacherJudgeScriptRun, uuid.UUID(run.id))
    assert stored_run is not None
    assert stored_run.status.value == "failed"
    assert stored_run.result_summary_json["executor_error"] == "save unavailable"
    assert stored_run.target_results_json == {}
    targets = stored_run.results_document["targets"]
    assert len(targets) == 1
    assert targets[0]["status"] == "completed"
    assert targets[0]["parsed_result"]["schema_version"] == "teacher_judge_result.v1"


def test_executor_runtime_target_falls_back_to_live_ip_when_cache_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = make_session()
    user_id = uuid.uuid4()
    _add_resource(session, vmid=131, user_id=user_id, ip=None)
    session.commit()

    run = models.TeacherJudgeScriptRun(
        artifact_id=uuid.uuid4(),
        target_scope=TeacherJudgeScriptRunTargetScope.manual,
        status=TeacherJudgeScriptRunStatus.running,
    )
    monkeypatch.setattr(script_executor_service, "decrypt_value", lambda _value: "KEY")
    monkeypatch.setattr(
        target_ip_resolver.proxmox_ops,
        "get_ip_address",
        lambda node, vmid, resource_type: "10.0.0.131",
    )

    target = script_executor_service._resolve_runtime_target(
        session=session,
        run=run,
        target={"vmid": 131, "user_id": str(user_id), "name": "131"},
        live_by_vmid={
            131: {"vmid": 131, "type": "lxc", "status": "running", "node": "pve"}
        },
    )

    assert target["host"] == "10.0.0.131"
    assert target["private_key_pem"] == "KEY"
    assert (
        resource_repo.get_cached_ip_address(session=session, vmid=131) == "10.0.0.131"
    )


@pytest.mark.asyncio
async def test_execute_script_run_saves_invalid_json_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = make_session()
    teaching_class_id = uuid.uuid4()
    user_id = uuid.uuid4()
    artifact = models.TeacherJudgeScriptArtifact(
        teaching_class_id=teaching_class_id,
        name="rubric.pdf",
        template_key="linux",
        rubric_snapshot_json={},
        script_content=SAFE_SCRIPT,
        status=TeacherJudgeScriptStatus.approved,
        policy_check_result_json={"approved": True},
        ai_review_result_json={"approved": True},
    )
    _add_resource(session, vmid=101, user_id=user_id)
    activate_script(session, artifact)
    session.commit()
    session.refresh(artifact)

    monkeypatch.setattr(script_executor_service, "engine", session.get_bind())
    monkeypatch.setattr(script_executor_service, "decrypt_value", lambda _value: "KEY")
    monkeypatch.setattr(
        script_run_service,
        "_class_member_by_vmid",
        lambda *, session, teaching_class_id: {
            101: {"user_id": str(user_id), "email": "s@example.com", "full_name": "S"}
        },
    )
    monkeypatch.setattr(
        script_run_service,
        "_running_resources_by_vmid",
        lambda: {
            101: {"vmid": 101, "type": "lxc", "status": "running", "node": "pve1"}
        },
    )
    monkeypatch.setattr(
        script_executor_service,
        "_live_running_by_vmid",
        lambda: {
            101: {"vmid": 101, "type": "lxc", "status": "running", "node": "pve1"}
        },
    )
    monkeypatch.setattr(
        script_executor_service,
        "_execute_target_script",
        lambda *, target, script_content: script_executor_service.RemoteScriptResult(
            exit_code=0,
            result_json_text="{not-json",
            stderr_text="",
        ),
    )

    run = script_run_service.create_script_run(
        session=session,
        teaching_class_id=teaching_class_id,
        artifact_id=artifact.id,
        target_scope=TeacherJudgeScriptRunTargetScope.manual,
        target_vmids=[101],
        started_by=user_id,
    )

    await script_executor_service.execute_script_run(uuid.UUID(run.id))

    session.expire_all()
    stored_run = session.get(models.TeacherJudgeScriptRun, uuid.UUID(run.id))
    assert stored_run is not None
    result = stored_run.results_document["targets"][0]
    assert stored_run.status.value == "completed"
    assert stored_run.result_summary_json["invalid_json"] == 1
    assert stored_run.results_document["schema_version"] == "teacher_judge_run_results.v2"
    assert result["status"] == "failed"
    assert result["reason_code"] == "invalid_json"
    assert result["proxmox_node"] == "pve1"
    assert result["user"]["email"] == "s@example.com"
    assert result["validation"]["valid"] is False


@pytest.mark.asyncio
async def test_execute_script_run_records_executor_level_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = make_session()
    teaching_class_id = uuid.uuid4()
    user_id = uuid.uuid4()
    artifact = models.TeacherJudgeScriptArtifact(
        teaching_class_id=teaching_class_id,
        name="rubric.pdf",
        template_key="linux",
        rubric_snapshot_json={},
        script_content=SAFE_SCRIPT,
        status=TeacherJudgeScriptStatus.approved,
        policy_check_result_json={"approved": True},
        ai_review_result_json={"approved": True},
    )
    _add_resource(session, vmid=101, user_id=user_id)
    activate_script(session, artifact)
    session.commit()
    session.refresh(artifact)

    monkeypatch.setattr(script_executor_service, "engine", session.get_bind())
    monkeypatch.setattr(
        script_run_service,
        "_class_member_by_vmid",
        lambda *, session, teaching_class_id: {
            101: {"user_id": str(user_id), "email": "s@example.com", "full_name": "S"}
        },
    )
    monkeypatch.setattr(
        script_run_service,
        "_running_resources_by_vmid",
        lambda: {
            101: {"vmid": 101, "type": "lxc", "status": "running", "node": "pve1"}
        },
    )

    def raise_live_lookup_error() -> dict[int, dict[str, object]]:
        raise RuntimeError("proxmox unavailable")

    monkeypatch.setattr(
        script_executor_service,
        "_live_running_by_vmid",
        raise_live_lookup_error,
    )

    run = script_run_service.create_script_run(
        session=session,
        teaching_class_id=teaching_class_id,
        artifact_id=artifact.id,
        target_scope=TeacherJudgeScriptRunTargetScope.manual,
        target_vmids=[101],
        started_by=user_id,
    )

    await script_executor_service.execute_script_run(uuid.UUID(run.id))

    session.expire_all()
    stored_run = session.get(models.TeacherJudgeScriptRun, uuid.UUID(run.id))
    assert stored_run is not None
    assert stored_run.status.value == "failed"
    assert stored_run.progress_json["stage"] == "failed"
    assert stored_run.result_summary_json["executor_error"] == "proxmox unavailable"


def test_execute_target_script_uploads_runs_and_collects_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        script_executor_service.proxmox_ops, "get_status", lambda *args: {"status": "running"},
    )
    class FakeRemoteFile:
        def __init__(self, files: dict[str, bytes], path: str, mode: str) -> None:
            self.files = files
            self.path = path
            self.mode = mode

        def __enter__(self) -> FakeRemoteFile:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def write(self, data: bytes) -> None:
            self.files[self.path] = data

        def read(self, size: int = -1) -> bytes:
            data = self.files[self.path]
            return data if size < 0 else data[:size]

    class FakeChannel:
        def settimeout(self, _timeout: float) -> None:
            return None

    class FakeSFTP:
        def __init__(self) -> None:
            self.files: dict[str, bytes] = {}
            self.closed = False

        def get_channel(self) -> FakeChannel:
            return FakeChannel()

        def file(self, path: str, mode: str) -> FakeRemoteFile:
            return FakeRemoteFile(self.files, path, mode)

        def close(self) -> None:
            self.closed = True

    class FakeClient:
        def __init__(self) -> None:
            self.sftp = FakeSFTP()
            self.closed = False

        def open_sftp(self) -> FakeSFTP:
            return self.sftp

        def close(self) -> None:
            self.closed = True

    fake_client = FakeClient()
    commands: list[str] = []
    remote_dir = "/tmp/campus-cloud-judge/run-1/101"

    monkeypatch.setattr(
        script_executor_service,
        "create_key_client",
        lambda *args, **kwargs: fake_client,
    )

    def fake_exec_command(client, command, *, timeout, max_output_bytes):
        commands.append(command)
        if "python3 script.py" in command:
            client.sftp.files[f"{remote_dir}/result.json"] = (
                _valid_result_json().encode()
            )
            client.sftp.files[f"{remote_dir}/stderr.log"] = b""
        return 0, "", ""

    monkeypatch.setattr(script_executor_service, "exec_command", fake_exec_command)

    result = script_executor_service._execute_target_script(
        target={
            "vmid": 101,
            "host": "10.0.0.10",
            "ssh_user": "root",
            "private_key_pem": "KEY",
            "run_id": "run-1",
            "proxmox_node": "pve1",
            "resource_type": "qemu",
        },
        script_content=SAFE_SCRIPT,
    )

    cleanup_command = (
        "rm -f -- /tmp/campus-cloud-judge/run-1/101/script.py "
        "/tmp/campus-cloud-judge/run-1/101/runtime_context.json "
        "/tmp/campus-cloud-judge/run-1/101/result.json "
        "/tmp/campus-cloud-judge/run-1/101/stderr.log && "
        "rmdir -- /tmp/campus-cloud-judge/run-1/101 2>/dev/null && "
        "rmdir -- /tmp/campus-cloud-judge/run-1 2>/dev/null || true"
    )
    run_command = (
        "cd /tmp/campus-cloud-judge/run-1/101 && "
        "if command -v timeout >/dev/null 2>&1; "
        "then timeout -k 5 60 python3 script.py; "
        "else echo 'timeout command unavailable' >&2; exit 125; "
        "fi > result.json 2> stderr.log"
    )
    assert commands == [
        "mkdir -p /tmp/campus-cloud-judge/run-1/101",
        run_command,
        cleanup_command,
    ]
    assert fake_client.sftp.files[f"{remote_dir}/script.py"] == SAFE_SCRIPT.encode()
    runtime_context = json.loads(
        fake_client.sftp.files[f"{remote_dir}/runtime_context.json"]
    )
    assert runtime_context == {
        "schema_version": "teacher_judge_runtime_context.v1",
        "executor": {"node_key": None},
        "peers": {},
    }
    assert result.exit_code == 0
    assert validate_managed_script_output(result.result_json_text)["valid"] is True
    assert fake_client.sftp.closed is True
    assert fake_client.closed is True


def _unit_target() -> dict[str, object]:
    return {
        "vmid": 101,
        "run_id": "run-1",
        "proxmox_node": "pve1",
        "resource_type": "lxc",
        "user": {"id": "u1", "email": "s@example.com", "full_name": "S"},
    }


def test_target_result_accepts_dict_raw_and_stores_text() -> None:
    """腳本把 checks[].raw 輸出成 {} 時不應判定失敗，存下來的 raw 也要是字串。"""
    result_json = json.dumps(
        {
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "checks": [
                {
                    "id": "nginx",
                    "title": "Nginx running",
                    "status": "pass",
                    "evidence": {"active": True},
                    "raw": {},
                }
            ],
            "errors": [],
        }
    )

    result = script_executor_service._target_result(
        _unit_target(),
        script_executor_service.RemoteScriptResult(
            exit_code=0, result_json_text=result_json, stderr_text=""
        ),
    )

    assert result["status"] == "completed"
    assert result["validation"]["valid"] is True
    check = result["parsed_result"]["checks"][0]
    assert check["raw"] == "{}"
    assert check["evidence"] == '{"active": true}'


def test_target_result_logs_invalid_output_detail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """輸出不合契約時，完整 pydantic 錯誤進 log 與老師端 validation.error。"""
    result_json = json.dumps(
        {
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "checks": [{"id": "x", "title": "X", "status": "bogus"}],
            "errors": [],
        }
    )

    with caplog.at_level("WARNING", logger=script_executor_service.logger.name):
        result = script_executor_service._target_result(
            _unit_target(),
            script_executor_service.RemoteScriptResult(
                exit_code=0, result_json_text=result_json, stderr_text=""
            ),
        )

    assert result["status"] == "failed"
    assert result["reason_code"] == "invalid_json"
    assert "ManagedScriptResult" in result["validation"]["error"]
    assert result["parsed_result"] is None
    assert "ManagedScriptResult" in caplog.text
