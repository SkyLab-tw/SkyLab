"""範本政策（密碼/GPU/磁碟鎖定）與附件檔案的單元測試。

mock PVE operations 與 repo，無 DB / Redis：
- request_clone：密碼政策、requires_gpu 強制、GPU 節點相容、payload 只放密碼雜湊
- _reconfigure_qemu：login_password=None 時不得帶 cipassword
- create/update template：LXC 不可設 requires_gpu
- template_files：附件的實體檔案生命週期
- add_attachment：副檔名 / 大小 / 數量上限
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.security import decrypt_value
from app.exceptions import BadRequestError, ConflictError
from app.models import VMTemplate, VMTemplateStatus, VMTemplateVisibility
from app.schemas.template import (
    TemplateCloneRequest,
    VMTemplateCreate,
    VMTemplateUpdate,
)
from app.services.proxmox import provisioning_service
from app.services.template import clone_service, template_files, template_service
from tests.utils.login_password import hash_matches


def make_user(role: str) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), role=role, is_superuser=False)


def make_template(**overrides: Any) -> VMTemplate:
    defaults: dict[str, Any] = dict(
        id=uuid.uuid4(),
        pve_vmid=9001,
        name="lab-vm",
        owner_id=None,
        node="pve1",
        resource_type="qemu",
        status=VMTemplateStatus.ready,
    )
    defaults.update(overrides)
    return VMTemplate(**defaults)


@pytest.fixture
def clone_target(monkeypatch: pytest.MonkeyPatch) -> VMTemplate:
    template = make_template()
    monkeypatch.setattr(
        template_service, "get_or_404", lambda session, template_id: template
    )
    monkeypatch.setattr(
        template_service, "require_view", lambda session, user, template: None
    )
    # 配額執法在 test_template_system 有專屬測試；這裡只驗政策與 payload。
    monkeypatch.setattr(
        template_service, "resolve_effective_spec", lambda template: (2, 2048, 20)
    )
    monkeypatch.setattr(
        clone_service.quota_service,
        "check_quota",
        lambda session, user_id, **deltas: None,
    )
    return template


# ---------------------------------------------------------------------------
# request_clone：政策驗證
# ---------------------------------------------------------------------------


async def test_request_clone_rejects_custom_password_when_locked(
    clone_target: VMTemplate,
) -> None:
    clone_target.password_settable = False

    with pytest.raises(BadRequestError, match="無法由平台設定"):
        await clone_service.request_clone(
            session=None,  # type: ignore[arg-type]
            user=make_user("teacher"),
            template_id=clone_target.id,
            data=TemplateCloneRequest(count=1, login_password="Secret123"),
        )


async def test_request_clone_requires_gpu_selection(
    clone_target: VMTemplate,
) -> None:
    clone_target.requires_gpu = True

    with pytest.raises(BadRequestError, match="需要 GPU"):
        await clone_service.request_clone(
            session=None,  # type: ignore[arg-type]
            user=make_user("teacher"),
            template_id=clone_target.id,
            data=TemplateCloneRequest(count=1),
        )


async def test_request_clone_rejects_gpu_on_lxc_template(
    clone_target: VMTemplate,
) -> None:
    clone_target.resource_type = "lxc"

    with pytest.raises(BadRequestError, match="LXC"):
        await clone_service.request_clone(
            session=None,  # type: ignore[arg-type]
            user=make_user("teacher"),
            template_id=clone_target.id,
            data=TemplateCloneRequest(count=1, gpu_mapping_id="h200"),
        )


async def test_request_clone_rejects_gpu_not_on_template_node(
    clone_target: VMTemplate, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone_target.requires_gpu = True
    monkeypatch.setattr(
        provisioning_service, "_gpu_mapping_nodes", lambda mapping_id, node=None: {"pve2"}
    )

    with pytest.raises(BadRequestError, match="不在範本所在節點"):
        await clone_service.request_clone(
            session=None,  # type: ignore[arg-type]
            user=make_user("teacher"),
            template_id=clone_target.id,
            data=TemplateCloneRequest(count=1, gpu_mapping_id="h200"),
        )


async def test_request_clone_uses_template_node_for_gpu_mapping(
    clone_target: VMTemplate, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone_target.requires_gpu = True
    calls: list[tuple[str, str | None]] = []

    def gpu_nodes(mapping_id: str, *, node: str | None = None) -> set[str]:
        calls.append((mapping_id, node))
        if node is None:
            raise AssertionError("node-blind clone mapping lookup")
        return {"pve1"} if node == "pve1" else {"pve2"}

    monkeypatch.setattr(provisioning_service, "_gpu_mapping_nodes", gpu_nodes)

    async def fake_enqueue(**kwargs: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(clone_service, "enqueue_task", fake_enqueue)

    await clone_service.request_clone(
        session=None,  # type: ignore[arg-type]
        user=make_user("teacher"),
        template_id=clone_target.id,
        data=TemplateCloneRequest(count=1, gpu_mapping_id="h200"),
    )

    assert calls == [("h200", "pve1")]


async def test_request_clone_payload_hashes_password_and_locks_disk(
    clone_target: VMTemplate, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone_target.requires_gpu = True
    monkeypatch.setattr(
        provisioning_service, "_gpu_mapping_nodes", lambda mapping_id, node=None: {"pve1"}
    )
    monkeypatch.setattr(
        provisioning_service, "template_is_windows", lambda template_id: False
    )
    payloads: list[dict[str, Any]] = []

    async def fake_enqueue(**kwargs: Any) -> Any:
        payloads.append(kwargs["payload"])
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(clone_service, "enqueue_task", fake_enqueue)

    await clone_service.request_clone(
        session=None,  # type: ignore[arg-type]
        user=make_user("teacher"),
        template_id=clone_target.id,
        data=TemplateCloneRequest(
            count=1,
            login_password="Secret123",
            gpu_mapping_id="h200",
            gpu_mdev_profile="nvidia-1028",
        ),
    )

    payload = payloads[0]
    # payload 會落 DB：自訂密碼只能是不可還原的雜湊；磁碟不得出現在 payload
    assert payload["login_password_enc"] is None
    assert hash_matches("Secret123", payload["login_password_hash"])
    assert "Secret123" not in str(payload)
    assert payload["allow_password_reset"] is True
    assert payload["gpu_mapping_id"] == "h200"
    assert payload["gpu_mdev_profile"] == "nvidia-1028"
    assert "disk" not in payload


async def test_request_clone_windows_payload_keeps_password_encrypted(
    clone_target: VMTemplate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cloudbase-init 只收明文：Windows 範本的自訂密碼加密暫存，不轉雜湊。"""
    monkeypatch.setattr(
        provisioning_service, "template_is_windows", lambda template_id: True
    )
    payloads: list[dict[str, Any]] = []

    async def fake_enqueue(**kwargs: Any) -> Any:
        payloads.append(kwargs["payload"])
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(clone_service, "enqueue_task", fake_enqueue)

    await clone_service.request_clone(
        session=None,  # type: ignore[arg-type]
        user=make_user("teacher"),
        template_id=clone_target.id,
        data=TemplateCloneRequest(count=1, login_password="Secret123"),
    )

    payload = payloads[0]
    assert payload["login_password_hash"] is None
    assert payload["login_password_enc"] != "Secret123"
    assert decrypt_value(payload["login_password_enc"]) == "Secret123"


async def test_request_clone_fails_when_windows_cannot_be_determined(
    clone_target: VMTemplate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """查不到範本是不是 Windows 就不能猜：猜錯會把雜湊字串當明文密碼寫進去。"""

    def _unreachable(template_id: int) -> bool:
        raise RuntimeError("PVE unreachable")

    monkeypatch.setattr(provisioning_service, "template_is_windows", _unreachable)

    with pytest.raises(RuntimeError, match="PVE unreachable"):
        await clone_service.request_clone(
            session=None,  # type: ignore[arg-type]
            user=make_user("teacher"),
            template_id=clone_target.id,
            data=TemplateCloneRequest(count=1, login_password="Secret123"),
        )


async def test_request_clone_unsettable_password_payload(
    clone_target: VMTemplate, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone_target.password_settable = False
    payloads: list[dict[str, Any]] = []

    async def fake_enqueue(**kwargs: Any) -> Any:
        payloads.append(kwargs["payload"])
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(clone_service, "enqueue_task", fake_enqueue)

    await clone_service.request_clone(
        session=None,  # type: ignore[arg-type]
        user=make_user("teacher"),
        template_id=clone_target.id,
        data=TemplateCloneRequest(count=1),
    )

    assert payloads[0]["allow_password_reset"] is False
    assert payloads[0]["login_password_enc"] is None
    assert payloads[0]["login_password_hash"] is None


# ---------------------------------------------------------------------------
# _reconfigure_qemu：密碼鎖定時不得帶 cipassword
# ---------------------------------------------------------------------------


def _reconfigure(monkeypatch: pytest.MonkeyPatch, password: str | None) -> dict:
    captured: dict[str, Any] = {}

    def fake_update_config(node: str, vmid: int, rtype: str, **params: Any) -> None:
        captured.update(params)

    monkeypatch.setattr(
        clone_service.proxmox_ops, "update_config", fake_update_config
    )
    # 改記憶體時要讀克隆機現況確認 balloon；這裡的母機沒有設 balloon
    monkeypatch.setattr(
        clone_service.proxmox_ops, "get_config", lambda *a, **kw: {}
    )
    monkeypatch.setattr(
        clone_service.proxmox_ops, "resize_disk", lambda *a, **kw: None
    )
    clone_service._reconfigure_qemu(
        node="pve1",
        vmid=200,
        hostname="stu-01",
        cores=2,
        memory=2048,
        disk=None,
        public_key="ssh-ed25519 AAAA test",
        login_password=password,
        net_cfg={
            "bridge_name": "vmbr1",
            "prefix_len": 24,
            "gateway": "10.0.0.1",
        },
        allocated_ip="10.0.0.50",
    )
    return captured


def test_reconfigure_qemu_omits_cipassword_when_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _reconfigure(monkeypatch, None)
    assert "cipassword" not in captured


def test_reconfigure_qemu_sets_custom_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _reconfigure(monkeypatch, "Custom1234")
    assert captured["cipassword"] == "Custom1234"


# ---------------------------------------------------------------------------
# create / update template：LXC 不可設 requires_gpu
# ---------------------------------------------------------------------------


async def test_create_template_rejects_requires_gpu_for_lxc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.authorizers as authorizers

    monkeypatch.setattr(authorizers, "require_template_manage", lambda user: None)
    monkeypatch.setattr(
        template_service.template_repo,
        "get_template_by_pve_vmid",
        lambda **kw: None,
    )
    # 來源機器不在資源回收桶裡（不是回收桶裡範本的母機，也沒有被刪掉的資源列）
    monkeypatch.setattr(
        template_service.template_repo, "is_pve_vmid_in_trash", lambda **kw: False
    )
    session = SimpleNamespace(
        get=lambda *_args, **_kwargs: None,
        exec=lambda *_args, **_kwargs: SimpleNamespace(first=lambda: None),
    )
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "find_resource",
        lambda vmid: {"vmid": vmid, "type": "lxc", "node": "pve1"},
    )

    with pytest.raises(BadRequestError, match="LXC"):
        await template_service.create_template(
            session=session,  # type: ignore[arg-type]
            user=make_user("teacher"),
            data=VMTemplateCreate(
                source_vmid=321, name="ct-tpl", requires_gpu=True
            ),
        )


def test_update_template_rejects_requires_gpu_for_lxc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template = make_template(resource_type="lxc")
    monkeypatch.setattr(
        template_service, "get_or_404", lambda session, template_id: template
    )
    monkeypatch.setattr(
        template_service, "_require_owner", lambda user, template: None
    )

    with pytest.raises(BadRequestError, match="LXC"):
        template_service.update_template(
            session=None,  # type: ignore[arg-type]
            user=make_user("teacher"),
            template_id=template.id,
            data=VMTemplateUpdate(requires_gpu=True),
        )


# ---------------------------------------------------------------------------
# template_files：實體檔案生命週期
# ---------------------------------------------------------------------------


@pytest.fixture
def attach_dir(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    # 不用 tmp_path：部分環境的 pytest basetemp 目錄有 ACL 問題
    base = Path(tempfile.mkdtemp(prefix="tpl-files-"))
    directory = base / "files"
    monkeypatch.setattr(template_files, "ATTACHMENT_DIR", directory)
    yield directory
    shutil.rmtree(base, ignore_errors=True)


def test_attachment_lifecycle_and_bulk_cleanup(attach_dir: Path) -> None:
    template_id = uuid.uuid4()
    attachment_id = uuid.uuid4()
    template_files.save_attachment(template_id, attachment_id, b"manual")

    assert template_files.attachment_path(template_id, attachment_id) is not None

    template_files.delete_all_for_template(template_id)
    assert template_files.attachment_path(template_id, attachment_id) is None
    assert not (attach_dir / str(template_id)).exists()


# ---------------------------------------------------------------------------
# add_attachment：驗證規則
# ---------------------------------------------------------------------------


@pytest.fixture
def owned_template(monkeypatch: pytest.MonkeyPatch) -> VMTemplate:
    template = make_template()
    monkeypatch.setattr(
        template_service, "get_or_404", lambda session, template_id: template
    )
    monkeypatch.setattr(
        template_service, "_require_owner", lambda user, template: None
    )
    return template


def test_add_attachment_rejects_disallowed_extension(
    owned_template: VMTemplate,
) -> None:
    with pytest.raises(BadRequestError, match="不支援的檔案類型"):
        template_service.add_attachment(
            session=None,  # type: ignore[arg-type]
            user=make_user("teacher"),
            template_id=owned_template.id,
            filename="malware.exe",
            content_type="application/octet-stream",
            data=b"MZ",
        )


def test_add_attachment_rejects_oversize(
    owned_template: VMTemplate, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(template_files, "ATTACHMENT_MAX_BYTES", 10)

    with pytest.raises(BadRequestError, match="50MB"):
        template_service.add_attachment(
            session=None,  # type: ignore[arg-type]
            user=make_user("teacher"),
            template_id=owned_template.id,
            filename="manual.pdf",
            content_type="application/pdf",
            data=b"x" * 11,
        )


def test_add_attachment_rejects_over_count_limit(
    owned_template: VMTemplate, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 上限要算回收桶裡的檔案，檢查走 _template_attachments(include_trashed=True)
    monkeypatch.setattr(
        template_service,
        "_template_attachments",
        lambda *args, **kw: [SimpleNamespace()]
        * template_files.ATTACHMENT_MAX_COUNT,
    )

    with pytest.raises(BadRequestError, match="上限"):
        template_service.add_attachment(
            session=None,  # type: ignore[arg-type]
            user=make_user("teacher"),
            template_id=owned_template.id,
            filename="manual.pdf",
            content_type="application/pdf",
            data=b"pdf",
        )
# ---------------------------------------------------------------------------
# 資源詳情頁：依 Resource.template_id 反查來源範本手冊
# ---------------------------------------------------------------------------


class _ManualSession:
    """session.get(Resource, vmid) 的最小替身。"""

    def __init__(self, resource: object) -> None:
        self._resource = resource

    def get(self, model: type, key: object) -> object:
        return self._resource


def test_manual_lookup_returns_empty_for_non_clone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _ManualSession(SimpleNamespace(template_id=None))
    template, attachments = template_service.get_manual_for_cloned_resource(
        session=session,  # type: ignore[arg-type]
        vmid=400,
    )
    assert template is None
    assert attachments == []

    session = _ManualSession(None)
    template, attachments = template_service.get_manual_for_cloned_resource(
        session=session,  # type: ignore[arg-type]
        vmid=400,
    )
    assert template is None


def test_manual_lookup_resolves_template_by_pve_vmid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = make_template(pve_vmid=9001)
    attachment = SimpleNamespace(id=uuid.uuid4(), filename="manual.pdf")
    monkeypatch.setattr(
        template_service.template_repo,
        "get_template_by_pve_vmid",
        lambda **kw: source if kw["pve_vmid"] == 9001 else None,
    )
    monkeypatch.setattr(
        template_service,
        "_template_attachments",
        lambda session, template_id: [attachment],
    )

    session = _ManualSession(SimpleNamespace(template_id=9001))
    template, attachments = template_service.get_manual_for_cloned_resource(
        session=session,  # type: ignore[arg-type]
        vmid=400,
    )
    assert template is source
    assert attachments == [attachment]


def test_manual_download_validates_attachment_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.exceptions import NotFoundError

    source = make_template(pve_vmid=9001)
    attachment = SimpleNamespace(id=uuid.uuid4(), filename="manual.pdf")
    monkeypatch.setattr(
        template_service,
        "get_manual_for_cloned_resource",
        lambda **kw: (source, [attachment]),
    )
    fake_path = Path("manual-on-disk.pdf")
    monkeypatch.setattr(
        template_service.template_files,
        "attachment_path",
        lambda template_id, attachment_id: fake_path,
    )

    path, found = template_service.get_manual_attachment_for_cloned_resource(
        session=None,  # type: ignore[arg-type]
        vmid=400,
        attachment_id=attachment.id,
    )
    assert path is fake_path
    assert found is attachment

    with pytest.raises(NotFoundError, match="找不到附件"):
        template_service.get_manual_attachment_for_cloned_resource(
            session=None,  # type: ignore[arg-type]
            vmid=400,
            attachment_id=uuid.uuid4(),
        )


# ---------------------------------------------------------------------------
# 學生申請表單的應用範本目錄（全部可見 + ready）
# ---------------------------------------------------------------------------


def _catalog_rows() -> list[VMTemplate]:
    return [
        make_template(
            pve_vmid=9001,
            name="n8n",
            resource_type="lxc",
            visibility=VMTemplateVisibility.global_,
        ),
        make_template(
            pve_vmid=9002,
            name="jupyter",
            resource_type="qemu",
            visibility=VMTemplateVisibility.global_,
            requires_gpu=True,
            default_cores=4,
            default_memory=8192,
            default_disk=60,
        ),
        make_template(pve_vmid=9003, name="gone", visibility=VMTemplateVisibility.global_),
    ]


def test_student_catalog_uses_pve_facts_and_skips_missing_templates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        template_service.template_repo,
        "list_student_catalog",
        lambda **kwargs: _catalog_rows(),
    )
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "get_vm_templates",
        lambda **_: [
            # 16 GiB disk, 2 GiB RAM
            {"vmid": 9001, "type": "lxc", "maxcpu": 2, "maxmem": 2147483648, "maxdisk": 17179869184},
            {"vmid": 9002, "type": "qemu", "maxcpu": 2, "maxmem": 2147483648, "maxdisk": 21474836480},
        ],
    )
    monkeypatch.setattr(
        "app.services.proxmox.provisioning_service.is_windows_template",
        lambda vmid: False,
    )

    catalog = template_service.list_student_catalog(session=None)  # type: ignore[arg-type]

    by_vmid = {item.pve_vmid: item for item in catalog}
    # PVE 上已經不存在的範本不能留在目錄裡，否則學生按下去才失敗
    assert set(by_vmid) == {9001, 9002}
    # 沒有設定預設值的容器範本，規格與磁碟下限來自 PVE 本身
    assert (by_vmid[9001].cores, by_vmid[9001].memory_mb, by_vmid[9001].disk_gb) == (
        2,
        2048,
        16,
    )
    # 教師設定過的預設值優先於 PVE 的實際大小
    assert (by_vmid[9002].cores, by_vmid[9002].memory_mb, by_vmid[9002].disk_gb) == (
        4,
        8192,
        60,
    )
    # 範本的 GPU 政策要跟著目錄走，表單才知道要顯示並強制選 GPU
    assert (by_vmid[9001].requires_gpu, by_vmid[9002].requires_gpu) == (False, True)


def test_lxc_templates_are_not_offered_as_vm_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.proxmox import provisioning_service

    monkeypatch.setattr(
        provisioning_service.proxmox_service,
        "get_vm_templates",
        lambda: [
            {"vmid": 9001, "type": "lxc", "name": "n8n", "node": "pve1"},
            {"vmid": 9002, "type": "qemu", "name": "ubuntu", "node": "pve1"},
        ],
    )
    monkeypatch.setattr(provisioning_service, "_template_ostype", lambda vm: "l26")

    assert [item.vmid for item in provisioning_service.get_vm_templates()] == [9002]


def test_vm_templates_without_name_from_offline_node_stay_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """節點離線時 PVE 只回 vmid/node/status=unknown，name 來自該節點的統計
    資料會缺席；缺 name 的範本不能讓整份清單拋 KeyError，退回 VMID 當名稱。"""
    from app.services.proxmox import provisioning_service

    monkeypatch.setattr(
        provisioning_service.proxmox_service,
        "get_vm_templates",
        lambda: [
            {"vmid": 9002, "type": "qemu", "name": "ubuntu", "node": "pve1"},
            {"vmid": 9003, "type": "qemu", "status": "unknown", "node": "pve3"},
        ],
    )
    monkeypatch.setattr(provisioning_service, "_template_ostype", lambda vm: "l26")

    templates = provisioning_service.get_vm_templates()

    assert [item.vmid for item in templates] == [9002, 9003]
    assert templates[1].name == "9003"


# ---------------------------------------------------------------------------
# 刪除保護：已被多機環境引用的母範本不得硬刪
# ---------------------------------------------------------------------------


def test_delete_template_refuses_while_an_environment_references_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template = make_template()
    monkeypatch.setattr(
        template_service, "get_or_404", lambda session, template_id: template
    )
    monkeypatch.setattr(
        template_service, "_require_owner", lambda user, template: None
    )
    monkeypatch.setattr(
        template_service, "_clone_children_vmids", lambda session, pve_vmid: []
    )
    monkeypatch.setattr(
        template_service, "_open_request_count", lambda session, pve_vmid: 0
    )
    monkeypatch.setattr(
        template_service, "_open_batch_job_count", lambda session, template_id: 0
    )
    monkeypatch.setattr(
        template_service,
        "_environments_referencing",
        lambda session, template_id: ["Linux 三層式", "資安攻防"],
    )

    with pytest.raises(ConflictError, match="Linux 三層式"):
        template_service.delete_template(
            session=None,  # type: ignore[arg-type]
            user=make_user("teacher"),
            template_id=template.id,
        )
    # 擋下來時沒有進資源回收桶
    assert template.trashed_at is None
