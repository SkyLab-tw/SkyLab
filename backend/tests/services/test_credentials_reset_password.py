"""重設登入密碼：QEMU 寫入 cipassword 後，執行中的 VM 自動重新開機套用。

自己指定的密碼只留雜湊；留空由系統產生的才加密存起來給擁有者看。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from app.core.security import decrypt_value
from app.exceptions import BadRequestError, ConflictError
from app.services.resource import credentials_service
from tests.utils.login_password import hash_matches


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    db_resource = SimpleNamespace(
        login_password_encrypted="stale-encrypted",
        login_password_pending_encrypted="stale-pending",
        login_password_hash="stale-hash",
        login_password_pending_hash="stale-pending-hash",
    )
    update_config = Mock()
    control = Mock()
    exec_lxc = Mock(return_value=(0, "", ""))
    monkeypatch.setattr(
        credentials_service.proxmox_service,
        "get_config",
        lambda *_a, **_kw: {"ide2": "local:vm-101-cloudinit"},
    )
    monkeypatch.setattr(
        credentials_service, "_get_db_resource", lambda _session, _vmid: db_resource
    )
    monkeypatch.setattr(
        credentials_service.proxmox_service, "update_config", update_config
    )
    monkeypatch.setattr(credentials_service.proxmox_service, "control", control)
    monkeypatch.setattr(credentials_service.guest, "exec_lxc", exec_lxc)
    monkeypatch.setattr(credentials_service.audit_service, "log_action", Mock())
    return SimpleNamespace(
        db_resource=db_resource,
        update_config=update_config,
        control=control,
        exec_lxc=exec_lxc,
    )


def _reset(resource_info: dict[str, Any], password: str | None = "NewPass123"):
    return credentials_service.reset_password(
        session=Mock(),
        vmid=101,
        resource_info=resource_info,
        user_id=uuid.uuid4(),
        password=password,
    )


def test_running_vm_reboots_after_password_reset(env: SimpleNamespace) -> None:
    res = _reset({"node": "pve1", "type": "qemu", "status": "running"})

    env.update_config.assert_called_once_with(
        "pve1", 101, "qemu", cipassword="NewPass123"
    )
    env.control.assert_called_once_with("pve1", 101, "qemu", "reboot")
    assert res.rebooting is True
    assert res.applied_immediately is False
    assert hash_matches("NewPass123", env.db_resource.login_password_hash)


def test_stopped_vm_is_not_powered_on(env: SimpleNamespace) -> None:
    res = _reset({"node": "pve1", "type": "qemu", "status": "stopped"})

    env.update_config.assert_called_once()
    env.control.assert_not_called()
    assert res.rebooting is False
    assert env.db_resource.login_password_hash is not None


def test_reboot_failure_still_saves_password(env: SimpleNamespace) -> None:
    env.control.side_effect = RuntimeError("VM is locked (backup)")

    res = _reset({"node": "pve1", "type": "qemu", "status": "running"})

    assert res.rebooting is False
    assert "VM is locked (backup)" in res.message
    assert hash_matches("NewPass123", env.db_resource.login_password_hash)


def test_lxc_changes_password_in_place_without_reboot(env: SimpleNamespace) -> None:
    res = _reset({"node": "pve1", "type": "lxc", "status": "running"})

    # 密碼只能走 stdin：串進指令列會留在節點的 ps 與 shell 紀錄裡
    env.exec_lxc.assert_called_once_with(
        "pve1", 101, "chpasswd", timeout=60.0, stdin="root:NewPass123\n"
    )
    assert "NewPass123" not in env.exec_lxc.call_args.args[2]
    env.control.assert_not_called()
    assert res.applied_immediately is True
    assert res.rebooting is False


def test_custom_password_is_never_stored_reversibly(env: SimpleNamespace) -> None:
    """自己指定的密碼只留雜湊，連同之前留下的可還原副本與待套用值一起清掉。"""
    _reset({"node": "pve1", "type": "lxc", "status": "running"})

    assert env.db_resource.login_password_encrypted is None
    assert env.db_resource.login_password_pending_encrypted is None
    assert env.db_resource.login_password_pending_hash is None
    assert hash_matches("NewPass123", env.db_resource.login_password_hash)
    assert "NewPass123" not in env.db_resource.login_password_hash


def test_generated_password_stays_visible_to_the_owner(env: SimpleNamespace) -> None:
    """留空由系統產生的密碼照舊加密存起來，並取代先前的自訂密碼雜湊。"""
    res = _reset({"node": "pve1", "type": "lxc", "status": "running"}, password=None)

    # 送進容器的密碼必須和存下來、回給擁有者的那一組相同
    env.exec_lxc.assert_called_once_with(
        "pve1", 101, "chpasswd", timeout=60.0, stdin=f"root:{res.password}\n"
    )
    assert decrypt_value(env.db_resource.login_password_encrypted) == res.password
    assert env.db_resource.login_password_hash is None
    assert env.db_resource.login_password_pending_encrypted is None
    assert env.db_resource.login_password_pending_hash is None


def test_password_persisted_before_reboot_is_sent(env: SimpleNamespace) -> None:
    """重開機送出前資料庫就已是新密碼：租約續期失敗也不會留下舊密碼顯示。"""

    def control(_node: str, _vmid: int, _rtype: str, _action: str) -> None:
        assert hash_matches("NewPass123", env.db_resource.login_password_hash)
        raise ConflictError("lease lost during reboot wait")

    env.control.side_effect = control

    with pytest.raises(ConflictError):
        _reset({"node": "pve1", "type": "qemu", "status": "running"})

    assert hash_matches("NewPass123", env.db_resource.login_password_hash)


def test_reset_blocked_without_cloud_init_drive(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        credentials_service.proxmox_service,
        "get_config",
        lambda *_a, **_kw: {"ciuser": "student"},
    )
    with pytest.raises(BadRequestError):
        _reset({"node": "pve1", "type": "qemu", "status": "stopped"})
    env.update_config.assert_not_called()
    env.control.assert_not_called()


def test_reset_blocked_for_template_keeping_credentials(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.db_resource.template_id = 900
    monkeypatch.setattr(
        credentials_service.password_policy,
        "find_template",
        lambda _session, **_kw: SimpleNamespace(password_settable=False),
    )
    with pytest.raises(BadRequestError):
        _reset({"node": "pve1", "type": "qemu", "status": "stopped"})
    env.update_config.assert_not_called()
    env.control.assert_not_called()
