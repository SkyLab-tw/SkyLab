"""Coverage tests for app.services.resource.credentials_service."""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest

from app.exceptions import BadRequestError, NotFoundError, ProxmoxError
from app.services.resource import _guest_helpers
from app.services.resource import credentials_service as svc

_PLATFORM_KEY = "ssh-ed25519 AAAAplatform SkyLab-vm150"
_USER_KEY = "ssh-rsa AAAAuser alice@laptop"
_NEW_PUBLIC = "ssh-ed25519 AAAAnew SkyLab-vm150"


class _FakePve:
    def __init__(self) -> None:
        self.config: dict[str, Any] = {"ide2": "local:vm-150-cloudinit"}
        self.updates: list[dict[str, Any]] = []
        self.update_error: Exception | None = None
        self.control_error: Exception | None = None
        self.controls: list[str] = []

    def get_config(self, _node: str, _vmid: int, _rtype: str) -> dict[str, Any]:
        return dict(self.config)

    def update_config(self, _node: str, _vmid: int, _rtype: str, **params: Any) -> None:
        if self.update_error is not None:
            raise self.update_error
        self.updates.append(params)

    def control(self, _node: str, _vmid: int, _rtype: str, action: str) -> None:
        if self.control_error is not None:
            raise self.control_error
        self.controls.append(action)


class _FakeGuest:
    def __init__(self) -> None:
        self.results: list[Any] = []
        self.calls: list[tuple[str, str | None]] = []

    def exec_lxc(
        self, _node: str, _vmid: int, command: str, *, timeout: float, stdin: Any
    ) -> tuple[int, str, str]:
        self.calls.append((command, stdin))
        result = self.results.pop(0) if self.results else (0, "", "")
        if isinstance(result, Exception):
            raise result
        return result


class _FakeSession:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.commits = 0

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.commits += 1


def _db_resource(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "ssh_public_key": _PLATFORM_KEY,
        "ssh_private_key_encrypted": None,
        "login_password_encrypted": None,
        "login_password_hash": None,
        "login_password_pending_encrypted": None,
        "login_password_pending_hash": None,
        "template_id": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    pve = _FakePve()
    guest = _FakeGuest()
    ns = SimpleNamespace(pve=pve, guest=guest, db=_db_resource(), audits=[])
    monkeypatch.setattr(svc, "proxmox_service", pve)
    monkeypatch.setattr(_guest_helpers, "proxmox_service", pve)
    monkeypatch.setattr(svc, "guest", guest)
    monkeypatch.setattr(svc.resource_repo, "get_resource_by_vmid", lambda **_kw: ns.db)
    monkeypatch.setattr(
        svc.audit_service, "log_action", lambda **kw: ns.audits.append(kw)
    )
    monkeypatch.setattr(svc, "encrypt_value", lambda v: f"enc:{v}")
    monkeypatch.setattr(svc, "decrypt_value", lambda v: v.removeprefix("enc:"))
    monkeypatch.setattr(svc, "hash_login_password", lambda v: f"hash:{v}")
    monkeypatch.setattr(svc, "generate_login_password", lambda: "Gen3rated!")
    monkeypatch.setattr(
        svc,
        "generate_ed25519_keypair",
        lambda comment: ("PRIVATE-PEM", _NEW_PUBLIC),
    )
    return ns


def _qemu(status: str = "stopped") -> dict[str, Any]:
    return {"node": "pve1", "type": "qemu", "status": status}


def _lxc(status: str = "running") -> dict[str, Any]:
    return {"node": "pve1", "type": "lxc", "status": status}


# ── small helpers ──────────────────────────────────────────────────────────


def test_key_helpers() -> None:
    assert svc._key_identity("  single  ") == "single"
    assert svc._key_identity(_USER_KEY) == "ssh-rsa AAAAuser"
    # 帶選項前綴時識別值要取真正的「類型 + base64」，不能取前兩欄
    assert (
        svc._key_identity("restrict ssh-ed25519 AAAAone user@x")
        == "ssh-ed25519 AAAAone"
    )
    assert (
        svc._key_identity('no-pty,command="x" ecdsa-sha2-nistp256 AAAAkey')
        == "ecdsa-sha2-nistp256 AAAAkey"
    )
    # 註解與非金鑰行保留，整行當識別值
    assert svc._split_keys("# c\r\n\n a \nb") == ["# c", "a", "b"]
    assert svc._dedupe(
        [
            "ssh-ed25519 AAAAone one",
            "restrict ssh-ed25519 AAAAone two",
            "ssh-ed25519 AAAAtwo two",
        ]
    ) == ["ssh-ed25519 AAAAone one", "ssh-ed25519 AAAAtwo two"]
    assert svc._dedupe(["# note", "# note", "ssh-rsa AAAAuser"]) == [
        "# note",
        "ssh-rsa AAAAuser",
    ]


def test_commented_key_line_is_not_parsed_as_key() -> None:
    # 註解掉的舊金鑰不是有效金鑰：不可從註解裡解析出金鑰識別值，
    # 否則去重會誤刪真正有效的那行、新增時也會誤判成已存在。
    commented = "# ssh-ed25519 KEY1 old laptop (disabled)"
    active = "ssh-ed25519 KEY1 me"
    assert svc._key_type_and_base64(commented) is None
    assert svc._key_type_and_base64(f"  {commented}") is None
    assert svc._key_identity(commented) == commented
    assert svc._dedupe([commented, active]) == [commented, active]


def test_add_authorized_key_ignores_commented_key_as_duplicate(
    env: SimpleNamespace,
) -> None:
    commented = "# ssh-ed25519 KEY1 old laptop (disabled)"
    active = "ssh-ed25519 KEY1 me"
    env.guest.results = [(0, f"{commented}\n", ""), (0, "", "")]
    out = svc.add_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_lxc(),
        user_id=uuid.uuid4(),
        public_key=active,
    )
    assert out.authorized_keys == [commented, active]
    written = env.guest.calls[-1][0]
    assert commented in written
    assert active in written


def test_get_db_resource_missing(env: SimpleNamespace) -> None:
    env.db = None
    with pytest.raises(NotFoundError):
        svc._get_db_resource(_FakeSession(), 150)  # type: ignore[arg-type]


def test_qemu_write_keys_set_delete_and_failure(env: SimpleNamespace) -> None:
    svc._qemu_write_keys(_qemu(), 150, ["a b", "c d"])
    svc._qemu_write_keys(_qemu(), 150, [])
    assert env.pve.updates == [
        {"sshkeys": quote("a b\nc d", safe="")},
        {"delete": "sshkeys"},
    ]
    env.pve.update_error = RuntimeError("locked")
    with pytest.raises(ProxmoxError):
        svc._qemu_write_keys(_qemu(), 150, [])


def test_lxc_authorized_keys_variants(env: SimpleNamespace) -> None:
    assert svc._lxc_authorized_keys(_lxc("stopped"), 150) == []
    env.guest.results = [(0, f"{_USER_KEY}\n", "")]
    assert svc._lxc_authorized_keys(_lxc(), 150) == [_USER_KEY]
    env.guest.results = [(1, "", "boom")]
    with pytest.raises(ProxmoxError):
        svc._lxc_authorized_keys(_lxc(), 150)
    env.guest.results = [(1, "", "boom")]
    with pytest.raises(ProxmoxError):
        svc._lxc_authorized_keys(_lxc(), 150, strict=True)
    env.guest.results = [(1, "", "boom")]
    assert svc._lxc_authorized_keys(_lxc(), 150, strict=False) == []


# ── get_credentials ────────────────────────────────────────────────────────


def test_get_credentials_lxc(env: SimpleNamespace) -> None:
    env.db.login_password_encrypted = "enc:pw"
    env.guest.results = [(0, _USER_KEY, "")]
    out = svc.get_credentials(session=_FakeSession(), vmid=150, resource_info=_lxc())  # type: ignore[arg-type]
    assert out.username == "root"
    assert out.has_login_password is True
    assert out.has_custom_login_password is False
    assert out.authorized_keys == [_USER_KEY]


def test_get_credentials_lxc_read_failure_raises(env: SimpleNamespace) -> None:
    # 讀不到 authorized_keys 不能回空清單冒充「真的沒有金鑰」
    env.guest.results = [(1, "", "boom")]
    with pytest.raises(ProxmoxError):
        svc.get_credentials(session=_FakeSession(), vmid=150, resource_info=_lxc())  # type: ignore[arg-type]


def test_get_credentials_qemu_supports_reset_with_cloud_init_drive(
    env: SimpleNamespace,
) -> None:
    out = svc.get_credentials(session=_FakeSession(), vmid=150, resource_info=_qemu())  # type: ignore[arg-type]
    assert out.supports_password_reset is True


def test_get_credentials_qemu_no_cloud_init_drive_cannot_reset(
    env: SimpleNamespace,
) -> None:
    env.pve.config = {"ciuser": "student"}
    out = svc.get_credentials(session=_FakeSession(), vmid=150, resource_info=_qemu())  # type: ignore[arg-type]
    assert out.supports_password_reset is False


# ── get_ssh_key ────────────────────────────────────────────────────────────


def test_get_ssh_key_with_system_password_and_private_key(env: SimpleNamespace) -> None:
    env.db.ssh_private_key_encrypted = "enc:PEM"
    env.db.login_password_encrypted = "enc:pw"
    out = svc.get_ssh_key(session=_FakeSession(), vmid=150, resource_info=_lxc())  # type: ignore[arg-type]
    assert out.ssh_private_key == "PEM"
    assert out.login_password == "pw"
    assert out.login_username == "root"
    assert out.uses_template_credentials is False


# ── reset_password ─────────────────────────────────────────────────────────


def _reset(info: dict[str, Any], password: str | None, session: Any = None) -> Any:
    return svc.reset_password(
        session=session or _FakeSession(),
        vmid=150,
        resource_info=info,
        user_id=uuid.uuid4(),
        password=password,
    )


def test_reset_password_qemu_update_failure(env: SimpleNamespace) -> None:
    env.pve.update_error = RuntimeError("locked")
    with pytest.raises(ProxmoxError):
        _reset(_qemu(), None)


def test_reset_password_hashes_before_touching_qemu(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 雜湊算不出來時不要先寫 cipassword，否則機器已是新密碼、資料庫仍是舊紀錄
    def _boom(_value: str) -> str:
        raise ValueError("password must not contain NUL")

    monkeypatch.setattr(svc, "hash_login_password", _boom)
    session = _FakeSession()
    with pytest.raises(ValueError, match="NUL"):
        _reset(_qemu(), "Abcd1234", session=session)
    assert env.pve.updates == []
    assert session.commits == 0


def test_reset_password_hashes_before_touching_lxc(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # LXC 更不能先送 chpasswd：容器內的密碼可能已變、資料庫卻沒跟上
    def _boom(_value: str) -> str:
        raise ValueError("password must not contain NUL")

    monkeypatch.setattr(svc, "hash_login_password", _boom)
    session = _FakeSession()
    with pytest.raises(ValueError, match="NUL"):
        _reset(_lxc(), "Abcd1234", session=session)
    assert env.guest.calls == []
    assert session.commits == 0


def test_reset_password_lxc_stores_prepared_hash(env: SimpleNamespace) -> None:
    session = _FakeSession()
    out = _reset(_lxc(), "Secret123", session=session)
    assert out.password == "Secret123"
    assert env.guest.calls == [("chpasswd", "root:Secret123\n")]
    assert env.db.login_password_hash == "hash:Secret123"
    assert env.db.login_password_encrypted is None
    assert session.commits == 1


# ── regenerate_ssh_key ─────────────────────────────────────────────────────


# ── add / remove authorized key ────────────────────────────────────────────


def test_add_authorized_key_lxc(env: SimpleNamespace) -> None:
    env.guest.results = [(0, _PLATFORM_KEY, ""), (0, "", "")]
    out = svc.add_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_lxc(),
        user_id=uuid.uuid4(),
        public_key=_USER_KEY,
    )
    assert out.authorized_keys == [_PLATFORM_KEY, _USER_KEY]
    assert out.applied_immediately is True
    assert env.audits[0]["action"] == "credential_update"
    # 回應清單是函式內組的，不能只看回應：實際寫進容器的那一次指令
    # 必須同時保留原有平台金鑰與新增金鑰，且寫到正確路徑
    assert len(env.guest.calls) == 2
    assert "/root/.ssh/authorized_keys" in env.guest.calls[0][0]
    assert "/root/.ssh/authorized_keys" in env.guest.calls[1][0]
    assert _PLATFORM_KEY in env.guest.calls[1][0]
    assert _USER_KEY in env.guest.calls[1][0]
    assert env.guest.calls[1][1] is None


def test_add_authorized_key_keeps_option_prefixed_keys(env: SimpleNamespace) -> None:
    # 兩把帶相同選項與類型的不同金鑰不能被去重刪掉，註解也要保留
    first = "restrict ssh-ed25519 AAAAkey1 alice@laptop"
    second = "restrict ssh-ed25519 AAAAkey2 bob@laptop"
    env.guest.results = [
        (0, f"# hand-maintained\n{first}\n{second}\n", ""),
        (0, "", ""),
    ]
    out = svc.add_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_lxc(),
        user_id=uuid.uuid4(),
        public_key=_USER_KEY,
    )
    assert out.authorized_keys == ["# hand-maintained", first, second, _USER_KEY]
    written = env.guest.calls[-1][0]
    assert (
        "AAAAkey1" in written
        and "AAAAkey2" in written
        and "# hand-maintained" in written
    )


def test_remove_authorized_key_qemu_cleans_guest(env: SimpleNamespace) -> None:
    env.pve.config = {
        "ciuser": "student",
        "ide2": "local:vm-150-cloudinit",
        "sshkeys": quote(f"{_PLATFORM_KEY}\n{_USER_KEY}", safe=""),
    }
    exec_calls: list[Any] = []
    env.guest.ping_qemu_agent = lambda node, vmid: True  # type: ignore[attr-defined]
    env.guest.exec_qemu = lambda node, vmid, command, **kw: (  # type: ignore[attr-defined]
        exec_calls.append(command),
        (0, "", ""),
    )[1]
    out = svc.remove_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_qemu("running"),
        user_id=uuid.uuid4(),
        public_key=_USER_KEY,
    )
    assert out.authorized_keys == [_PLATFORM_KEY]
    assert out.message == svc._keys_message(False)
    assert len(exec_calls) == 1
    assert "AAAAuser" in exec_calls[0][-1]


def test_remove_authorized_key_qemu_agent_down_warns_manual(
    env: SimpleNamespace,
) -> None:
    env.pve.config = {
        "ciuser": "student",
        "ide2": "local:vm-150-cloudinit",
        "sshkeys": quote(f"{_PLATFORM_KEY}\n{_USER_KEY}", safe=""),
    }
    env.guest.ping_qemu_agent = lambda node, vmid: False  # type: ignore[attr-defined]
    out = svc.remove_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_qemu("running"),
        user_id=uuid.uuid4(),
        public_key=_USER_KEY,
    )
    assert out.authorized_keys == [_PLATFORM_KEY]
    assert "authorized_keys" in out.message


def test_regenerate_ssh_key_qemu_cleans_old_guest_key(
    env: SimpleNamespace,
) -> None:
    env.pve.config = {
        "ciuser": "student",
        "ide2": "local:vm-150-cloudinit",
        "sshkeys": quote(f"{_PLATFORM_KEY}\n{_USER_KEY}", safe=""),
    }
    exec_calls: list[Any] = []
    env.guest.ping_qemu_agent = lambda node, vmid: True  # type: ignore[attr-defined]
    env.guest.exec_qemu = lambda node, vmid, command, **kw: (  # type: ignore[attr-defined]
        exec_calls.append(command),
        (0, "", ""),
    )[1]
    out = svc.regenerate_ssh_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_qemu("running"),
        user_id=uuid.uuid4(),
    )
    assert out.ssh_public_key == _NEW_PUBLIC
    assert out.message == svc._keys_message(False)
    assert len(exec_calls) == 1
    assert "AAAAplatform" in exec_calls[0][-1]


def test_regenerate_ssh_key_qemu_agent_down_warns_reboot_and_manual_delete(
    env: SimpleNamespace,
) -> None:
    env.pve.config = {
        "ciuser": "student",
        "ide2": "local:vm-150-cloudinit",
        "sshkeys": quote(f"{_PLATFORM_KEY}\n{_USER_KEY}", safe=""),
    }
    env.guest.ping_qemu_agent = lambda node, vmid: False  # type: ignore[attr-defined]
    out = svc.regenerate_ssh_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_qemu("running"),
        user_id=uuid.uuid4(),
    )
    assert out.ssh_public_key == _NEW_PUBLIC
    assert out.applied_immediately is False
    # 清理沒做成時，新金鑰要重開機才生效、舊金鑰要手動刪除，兩者都要講
    assert "重新開機" in out.message
    assert "手動刪除" in out.message
    assert "authorized_keys" in out.message
    assert out.message != svc._keys_message(False)


def test_add_authorized_key_duplicate_rejected(env: SimpleNamespace) -> None:
    env.pve.config = {"sshkeys": quote(_USER_KEY, safe="")}
    with pytest.raises(BadRequestError):
        svc.add_authorized_key(
            session=_FakeSession(),  # type: ignore[arg-type]
            vmid=150,
            resource_info=_qemu(),
            user_id=uuid.uuid4(),
            public_key="ssh-rsa AAAAuser other-comment",
        )


def test_remove_authorized_key_platform_key_rejected(env: SimpleNamespace) -> None:
    with pytest.raises(BadRequestError):
        svc.remove_authorized_key(
            session=_FakeSession(),  # type: ignore[arg-type]
            vmid=150,
            resource_info=_qemu(),
            user_id=uuid.uuid4(),
            public_key=_PLATFORM_KEY,
        )


def test_remove_authorized_key_not_found(env: SimpleNamespace) -> None:
    env.db.ssh_public_key = None
    env.pve.config = {"sshkeys": quote(_PLATFORM_KEY, safe="")}
    with pytest.raises(NotFoundError):
        svc.remove_authorized_key(
            session=_FakeSession(),  # type: ignore[arg-type]
            vmid=150,
            resource_info=_qemu(),
            user_id=uuid.uuid4(),
            public_key=_USER_KEY,
        )


def test_remove_authorized_key_qemu(env: SimpleNamespace) -> None:
    env.pve.config = {"sshkeys": quote(f"{_PLATFORM_KEY}\n{_USER_KEY}", safe="")}
    out = svc.remove_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_qemu(),
        user_id=uuid.uuid4(),
        public_key=_USER_KEY,
    )
    assert out.authorized_keys == [_PLATFORM_KEY]
    assert out.applied_immediately is False
    assert env.pve.updates == [{"sshkeys": quote(_PLATFORM_KEY, safe="")}]
    assert "removed" in env.audits[0]["details"]


def test_remove_authorized_key_option_prefixed_keeps_siblings(
    env: SimpleNamespace,
) -> None:
    # 帶選項前綴的行要刪得掉，且只刪送來的那一行：同前綴的其他金鑰、
    # 以及同「類型 + base64」但選項／註解不同的行都要保留
    first = 'from="10.0.0.0/8" ssh-ed25519 AAAAone alice@laptop'
    sibling = 'from="10.0.0.0/8" ssh-ed25519 AAAAtwo bob@laptop'
    same_key_other_options = "ssh-ed25519 AAAAone alice@other"
    env.pve.config = {
        "sshkeys": quote(
            "\n".join([_PLATFORM_KEY, first, sibling, same_key_other_options]),
            safe="",
        )
    }
    out = svc.remove_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_qemu(),
        user_id=uuid.uuid4(),
        public_key=first,
    )
    assert out.authorized_keys == [_PLATFORM_KEY, sibling, same_key_other_options]
    assert env.pve.updates == [
        {"sshkeys": quote("\n".join(out.authorized_keys), safe="")}
    ]


def test_remove_authorized_key_same_identity_different_line_keeps_other(
    env: SimpleNamespace,
) -> None:
    # 兩行「類型 + base64」相同、註解不同：刪其中一行不能連帶刪掉另一行
    other = "ssh-rsa AAAAuser bob@laptop"
    env.pve.config = {
        "sshkeys": quote(f"{_PLATFORM_KEY}\n{_USER_KEY}\n{other}", safe="")
    }
    out = svc.remove_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_qemu(),
        user_id=uuid.uuid4(),
        public_key=_USER_KEY,
    )
    assert out.authorized_keys == [_PLATFORM_KEY, other]


def test_remove_authorized_key_same_identity_running_guest_deletes_only_exact_line(
    env: SimpleNamespace,
) -> None:
    # 清單上仍留著同「類型 + base64」的另一行時，guest 清理只刪送來的那一行，
    # 不可依金鑰本體把另一行一起刪掉。
    other = "ssh-rsa AAAAuser bob@laptop"
    env.pve.config = {
        "ciuser": "student",
        "ide2": "local:vm-150-cloudinit",
        "sshkeys": quote(f"{_PLATFORM_KEY}\n{_USER_KEY}\n{other}", safe=""),
    }
    exec_calls: list[Any] = []
    env.guest.ping_qemu_agent = lambda node, vmid: True  # type: ignore[attr-defined]
    env.guest.exec_qemu = lambda node, vmid, command, **kw: (  # type: ignore[attr-defined]
        exec_calls.append(command),
        (0, "", ""),
    )[1]
    out = svc.remove_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_qemu("running"),
        user_id=uuid.uuid4(),
        public_key=_USER_KEY,
    )
    assert out.authorized_keys == [_PLATFORM_KEY, other]
    assert out.message == svc._keys_message(False)
    assert len(exec_calls) == 1
    script = exec_calls[0][-1]
    assert "grep -vxF" in script
    assert _USER_KEY in script
    assert other not in script


def test_remove_authorized_key_identity_match_but_line_differs_is_not_found(
    env: SimpleNamespace,
) -> None:
    # 整行不同就找不到，不可依「類型 + base64」誤刪清單上的另一行
    env.pve.config = {"sshkeys": quote(f"{_PLATFORM_KEY}\n{_USER_KEY}", safe="")}
    with pytest.raises(NotFoundError):
        svc.remove_authorized_key(
            session=_FakeSession(),  # type: ignore[arg-type]
            vmid=150,
            resource_info=_qemu(),
            user_id=uuid.uuid4(),
            public_key="ssh-rsa AAAAuser other-comment",
        )
    assert env.pve.updates == []


def test_remove_authorized_key_other_types(env: SimpleNamespace) -> None:
    for key in [
        "ssh-dss AAAAdss user@host",
        "ssh-rsa-cert-v01@openssh.com AAAACert user@host",
        'command="echo hi" ssh-ed25519 AAAAkey user@host',
    ]:
        env.pve.config = {"sshkeys": quote(f"{_PLATFORM_KEY}\n{key}", safe="")}
        env.pve.updates.clear()
        out = svc.remove_authorized_key(
            session=_FakeSession(),  # type: ignore[arg-type]
            vmid=150,
            resource_info=_qemu(),
            user_id=uuid.uuid4(),
            public_key=key,
        )
        assert out.authorized_keys == [_PLATFORM_KEY]


def test_remove_authorized_key_platform_variant_still_rejected(
    env: SimpleNamespace,
) -> None:
    # 平台金鑰以「類型 + base64」擋下，換個註解或選項也不能繞過
    with pytest.raises(BadRequestError):
        svc.remove_authorized_key(
            session=_FakeSession(),  # type: ignore[arg-type]
            vmid=150,
            resource_info=_qemu(),
            user_id=uuid.uuid4(),
            public_key="ssh-ed25519 AAAAplatform other-comment",
        )


def test_remove_authorized_key_lxc_option_prefixed(env: SimpleNamespace) -> None:
    target = 'from="10.0.0.0/8" ssh-ed25519 AAAAone alice@laptop'
    sibling = 'from="10.0.0.0/8" ssh-ed25519 AAAAtwo bob@laptop'
    env.guest.results = [
        (0, f"{_PLATFORM_KEY}\n{target}\n{sibling}\n", ""),
        (0, "", ""),
    ]
    out = svc.remove_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_lxc(),
        user_id=uuid.uuid4(),
        public_key=target,
    )
    assert out.authorized_keys == [_PLATFORM_KEY, sibling]
    assert out.applied_immediately is True


def test_remove_authorized_key_qemu_no_remaining_identity_cleans_guest_by_base64(
    env: SimpleNamespace,
) -> None:
    # 剩餘清單已沒有這把金鑰時，guest 內選項或註解不同的同金鑰行也要刪，
    # 不能只刪與 PVE 清單完全相同的那一行，否則舊金鑰仍能登入。
    env.pve.config = {
        "ciuser": "student",
        "ide2": "local:vm-150-cloudinit",
        "sshkeys": quote(f"{_PLATFORM_KEY}\n{_USER_KEY}", safe=""),
    }
    exec_calls: list[Any] = []
    env.guest.ping_qemu_agent = lambda node, vmid: True  # type: ignore[attr-defined]
    env.guest.exec_qemu = lambda node, vmid, command, **kw: (  # type: ignore[attr-defined]
        exec_calls.append(command),
        (0, "", ""),
    )[1]
    out = svc.remove_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_qemu("running"),
        user_id=uuid.uuid4(),
        public_key=_USER_KEY,
    )
    assert out.authorized_keys == [_PLATFORM_KEY]
    assert out.message == svc._keys_message(False)
    assert len(exec_calls) == 1
    script = exec_calls[0][-1]
    assert "AAAAuser" in script
    assert _USER_KEY not in script
    assert "grep -vxF" not in script
    assert "awk" in script
    assert "$(i + 1) == b64" in script


def test_regenerate_ssh_key_qemu_no_remaining_old_key_cleans_guest_by_base64(
    env: SimpleNamespace,
) -> None:
    # 換金鑰後舊平台金鑰已不在剩餘清單，guest 內任何寫法相同的同金鑰行
    # 都要以 base64 清掉，不只刪 PVE 清單上的那一整行。
    env.pve.config = {
        "ciuser": "student",
        "ide2": "local:vm-150-cloudinit",
        "sshkeys": quote(f"{_PLATFORM_KEY}\n{_USER_KEY}", safe=""),
    }
    exec_calls: list[Any] = []
    env.guest.ping_qemu_agent = lambda node, vmid: True  # type: ignore[attr-defined]
    env.guest.exec_qemu = lambda node, vmid, command, **kw: (  # type: ignore[attr-defined]
        exec_calls.append(command),
        (0, "", ""),
    )[1]
    out = svc.regenerate_ssh_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_qemu("running"),
        user_id=uuid.uuid4(),
    )
    assert out.ssh_public_key == _NEW_PUBLIC
    assert out.message == svc._keys_message(False)
    assert len(exec_calls) == 1
    script = exec_calls[0][-1]
    assert "AAAAplatform" in script
    assert _PLATFORM_KEY not in script
    assert "grep -vxF" not in script
    assert "awk" in script
    assert "$(i + 1) == b64" in script


def test_remove_authorized_key_qemu_remaining_same_identity_option_prefixed_exact_only(
    env: SimpleNamespace,
) -> None:
    # 剩餘清單仍有同「類型 + base64」的另一行時，只刪送來的那一行，
    # 即使送來的行帶選項前綴，guest 清理也維持整行比對。
    first = 'from="10.0.0.0/8" ssh-ed25519 AAAAone alice@laptop'
    other = "ssh-ed25519 AAAAone alice@other"
    env.pve.config = {
        "ciuser": "student",
        "ide2": "local:vm-150-cloudinit",
        "sshkeys": quote(f"{_PLATFORM_KEY}\n{first}\n{other}", safe=""),
    }
    exec_calls: list[Any] = []
    env.guest.ping_qemu_agent = lambda node, vmid: True  # type: ignore[attr-defined]
    env.guest.exec_qemu = lambda node, vmid, command, **kw: (  # type: ignore[attr-defined]
        exec_calls.append(command),
        (0, "", ""),
    )[1]
    out = svc.remove_authorized_key(
        session=_FakeSession(),  # type: ignore[arg-type]
        vmid=150,
        resource_info=_qemu("running"),
        user_id=uuid.uuid4(),
        public_key=first,
    )
    assert out.authorized_keys == [_PLATFORM_KEY, other]
    assert len(exec_calls) == 1
    script = exec_calls[0][-1]
    assert "grep -vxF" in script
    assert first in script
    assert other not in script


def test_guest_remove_key_by_base64_script_treats_base64_as_plain_text() -> None:
    # base64 含有正規表示式的特殊字元時也要照字面比對：以欄位相等判斷，
    # 不用正規表示式或 grep，且註解行與非金鑰行不可被刪。
    base64_value = "AAAAB3NzaC1yc2EAAAADAQABAAABAQC+abc/def=="
    script = svc._guest_remove_key_by_base64_script("student", base64_value)
    assert base64_value in script
    assert 'awk -v b64="$KEY_B64"' in script
    assert "$(i + 1) == b64" in script
    assert "grep" not in script
    assert 'substr($0, 1, 1) == "#"' in script
    assert "ssh-ed25519" in script
    assert "ssh-rsa" in script


def test_qemu_remove_guest_keys_config_read_error_logs_error(
    env: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    # 讀不到設定時清理沒做成，呼叫端會明確告知使用者手動處理，
    # 但例外本身要以 ERROR 記錄，不能只記 WARNING。
    def _boom(*_args: Any, **_kw: Any) -> Any:
        raise RuntimeError("pve unreachable")

    env.pve.get_config = _boom  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger=svc.__name__):
        assert (
            svc._qemu_remove_guest_keys(
                _qemu("running"), 150, [_USER_KEY], remaining_keys=[]
            )
            is False
        )
    assert any(
        record.levelno == logging.ERROR
        and "cannot read config for guest key cleanup" in record.getMessage()
        for record in caplog.records
    )


def test_qemu_remove_guest_keys_ping_error_logs_error(
    env: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    # guest agent ping 拋出例外時同樣要以 ERROR 記錄，並回傳清理沒做成。
    env.pve.config = {"ciuser": "student", "ide2": "local:vm-150-cloudinit"}

    def _ping_boom(node: str, vmid: int) -> bool:
        raise RuntimeError("agent timeout")

    env.guest.ping_qemu_agent = _ping_boom  # type: ignore[attr-defined]
    with caplog.at_level(logging.ERROR, logger=svc.__name__):
        assert (
            svc._qemu_remove_guest_keys(
                _qemu("running"), 150, [_USER_KEY], remaining_keys=[]
            )
            is False
        )
    assert any(
        record.levelno == logging.ERROR
        and "guest agent ping failed" in record.getMessage()
        for record in caplog.records
    )


def test_qemu_remove_guest_keys_exec_error_logs_error(
    env: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    # 送出清理指令拋出例外時同樣要以 ERROR 記錄，並回傳清理沒做成。
    env.pve.config = {"ciuser": "student", "ide2": "local:vm-150-cloudinit"}
    env.guest.ping_qemu_agent = lambda node, vmid: True  # type: ignore[attr-defined]

    def _exec_boom(node: str, vmid: int, command: Any, **_kw: Any) -> Any:
        raise RuntimeError("exec failed")

    env.guest.exec_qemu = _exec_boom  # type: ignore[attr-defined]
    with caplog.at_level(logging.ERROR, logger=svc.__name__):
        assert (
            svc._qemu_remove_guest_keys(
                _qemu("running"), 150, [_USER_KEY], remaining_keys=[]
            )
            is False
        )
    assert any(
        record.levelno == logging.ERROR
        and "guest key cleanup failed" in record.getMessage()
        for record in caplog.records
    )
