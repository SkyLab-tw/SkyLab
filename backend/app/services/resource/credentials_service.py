"""登入憑證管理：重設密碼、重新產生平台金鑰、匯入／移除自己的公鑰。

QEMU 走 cloud-init（``cipassword`` / ``sshkeys``），設定寫進 Proxmox 後要
重新開機才會套進 guest。重設密碼時若 VM 執行中，寫完 ``cipassword`` 會
直接透過 PVE 重新開機（PVE 的 reboot＝關機再開機，會重新產生 cloud-init
碟，新密碼隨之生效）；關機中的 VM 不動電源，下次開機時生效。
LXC 沒有 cloud-init，一律用 ``pct exec`` 進容器改，所以容器必須在執行中。
"""

from __future__ import annotations

import logging
import shlex
import uuid
from typing import Any
from urllib.parse import quote, unquote

from sqlmodel import Session

from app.core.i18n import t
from app.core.security import decrypt_value, encrypt_value
from app.exceptions import BadRequestError, ConflictError, NotFoundError, ProxmoxError
from app.infrastructure.proxmox import guest
from app.infrastructure.ssh.client import generate_ed25519_keypair
from app.repositories import resource as resource_repo
from app.schemas import SSHKeyResponse
from app.schemas.resource_settings import (
    AuthorizedKeysResponse,
    CredentialsPublic,
    PasswordResetResponse,
    SshKeyRegenerateResponse,
)
from app.services.proxmox import proxmox_service
from app.services.resource import operation_lease_service
from app.services.resource._guest_helpers import (
    is_running,
    read_config,
    resource_type,
)
from app.services.template import password_policy
from app.services.user import audit_service
from app.services.vm import gpu_change_guard
from app.utils.login_password import (
    generate_login_password,
    hash_login_password,
    windows_password_issues,
)

logger = logging.getLogger(__name__)

_LXC_AUTHORIZED_KEYS = "/root/.ssh/authorized_keys"


def _key_identity(key: str) -> str:
    """比對公鑰只看「類型 + base64」，忽略尾端的註解。"""
    parts = key.strip().split()
    return " ".join(parts[:2]) if len(parts) >= 2 else key.strip()


def _split_keys(text: str) -> list[str]:
    keys: list[str] = []
    for line in text.replace("\r", "").split("\n"):
        line = line.strip()
        if line and not line.startswith("#"):
            keys.append(line)
    return keys


def _dedupe(keys: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for key in keys:
        ident = _key_identity(key)
        if ident in seen:
            continue
        seen.add(ident)
        result.append(key)
    return result


def _get_db_resource(session: Session, vmid: int):
    db_resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if db_resource is None:
        raise NotFoundError(t("resource_settings.resourceNotRegistered", vmid=vmid))
    return db_resource


# ─── QEMU（cloud-init） ────────────────────────────────────────────────────────


def _qemu_config(resource_info: dict[str, Any], vmid: int) -> dict[str, Any]:
    return read_config(resource_info, vmid, "qemu")


def _is_windows_config(config: dict[str, Any]) -> bool:
    """PVE 的 Windows ostype（wxp/w2k*/wvista/win7~11）皆以 w 開頭。"""
    return str(config.get("ostype") or "").startswith("w")


def _qemu_authorized_keys(config: dict[str, Any]) -> list[str]:
    raw = config.get("sshkeys")
    if not raw:
        return []
    return _split_keys(unquote(str(raw)))


def _qemu_write_keys(resource_info: dict[str, Any], vmid: int, keys: list[str]) -> None:
    node = resource_info["node"]
    try:
        if keys:
            proxmox_service.update_config(
                node, vmid, "qemu", sshkeys=quote("\n".join(keys), safe="")
            )
        else:
            proxmox_service.update_config(node, vmid, "qemu", delete="sshkeys")
    except ConflictError:
        raise
    except Exception as exc:
        logger.error("Failed to update sshkeys for %s: %s", vmid, exc)
        raise ProxmoxError(
            t("resource_settings.updateConfigFailed", vmid=vmid, error=exc)
        )


def _qemu_reboot_to_apply(
    session: Session, resource_info: dict[str, Any], vmid: int
) -> str | None:
    """執行中的 VM 送出 PVE reboot 讓 cloud-init 套用新設定。

    回傳 None 表示已送出；失敗回傳錯誤字串（設定已寫入，呼叫端提示手動重開，
    不讓整個重設失敗）。
    """
    try:
        operation_lease_service.ensure_current_owner(session, vmid)
        proxmox_service.control(resource_info["node"], vmid, "qemu", "reboot")
    except ConflictError:
        raise
    except Exception as exc:
        logger.warning("VM %s: reboot after password reset failed: %s", vmid, exc)
        return str(exc)
    return None


# ─── LXC（pct exec） ───────────────────────────────────────────────────────────


def _require_lxc_running(resource_info: dict[str, Any]) -> None:
    if not is_running(resource_info):
        raise BadRequestError(t("resource_settings.lxcMustBeRunning"))


def _lxc_exec(
    resource_info: dict[str, Any],
    vmid: int,
    command: str,
    *,
    stdin: str | None = None,
) -> str:
    try:
        code, out, err = guest.exec_lxc(
            resource_info["node"], vmid, command, timeout=60.0, stdin=stdin
        )
    except Exception as exc:
        logger.error("CT %s exec failed: %s", vmid, exc)
        raise ProxmoxError(t("resource_settings.lxcExecFailed", vmid=vmid, error=exc))
    if code != 0:
        raise ProxmoxError(
            t(
                "resource_settings.lxcExecFailed",
                vmid=vmid,
                error=(err or out or "").strip()[:300],
            )
        )
    return out


def _lxc_authorized_keys(
    resource_info: dict[str, Any], vmid: int, *, strict: bool = False
) -> list[str]:
    """讀 LXC 的 authorized_keys；檔案不存在時回空清單。

    ``strict=False`` 只給唯讀顯示（get_credentials）用，exec 失敗也回空清單。
    會接著覆寫檔案的路徑必須 ``strict=True``：讀取失敗若當成「沒有任何金鑰」，
    後面的寫入會把使用者原有的金鑰全部洗掉。
    """
    if not is_running(resource_info):
        return []
    try:
        out = _lxc_exec(
            resource_info,
            vmid,
            f"cat {_LXC_AUTHORIZED_KEYS} 2>/dev/null || true",
        )
    except ProxmoxError:
        if strict:
            raise
        return []
    return _split_keys(out)


def _lxc_write_keys(resource_info: dict[str, Any], vmid: int, keys: list[str]) -> None:
    content = "\n".join(keys) + ("\n" if keys else "")
    script = (
        "mkdir -p /root/.ssh && chmod 700 /root/.ssh && "
        f"printf %s {shlex.quote(content)} > {_LXC_AUTHORIZED_KEYS} && "
        f"chmod 600 {_LXC_AUTHORIZED_KEYS}"
    )
    _lxc_exec(resource_info, vmid, script)


# ─── 公開操作 ─────────────────────────────────────────────────────────────────


def _has_custom_login_password(db_resource: Any) -> bool:
    """密碼是使用者自訂的（平台只有雜湊）；系統代發的密碼優先，兩者不並存。"""
    return not db_resource.login_password_encrypted and bool(
        db_resource.login_password_hash or db_resource.login_password_pending_hash
    )


def get_credentials(
    *, session: Session, vmid: int, resource_info: dict[str, Any]
) -> CredentialsPublic:
    db_resource = _get_db_resource(session, vmid)
    rtype = resource_type(resource_info)
    running = is_running(resource_info)
    if rtype == "qemu":
        config = _qemu_config(resource_info, vmid)
        ciuser = config.get("ciuser")
        return CredentialsPublic(
            vmid=vmid,
            resource_type="qemu",
            running=running,
            username=str(ciuser) if ciuser else None,
            has_login_password=bool(db_resource.login_password_encrypted),
            has_custom_login_password=_has_custom_login_password(db_resource),
            supports_password_reset=True,
            supports_ssh_keys=True,
            is_windows=_is_windows_config(config),
            requires_running=False,
            platform_public_key=db_resource.ssh_public_key,
            authorized_keys=_qemu_authorized_keys(config),
        )
    return CredentialsPublic(
        vmid=vmid,
        resource_type="lxc",
        running=running,
        username="root",
        has_login_password=bool(db_resource.login_password_encrypted),
        has_custom_login_password=_has_custom_login_password(db_resource),
        supports_password_reset=True,
        supports_ssh_keys=True,
        requires_running=True,
        platform_public_key=db_resource.ssh_public_key,
        authorized_keys=_lxc_authorized_keys(resource_info, vmid),
    )


def _login_username(resource_info: dict[str, Any], vmid: int) -> str | None:
    """登入帳號：容器固定 root，VM 讀 cloud-init 的 ciuser（沒設回 None）。"""
    if resource_type(resource_info) == "lxc":
        return "root"
    ciuser = _qemu_config(resource_info, vmid).get("ciuser")
    return str(ciuser) if ciuser else None


def get_ssh_key(
    *, session: Session, vmid: int, resource_info: dict[str, Any]
) -> SSHKeyResponse:
    """資源的登入憑證（帳號、SSH 私鑰與系統代發的密碼）；權限由呼叫端的 ResourceInfoDep 把關。

    使用者自訂的密碼不在回應裡 —— 平台只留雜湊，忘記只能重設。
    DB 沒有這台機器時沿用既有行為拋 ProxmoxError（不是 404）。
    """
    db_resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if not db_resource:
        raise ProxmoxError("Resource not found in database")

    private_key: str | None = None
    if db_resource.ssh_private_key_encrypted:
        private_key = decrypt_value(db_resource.ssh_private_key_encrypted)
    login_password: str | None = None
    if db_resource.login_password_encrypted:
        login_password = decrypt_value(db_resource.login_password_encrypted)
    custom = _has_custom_login_password(db_resource)
    pending = login_password is None and bool(
        db_resource.login_password_pending_encrypted
        or db_resource.login_password_pending_hash
    )

    source_template = (
        password_policy.find_template(session, pve_vmid=db_resource.template_id)
        if login_password is None and not custom and not pending
        else None
    )
    return SSHKeyResponse(
        vmid=vmid,
        login_username=_login_username(resource_info, vmid),
        ssh_public_key=db_resource.ssh_public_key,
        ssh_private_key=private_key,
        login_password=login_password,
        login_password_custom=custom,
        login_password_pending=pending,
        uses_template_credentials=password_policy.keeps_template_credentials(
            source_template
        ),
    )


@operation_lease_service.leased_writer("credential_reset_password")
def reset_password(
    *,
    session: Session,
    vmid: int,
    resource_info: dict[str, Any],
    user_id: uuid.UUID,
    password: str | None,
) -> PasswordResetResponse:
    # 寫 cipassword、執行中的 VM 還會重開機：顯卡調整套用中一律擋下
    gpu_change_guard.ensure_not_applying(session, vmid)
    db_resource = _get_db_resource(session, vmid)
    rtype = resource_type(resource_info)
    new_password = password or generate_login_password()

    rebooting = False
    if rtype == "qemu":
        node = resource_info["node"]
        # 系統產生的密碼本來就符合 Windows 複雜度；自訂的不合規時才查 ostype，
        # 讀不到 config 直接失敗，不能當成 Linux 放行
        if (
            password
            and windows_password_issues(password)
            and _is_windows_config(_qemu_config(resource_info, vmid))
        ):
            password_policy.require_windows_password(password)
        try:
            operation_lease_service.ensure_current_owner(session, vmid)
            proxmox_service.update_config(node, vmid, "qemu", cipassword=new_password)
        except ConflictError:
            raise
        except Exception as exc:
            logger.error("Failed to set cipassword for %s: %s", vmid, exc)
            raise ProxmoxError(
                t("resource_settings.updateConfigFailed", vmid=vmid, error=exc)
            )
        applied = False
        if is_running(resource_info):
            reboot_error = _qemu_reboot_to_apply(session, resource_info, vmid)
            rebooting = reboot_error is None
            message = (
                t("resource_settings.passwordRebooting")
                if rebooting
                else t("resource_settings.passwordRebootFailed", error=reboot_error)
            )
        else:
            message = t("resource_settings.passwordAppliedOnNextBoot")
    else:
        _require_lxc_running(resource_info)
        # 密碼走 stdin：串進指令列會留在節點的 ps 與 shell 紀錄裡
        operation_lease_service.ensure_current_owner(session, vmid)
        _lxc_exec(
            resource_info,
            vmid,
            "chpasswd",
            stdin=f"root:{new_password}\n",
        )
        applied = True
        message = t("resource_settings.passwordAppliedNow")

    # 自訂的密碼只留雜湊（LXC 一鍵重置後補回去用），平台解不回來；
    # 系統代發的才加密存起來給擁有者看。重設會取代任何還沒套用的舊密碼
    if password:
        db_resource.login_password_hash = hash_login_password(new_password)
        db_resource.login_password_encrypted = None
    else:
        db_resource.login_password_encrypted = encrypt_value(new_password)
        db_resource.login_password_hash = None
    db_resource.login_password_pending_encrypted = None
    db_resource.login_password_pending_hash = None
    session.add(db_resource)
    audit_service.log_action(
        session=session,
        user_id=user_id,
        vmid=vmid,
        action="credential_update",
        details=(
            f"Login password reset on {rtype} {vmid} "
            f"(applied_immediately={applied}, rebooting={rebooting})"
        ),
    )
    session.commit()
    return PasswordResetResponse(
        vmid=vmid,
        password=new_password,
        applied_immediately=applied,
        rebooting=rebooting,
        message=message,
    )


@operation_lease_service.leased_writer("credential_regenerate_key")
def regenerate_ssh_key(
    *,
    session: Session,
    vmid: int,
    resource_info: dict[str, Any],
    user_id: uuid.UUID,
) -> SshKeyRegenerateResponse:
    gpu_change_guard.ensure_not_applying(session, vmid)
    db_resource = _get_db_resource(session, vmid)
    rtype = resource_type(resource_info)
    old_public = db_resource.ssh_public_key
    private_pem, public_key = generate_ed25519_keypair(comment=f"SkyLab-vm{vmid}")

    # 換掉舊的平台公鑰、保留使用者自己加的；LXC 讀取失敗會直接拋錯，不會覆寫
    keys = [
        k
        for k in _current_keys(resource_info, vmid, rtype)
        if not old_public or _key_identity(k) != _key_identity(old_public)
    ]
    keys.append(public_key)
    operation_lease_service.ensure_current_owner(session, vmid)
    applied = _write_keys(resource_info, vmid, rtype, _dedupe(keys))

    db_resource.ssh_public_key = public_key
    db_resource.ssh_private_key_encrypted = encrypt_value(private_pem)
    session.add(db_resource)
    audit_service.log_action(
        session=session,
        user_id=user_id,
        vmid=vmid,
        action="credential_update",
        details=f"Platform SSH key regenerated on {rtype} {vmid} (applied_immediately={applied})",
    )
    session.commit()
    return SshKeyRegenerateResponse(
        vmid=vmid,
        ssh_public_key=public_key,
        ssh_private_key=private_pem,
        applied_immediately=applied,
        message=_keys_message(applied),
    )


def _current_keys(resource_info: dict[str, Any], vmid: int, rtype: str) -> list[str]:
    if rtype == "qemu":
        return _qemu_authorized_keys(_qemu_config(resource_info, vmid))
    _require_lxc_running(resource_info)
    return _lxc_authorized_keys(resource_info, vmid, strict=True)


def _write_keys(
    resource_info: dict[str, Any], vmid: int, rtype: str, keys: list[str]
) -> bool:
    """回傳是否立即生效。"""
    if rtype == "qemu":
        _qemu_write_keys(resource_info, vmid, keys)
        return False
    _lxc_write_keys(resource_info, vmid, keys)
    return True


def _keys_message(applied: bool) -> str:
    """金鑰寫入後給使用者的提示：LXC 立即生效，QEMU（cloud-init）要重開機。"""
    return (
        t("resource_settings.sshKeyAppliedNow")
        if applied
        else t("resource_settings.sshKeyAppliedOnReboot")
    )


@operation_lease_service.leased_writer("credential_add_key")
def add_authorized_key(
    *,
    session: Session,
    vmid: int,
    resource_info: dict[str, Any],
    user_id: uuid.UUID,
    public_key: str,
) -> AuthorizedKeysResponse:
    gpu_change_guard.ensure_not_applying(session, vmid)
    _get_db_resource(session, vmid)
    rtype = resource_type(resource_info)
    keys = _current_keys(resource_info, vmid, rtype)
    if any(_key_identity(k) == _key_identity(public_key) for k in keys):
        raise BadRequestError(t("resource_settings.keyAlreadyAuthorized"))
    keys.append(public_key)
    operation_lease_service.ensure_current_owner(session, vmid)
    applied = _write_keys(resource_info, vmid, rtype, _dedupe(keys))
    audit_service.log_action(
        session=session,
        user_id=user_id,
        vmid=vmid,
        action="credential_update",
        details=f"Authorized key added on {rtype} {vmid}: {_key_identity(public_key)[:80]}",
    )
    return AuthorizedKeysResponse(
        vmid=vmid,
        authorized_keys=_dedupe(keys),
        applied_immediately=applied,
        message=_keys_message(applied),
    )


@operation_lease_service.leased_writer("credential_remove_key")
def remove_authorized_key(
    *,
    session: Session,
    vmid: int,
    resource_info: dict[str, Any],
    user_id: uuid.UUID,
    public_key: str,
) -> AuthorizedKeysResponse:
    gpu_change_guard.ensure_not_applying(session, vmid)
    db_resource = _get_db_resource(session, vmid)
    rtype = resource_type(resource_info)
    ident = _key_identity(public_key)
    if (
        db_resource.ssh_public_key
        and _key_identity(db_resource.ssh_public_key) == ident
    ):
        raise BadRequestError(t("resource_settings.cannotRemovePlatformKey"))
    keys = _current_keys(resource_info, vmid, rtype)
    remaining = [k for k in keys if _key_identity(k) != ident]
    if len(remaining) == len(keys):
        raise NotFoundError(t("resource_settings.keyNotFound"))
    operation_lease_service.ensure_current_owner(session, vmid)
    applied = _write_keys(resource_info, vmid, rtype, remaining)
    audit_service.log_action(
        session=session,
        user_id=user_id,
        vmid=vmid,
        action="credential_update",
        details=f"Authorized key removed on {rtype} {vmid}: {ident[:80]}",
    )
    return AuthorizedKeysResponse(
        vmid=vmid,
        authorized_keys=remaining,
        applied_immediately=applied,
        message=_keys_message(applied),
    )


__all__ = [
    "add_authorized_key",
    "get_credentials",
    "regenerate_ssh_key",
    "remove_authorized_key",
    "reset_password",
]
