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


_KEY_TYPES = frozenset(
    {
        "ssh-ed25519",
        "ssh-rsa",
        "ssh-dss",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
        "ssh-ed25519-cert-v01@openssh.com",
        "ssh-rsa-cert-v01@openssh.com",
        "ecdsa-sha2-nistp256-cert-v01@openssh.com",
        "ecdsa-sha2-nistp384-cert-v01@openssh.com",
        "ecdsa-sha2-nistp521-cert-v01@openssh.com",
        "sk-ssh-ed25519-cert-v01@openssh.com",
        "sk-ecdsa-sha2-nistp256-cert-v01@openssh.com",
    }
)


def _key_type_and_base64(key: str) -> tuple[str, str] | None:
    """找出公鑰行裡的「類型 + base64」；帶選項前綴時也要找到真正的金鑰本體。

    ``restrict ssh-ed25519 AAAA...`` 的前兩欄是選項與類型，拿前兩欄當識別值
    會讓兩把不同金鑰撞成同一個。找不到已知類型（註解、格式異常的行）回 None。
    """
    stripped = key.strip()
    if stripped.startswith("#"):
        # 註解行即使內容長得像金鑰（例如被停用的舊金鑰）也不是有效金鑰，
        # 不可從中解析出識別值，否則會誤判成同一把並刪掉真正有效的那行。
        return None
    parts = stripped.split()
    for index, token in enumerate(parts):
        if token in _KEY_TYPES and index + 1 < len(parts):
            return token, parts[index + 1]
    return None


def _key_identity(key: str) -> str:
    """比對公鑰只看「類型 + base64」，忽略選項前綴與尾端的註解。

    找不到金鑰類型的行（註解、格式異常）以整行當識別值，原樣保留、不去重。
    """
    parsed = _key_type_and_base64(key)
    if parsed is not None:
        return " ".join(parsed)
    return key.strip()


def _split_keys(text: str) -> list[str]:
    # 保留所有非空行（含註解與帶選項的行）：重寫檔案時不能把使用者自維護的
    # 註解或格式異常的行靜默丟掉，_dedupe 會以整行識別值保留它們。
    keys: list[str] = []
    for line in text.replace("\r", "").split("\n"):
        line = line.strip()
        if line:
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


def _guest_remove_key_script(username: str, key_line: str) -> str:
    """從登入帳號的 authorized_keys 刪掉指定整行的 POSIX sh 腳本（冪等）。

    只刪與指定行完全相同的行：同「類型 + base64」但選項或註解不同的行
    仍是清單上保留的金鑰，不可連帶刪掉。檔案不存在視為已刪（回 0）。
    guest agent 以 root 執行。
    """
    q = shlex.quote
    return (
        f"USER={q(username)}; "
        f"LINE={q(key_line)}; "
        f'HOME_DIR=$(getent passwd "$USER" | cut -d: -f6); '
        f'[ -n "$HOME_DIR" ] || exit 1; '
        f'FILE="$HOME_DIR/.ssh/authorized_keys"; '
        f'[ -f "$FILE" ] || exit 0; '
        f'TMP="$FILE.skylab-tmp"; '
        f'grep -vxF -- "$LINE" "$FILE" > "$TMP"; status=$?; '
        f'if [ "$status" -gt 1 ]; then rm -f "$TMP"; exit 1; fi; '
        f'chmod 600 "$TMP" && chown "$USER" "$TMP" && mv "$TMP" "$FILE" '
        f'|| {{ rm -f "$TMP"; exit 1; }}'
    )


def _guest_remove_key_by_base64_script(username: str, base64_value: str) -> str:
    """從登入帳號的 authorized_keys 刪掉所有含指定 base64 的有效金鑰行。

    只刪欄位中有已知金鑰類型、緊接著那個欄位與指定值完全相同的行：
    base64 以欄位相等比對，不用正規表示式，也不把含在註解、格式異常行
    或較長字串中的相同片段刪掉。檔案不存在視為已刪（回 0）。
    guest agent 以 root 執行。
    """
    q = shlex.quote
    key_types = " ".join(sorted(_KEY_TYPES))
    awk_program = (
        'BEGIN { n = split("'
        + key_types
        + '", valid_types, " "); for (k = 1; k <= n; k++) valid[valid_types[k]] = 1 } '
        'substr($0, 1, 1) == "#" { print; next } '
        "{ drop = 0; "
        "for (i = 1; i < NF; i++) { "
        "if (($i in valid) && $(i + 1) == b64) { drop = 1; break } } "
        "if (!drop) print }"
    )
    return (
        f"USER={q(username)}; "
        f"KEY_B64={q(base64_value)}; "
        f'HOME_DIR=$(getent passwd "$USER" | cut -d: -f6); '
        f'[ -n "$HOME_DIR" ] || exit 1; '
        f'FILE="$HOME_DIR/.ssh/authorized_keys"; '
        f'[ -f "$FILE" ] || exit 0; '
        f'TMP="$FILE.skylab-tmp"; '
        f'awk -v b64="$KEY_B64" \'{awk_program}\' "$FILE" > "$TMP"; status=$?; '
        f'if [ "$status" -ne 0 ]; then rm -f "$TMP"; exit 1; fi; '
        f'chmod 600 "$TMP" && chown "$USER" "$TMP" && mv "$TMP" "$FILE" '
        f'|| {{ rm -f "$TMP"; exit 1; }}'
    )


def _qemu_remove_guest_keys(
    resource_info: dict[str, Any],
    vmid: int,
    removed_keys: list[str],
    remaining_keys: list[str] | None = None,
) -> bool:
    """經 guest agent 從 VM 內的 authorized_keys 刪掉已從 PVE 清單移除的金鑰。

    cloud-init 套用 sshkeys 時只合併、不刪除 guest 既有的金鑰，單靠改 PVE
    清單加重開機刪不掉舊金鑰，所以移除／換金鑰後要另外清理 guest。
    回傳 False 表示清理沒做成（未執行、Windows、agent 不可用、沒登入帳號）：
    呼叫端必須明確告知使用者舊金鑰仍留在機器內，不能只說「重開機後生效」。
    LXC 每次都整份覆寫 authorized_keys，不用這條路徑。
    """
    remaining_identities: set[tuple[str, str]] = set()
    for key in remaining_keys or []:
        parsed = _key_type_and_base64(key.strip())
        if parsed is not None:
            remaining_identities.add(parsed)
    exact_targets: list[str] = []
    base64_targets: list[str] = []
    for key in removed_keys:
        stripped = key.strip()
        parsed = _key_type_and_base64(stripped)
        if parsed is None:
            # 註解或格式異常的行不是有效金鑰，不用清理 guest。
            continue
        if parsed in remaining_identities:
            # PVE 剩餘清單仍有同一把金鑰（類型＋base64），只刪送來的那一行，
            # 選項或註解不同的同金鑰行仍是清單上保留的金鑰，不可連帶刪掉。
            if stripped not in exact_targets:
                exact_targets.append(stripped)
        elif parsed[1] not in base64_targets:
            # 剩餘清單已沒有這把金鑰：guest 內任何含這把 base64 的有效行
            # （選項或註解不同的寫法也算）都要刪，否則舊金鑰仍能登入。
            base64_targets.append(parsed[1])
    if not exact_targets and not base64_targets:
        return True
    if not is_running(resource_info):
        logger.warning(
            "VM %s is not running; guest authorized_keys cleanup skipped", vmid
        )
        return False
    try:
        config = _qemu_config(resource_info, vmid)
    except Exception as exc:
        logger.error("VM %s: cannot read config for guest key cleanup: %s", vmid, exc)
        return False
    if _is_windows_config(config):
        logger.warning(
            "VM %s is Windows; guest authorized_keys cleanup not supported", vmid
        )
        return False
    ciuser = config.get("ciuser")
    if not ciuser:
        logger.warning(
            "VM %s has no ciuser; guest authorized_keys cleanup skipped", vmid
        )
        return False
    node = resource_info["node"]
    try:
        if not guest.ping_qemu_agent(node, vmid):
            logger.warning(
                "VM %s guest agent not responding; key cleanup skipped", vmid
            )
            return False
    except Exception as exc:
        logger.error("VM %s guest agent ping failed: %s", vmid, exc)
        return False
    cleaned = True
    scripts = [
        _guest_remove_key_script(str(ciuser), key_line) for key_line in exact_targets
    ]
    scripts.extend(
        _guest_remove_key_by_base64_script(str(ciuser), base64_value)
        for base64_value in base64_targets
    )
    for script in scripts:
        try:
            code, _out, err = guest.exec_qemu(
                node,
                vmid,
                ["/bin/sh", "-c", script],
                timeout=60.0,
            )
        except Exception as exc:
            logger.error("VM %s guest key cleanup failed: %s", vmid, exc)
            cleaned = False
            continue
        if code != 0:
            logger.warning(
                "VM %s guest key cleanup exited %s: %s",
                vmid,
                code,
                (err or "").strip()[:300],
            )
            cleaned = False
    return cleaned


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
        logger.error(
            "CT %s exec exited %s: %s", vmid, code, (err or out or "").strip()[:300]
        )
        raise ProxmoxError(
            t(
                "resource_settings.lxcExecFailed",
                vmid=vmid,
                error=(err or out or "").strip()[:300],
            )
        )
    return out


def _lxc_authorized_keys(
    resource_info: dict[str, Any], vmid: int, *, strict: bool = True
) -> list[str]:
    """讀 LXC 的 authorized_keys；檔案不存在時回空清單。

    預設 ``strict=True``：讀取失敗往上拋。顯示路徑若回空清單，前端會把它看成
    「真的沒有金鑰」；會接著覆寫檔案的寫入路徑若把讀取失敗當成「沒有任何金鑰」，
    還會把使用者原有的金鑰全部洗掉。``strict=False`` 僅保留給明確接受
    「讀不到就當空清單」的呼叫端使用。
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


def _qemu_password_reset_blocked(
    session: Session, db_resource: Any, config: dict[str, Any]
) -> bool:
    """這台 VM 的密碼能不能由平台重設（寫 cipassword 後 cloud-init 才套用得了）。

    來源範本偵測為「密碼無法由平台設定」（``password_settable=False``）時，
    guest 內少了 cloud-init 或 PVE 設定裡沒有 cloud-init 碟，寫入都不會生效；
    機器自己的設定也沒有 cloud-init 碟時同樣擋下。查不到來源範本不算擋下，
    但碟的檢查照做。
    """
    template_id = getattr(db_resource, "template_id", None)
    if template_id is not None:
        template = password_policy.find_template(session, pve_vmid=template_id)
        if password_policy.keeps_template_credentials(template):
            return True
    # 延遲匯入：template_service 會拉進 proxmox operations，避免模組載入循環
    from app.services.template.template_service import has_cloud_init_drive

    return not has_cloud_init_drive(config)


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
            supports_password_reset=not _qemu_password_reset_blocked(
                session, db_resource, config
            ),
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


def _prepare_reset_password_storage(
    *, new_password: str, password: str | None
) -> tuple[str | None, str | None]:
    """在動機器之前先算好要存的雜湊／加密值，回傳 (hash, encrypted)。

    自訂的密碼只留雜湊（LXC 一鍵重置後補回去用），平台解不回來；
    系統代發的才加密存起來給擁有者看。算雜湊失敗（例如含 NUL）時
    機器還沒被改動，呼叫端不要先寫 cipassword 或送 chpasswd。
    """
    if password:
        return hash_login_password(new_password), None
    return None, encrypt_value(new_password)


def _store_reset_password(
    session: Session,
    db_resource: Any,
    *,
    login_password_hash: str | None,
    login_password_encrypted: str | None,
) -> None:
    """把先算好的新密碼寫進資料庫並立刻 commit；呼叫端必須在送出重開機之前完成這步。

    重設會取代任何還沒套用的舊密碼。先 commit 才能避免重開機等待期間
    行程被終止或租約續期失敗時，PVE 已是新密碼、資料庫還顯示舊密碼。
    """
    db_resource.login_password_hash = login_password_hash
    db_resource.login_password_encrypted = login_password_encrypted
    db_resource.login_password_pending_encrypted = None
    db_resource.login_password_pending_hash = None
    session.add(db_resource)
    session.commit()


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
    # 先算好要存的雜湊／加密值：算不出的密碼不要先動機器
    login_password_hash, login_password_encrypted = _prepare_reset_password_storage(
        new_password=new_password, password=password
    )

    rebooting = False
    if rtype == "qemu":
        node = resource_info["node"]
        config = _qemu_config(resource_info, vmid)
        if _qemu_password_reset_blocked(session, db_resource, config):
            raise BadRequestError(t("resource_settings.passwordResetUnsupported"))
        # 系統產生的密碼本來就符合 Windows 複雜度；自訂的不合規時才查 ostype，
        # 讀不到 config 直接失敗，不能當成 Linux 放行
        if (
            password
            and windows_password_issues(password)
            and _is_windows_config(config)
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
        # cipassword 寫入成功後先存資料庫，再送出重開機（見 _store_reset_password）
        _store_reset_password(
            session,
            db_resource,
            login_password_hash=login_password_hash,
            login_password_encrypted=login_password_encrypted,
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
        _store_reset_password(
            session,
            db_resource,
            login_password_hash=login_password_hash,
            login_password_encrypted=login_password_encrypted,
        )
        applied = True
        message = t("resource_settings.passwordAppliedNow")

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
    current = _current_keys(resource_info, vmid, rtype)
    removed = [
        k
        for k in current
        if old_public and _key_identity(k) == _key_identity(old_public)
    ]
    keys = [
        k
        for k in current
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
        message=_removal_message(
            applied,
            rtype,
            resource_info,
            vmid,
            removed,
            regenerated=True,
            remaining_keys=keys,
        ),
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


def _removal_message(
    applied: bool,
    rtype: str,
    resource_info: dict[str, Any],
    vmid: int,
    removed_keys: list[str],
    *,
    regenerated: bool = False,
    remaining_keys: list[str] | None = None,
) -> str:
    """移除／換掉金鑰後的提示；QEMU 還要確認 guest 內的舊金鑰已清掉。

    清理沒做成時不能只說「重開機後生效」——cloud-init 只合併、不刪除，
    舊金鑰會一直留在 guest 內可用，必須明確告知要手動刪除。重新產生金鑰
    時還要同時告知新金鑰要重新開機才生效，否則使用者會拿新私鑰登入失敗。
    """
    if rtype == "qemu" and removed_keys:
        if not _qemu_remove_guest_keys(
            resource_info, vmid, removed_keys, remaining_keys
        ):
            if regenerated:
                return t("resource_settings.sshKeyRegenerateGuestCleanupManual")
            return t("resource_settings.sshKeyGuestCleanupManual")
    return _keys_message(applied)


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
    # 平台金鑰以「類型 + base64」擋下（任何寫法都不能刪），但實際刪除只比對
    # 整行：同一把金鑰帶不同選項或註解是不同的行，刪其中一行不能連帶刪掉
    # 別的行；清單上帶選項前綴的非平台行也只刪送來的那一行。
    if db_resource.ssh_public_key and _key_identity(
        db_resource.ssh_public_key
    ) == _key_identity(public_key):
        raise BadRequestError(t("resource_settings.cannotRemovePlatformKey"))
    target = public_key.strip()
    keys = _current_keys(resource_info, vmid, rtype)
    removed = [k for k in keys if k.strip() == target]
    remaining = [k for k in keys if k.strip() != target]
    if len(remaining) == len(keys):
        raise NotFoundError(t("resource_settings.keyNotFound"))
    operation_lease_service.ensure_current_owner(session, vmid)
    applied = _write_keys(resource_info, vmid, rtype, remaining)
    audit_service.log_action(
        session=session,
        user_id=user_id,
        vmid=vmid,
        action="credential_update",
        details=f"Authorized key removed on {rtype} {vmid}: {target[:80]}",
    )
    return AuthorizedKeysResponse(
        vmid=vmid,
        authorized_keys=remaining,
        applied_immediately=applied,
        message=_removal_message(
            applied, rtype, resource_info, vmid, removed, remaining_keys=remaining
        ),
    )


__all__ = [
    "add_authorized_key",
    "get_credentials",
    "regenerate_ssh_key",
    "remove_authorized_key",
    "reset_password",
]
