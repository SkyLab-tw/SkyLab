"""a TOFU save must not resurrect host keys removed by forget_host_key."""

from __future__ import annotations

import io
import os
from pathlib import Path

import paramiko
import pytest
import yaml

from app.infrastructure.ssh import client as ssh_client_module
from app.infrastructure.ssh import forget_host_key, generate_ed25519_keypair


def _public_key() -> paramiko.PKey:
    pem, _ = generate_ed25519_keypair()
    return paramiko.Ed25519Key.from_private_key(io.StringIO(pem))


def test_tofu_save_keeps_concurrently_forgotten_host_removed(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "known_hosts"
    monkeypatch.setenv("SSH_KNOWN_HOSTS_FILE", str(path))

    old_key = _public_key()
    seeded = paramiko.HostKeys()
    seeded.add("10.10.0.5", old_key.get_name(), old_key)
    seeded.save(str(path))

    # A connection starts and loads the file (which still has 10.10.0.5) ...
    client = paramiko.SSHClient()
    ssh_client_module._configure_host_key_verification(client)
    assert client.get_host_keys().lookup("10.10.0.5") is not None

    # ... meanwhile the VM is deleted and its IP released.
    forget_host_key("10.10.0.5")

    # The in-flight client then meets a first-contact host and saves it.
    new_key = _public_key()
    policy = client._policy
    policy.missing_host_key(client, "10.10.0.9", new_key)

    on_disk = paramiko.HostKeys(str(path))
    assert on_disk.lookup("10.10.0.9") is not None
    assert on_disk.lookup("10.10.0.5") is None
    # The current connection still knows the new host.
    assert client.get_host_keys().lookup("10.10.0.9") is not None


def test_default_path_prefers_shared_volume_dir(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """容器裡預設路徑要落在 backend 與 worker 共掛的 volume 目錄，
    兩邊才共用同一份 known_hosts。"""
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.delenv("SSH_KNOWN_HOSTS_FILE", raising=False)
    monkeypatch.setattr(ssh_client_module, "_SHARED_KNOWN_HOSTS_DIR", str(shared))

    assert ssh_client_module._known_hosts_file() == str(
        shared / "skylab_known_hosts"
    )
    assert (shared / "skylab_known_hosts").exists()


def test_env_var_overrides_shared_volume_default(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    custom = tmp_path / "custom_known_hosts"
    monkeypatch.setenv("SSH_KNOWN_HOSTS_FILE", str(custom))
    monkeypatch.setattr(ssh_client_module, "_SHARED_KNOWN_HOSTS_DIR", str(shared))

    assert ssh_client_module._known_hosts_file() == str(custom)


def test_default_path_falls_back_to_home_when_shared_dir_missing(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.delenv("SSH_KNOWN_HOSTS_FILE", raising=False)
    monkeypatch.setattr(
        ssh_client_module,
        "_SHARED_KNOWN_HOSTS_DIR",
        str(tmp_path / "no-such-dir"),
    )
    monkeypatch.setattr(os.path, "expanduser", lambda _p: str(home))

    assert ssh_client_module._known_hosts_file() == str(
        home / ".ssh" / "skylab_known_hosts"
    )


def test_file_lock_excludes_second_opener(tmp_path) -> None:
    """檔案鎖是按開啟描述子（行程）計的：第一個持有者鎖住時，
    第二個開啟者（另一個行程）拿不到，釋放後才拿得到。"""
    path = tmp_path / "known_hosts"
    fd1 = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fd2 = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        assert ssh_client_module._try_lock_file(fd1) is True
        assert ssh_client_module._try_lock_file(fd2) is False
        ssh_client_module._unlock_file(fd1)
        assert ssh_client_module._try_lock_file(fd2) is True
        ssh_client_module._unlock_file(fd2)
    finally:
        os.close(fd1)
        os.close(fd2)


def test_acquire_file_lock_times_out_while_held(tmp_path) -> None:
    path = tmp_path / "known_hosts"
    fd1 = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fd2 = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        ssh_client_module._acquire_file_lock(fd1, timeout=5)
        with pytest.raises(TimeoutError):
            ssh_client_module._acquire_file_lock(fd2, timeout=0.2)
        ssh_client_module._unlock_file(fd1)
        ssh_client_module._acquire_file_lock(fd2, timeout=5)
        ssh_client_module._unlock_file(fd2)
    finally:
        os.close(fd1)
        os.close(fd2)


def test_writes_leave_no_temp_files(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """原子寫入（暫存檔＋os.replace）不該留下暫存檔，
    且寫完的 known_hosts 仍可正常讀回。"""
    path = tmp_path / "known_hosts"
    monkeypatch.setenv("SSH_KNOWN_HOSTS_FILE", str(path))
    ssh_client_module._known_hosts_file()

    key = _public_key()
    policy = ssh_client_module._TrustOnFirstUsePolicy(str(path))
    policy.missing_host_key(paramiko.SSHClient(), "10.10.0.7", key)
    assert paramiko.HostKeys(str(path)).lookup("10.10.0.7") is not None

    forget_host_key("10.10.0.7")
    assert paramiko.HostKeys(str(path)).lookup("10.10.0.7") is None

    assert not [
        entry
        for entry in tmp_path.iterdir()
        if entry.name.startswith(".skylab_known_hosts.")
    ]


def test_compose_mounts_same_named_volume_at_shared_dir_for_backend_and_worker() -> None:
    """預設路徑賴著 compose 把同一個具名 volume 掛在 /app/data 給
    backend 與 worker；兩邊掛的不一樣，known_hosts 又會各自一份。"""
    compose = yaml.safe_load(
        (Path(__file__).resolve().parents[3] / "docker-compose.yml").read_text(
            encoding="utf-8"
        )
    )
    declared = compose["volumes"]

    def _mount_name(service: str) -> str:
        for entry in compose["services"][service].get("volumes", []):
            name, target, *options = entry.split(":")
            if (
                target == ssh_client_module._SHARED_KNOWN_HOSTS_DIR
                and name in declared
                and options != ["ro"]
            ):
                return name
        raise AssertionError(f"{service} 沒有以可寫方式掛 volume 到 shared 目錄")

    assert _mount_name("backend") == _mount_name("worker")
