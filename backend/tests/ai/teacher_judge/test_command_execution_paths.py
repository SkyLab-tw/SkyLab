"""Command paths are validated without resolving them against a directory."""

import json
import os
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.ai.teacher_judge.automation_support import get_script_generation_blockers
from app.ai.teacher_judge.deterministic_compiler import (
    CheckPlanContractError,
    compile_check_plan,
    missing_execution_location,
)
from app.ai.teacher_judge.schemas import TeacherJudgeRubricAnalysis
from app.ai.teacher_judge.script_policy import check_script_policy


def analysis_for(argv):
    return TeacherJudgeRubricAnalysis(items=[{
        "id": "item", "title": "Command evidence", "target_node_key": "linux",
        "detectable": "auto", "judgement_mode": "teacher", "detection_method": "Collect evidence",
        "check_steps": [{
            "id": "step", "title": "Collect evidence",
            "collector": {"type": "command", "argv": argv},
        }],
    }])


@pytest.mark.parametrize("argv", [
    ["pip3", "list", "--path", "relative"],
    ["pip3", "list", "--path=relative"],
    ["pip3", "show", "requests", "--cert", "relative"],
    ["nginx", "-t", "-c", "relative"],
    ["nginx", "-t", "-p", "relative"],
    ["openssl", "x509", "-in", "relative", "-noout"],
    ["openssl", "x509", "--in", "relative", "-noout"],
    ["openssl", "verify", "relative"],
    ["openssl", "verify", "-CAfile", "relative", "/srv/cert.pem"],
    ["ssh-keygen", "-lfrelative"],
    ["date", "--reference=relative"],
    ["date", "-frelative"],
    ["find", "/srv", "-newer", "relative"],
    ["find", "-files0-from", "relative", "-name", "*.py"],
    ["journalctl", "--directory=relative", "-n", "20"],
    ["journalctl", "--file", "relative"],
    ["systemctl", "--root=relative", "is-enabled", "nginx"],
    ["curl", "--cacert", "relative", "http://localhost"],
    ["git", "-C", "relative", "status"],
    ["git", "-Crelative", "status"],
    ["git", "config", "--file=relative", "--list"],
    ["git", "-C", "/srv", "status", "relative"],
    ["git", "-C", "/srv", "ls-files", "relative"],
    ["git", "diff", "--no-index", "/srv/first", "relative"],
    ["docker", "compose", "--file", "relative", "config"],
    ["docker", "compose", "config", "--env-file=relative", "--project-directory=/srv"],
    ["npm", "list", "--prefix=relative"],
    ["grep", "--exclude-from=relative", "passed", "/srv/results.txt"],
    ["diff", "--exclude-from", "relative", "/srv/a", "/srv/b"],
    ["sort", "-Trelative", "/srv/results.txt"],
    ["xmllint", "--schema", "relative", "/srv/results.xml"],
    ["strings", "-n", "8", "relative"],
    ["od", "-An", "-N", "20", "relative"],
    ["hexdump", "-n", "20", "relative"],
    ["column", "-s", ",", "relative"],
    ["df", "relative"],
    ["df", "--output", "relative"],
    ["getcap", "-r", "relative"],
    ["test", "/srv/a", "-nt", "relative"],
    ["lsof", "-p", "123", "relative"],
    ["lsof", "+D", "relative"],
    ["lsblk", "-o", "NAME,SIZE", "relative"],
    ["lscpu", "--sysroot=relative"],
    ["dig", "-frelative"],
    ["ss", "-Frelative"],
    ["lspci", "-Frelative"],
    ["lsusb", "-Drelative"],
    ["curl", "-H", "@relative", "http://localhost"],
    ["curl", "--write-out=@relative", "http://localhost"],
    ["java", "-jar", "relative"],
    ["java", "-cp", "relative", "Main"],
    ["ruby", "-Irelative", "/srv/main.rb"],
    ["perl", "-Irelative", "/srv/main.pl"],
    ["rpm", "-qip", "relative"],
    ["mysql", "--version", "--socket=relative"],
    ["openssl", "x509", "-in", "/srv/cert.pem", "-rand", "/srv/random:relative"],
    ["openssl", "x509", "-in", "/srv/cert.pem", "-passin", "file:relative"],
    ["ruby", "-I/srv/lib:relative", "/srv/main.rb"],
])
def test_relative_path_options_block_readiness_and_compilation(argv):
    original = deepcopy(argv)
    relative = analysis_for(argv)
    blockers = get_script_generation_blockers(relative, [], require_typed_plan=True)
    assert blockers[0]["status"] == "missing_info"
    assert any("relative" in gap for gap in blockers[0]["missing_information"])
    with pytest.raises(CheckPlanContractError):
        compile_check_plan(relative, target_node_key="linux")
    assert argv == original

    absolute_argv = [arg.replace("relative", "/srv/evidence") for arg in argv]
    absolute = analysis_for(absolute_argv)
    assert get_script_generation_blockers(absolute, [], require_typed_plan=True) == []
    script, policy, _, plan = compile_check_plan(absolute, target_node_key="linux")
    assert policy["approved"] is True
    plan_argv = plan["items"][0]["check_steps"][0]["collector"]["argv"]
    if absolute_argv[0] == "git":
        # git 指令由編譯器注入 -c safe.directory=…，其餘部分保持原樣
        assert plan_argv[1] == "-c"
        assert plan_argv[2].startswith("safe.directory=")
        assert plan_argv[3:] == absolute_argv[1:]
    else:
        assert plan_argv == absolute_argv
    assert "cwd=" not in script


@pytest.mark.parametrize("argv", [
    ["git", "status"],
    ["git", "log", "-1"],
    ["docker", "compose", "config"],
    ["docker", "compose", "ps"],
    ["npm", "list"],
    ["npm", "ls"],
    ["grep", "-r", "passed"],
    ["ssh-keygen", "-l"],
    ["java", "Main"],
])
def test_implicit_directory_or_default_key_requires_explicit_location(argv):
    assert missing_execution_location({"type": "command", "argv": argv})
    with pytest.raises(CheckPlanContractError):
        compile_check_plan(analysis_for(argv), target_node_key="linux")


@pytest.mark.parametrize("argv", [
    ["python3", "--version"],
    ["systemctl", "is-active", "nginx"],
    ["journalctl", "-u", "nginx", "-n", "20"],
    ["pip3", "show", "requests"],
    ["pip3", "list"],
    ["git", "--version"],
    ["git", "-C", "/srv/project", "status"],
    ["git", "config", "--global", "--list"],
    ["git", "diff", "--no-index", "/srv/first", "/srv/second"],
    ["docker", "ps"],
    ["docker", "compose", "version"],
    ["docker", "compose", "--project-directory", "/srv", "config"],
    ["npm", "list", "--global"],
    ["npm", "view", "@scope/package", "version"],
    ["find", "/srv", "-name", "*.py", "-newermt", "2026-01-01"],
    ["grep", "--include=*.py", "passed", "/srv/results.txt"],
    ["jq", "--arg", "name", "student", ".name", "/srv/results.json"],
    ["python3", "/srv/main.py", "student-name", "42"],
    ["java", "-version"],
    ["java", "/srv/Main.java", "input.java", "-cp", "student-option"],
    ["java", "-jar", "/srv/app:1.jar", "input.jar"],
    ["lsof", "-i", ":80"],
    ["lsof", "+D", "/srv/project"],
    ["dig", "-t", "A", "example.org"],
    ["curl", "-H", "X-Trace: sample", "http://localhost"],
    ["apt", "show", "nginx:amd64"],
    ["apt-cache", "show", "nginx:amd64"],
    ["apt", "list", "libc6:amd64"],
    ["apt", "list", "nginx/stable"],
    ["dnf", "list", "kernel-1:5.0"],
])
def test_non_path_values_and_independent_queries_are_not_mistaken_for_paths(argv):
    assert missing_execution_location({"type": "command", "argv": argv}) == []
    _, policy, _, _ = compile_check_plan(analysis_for(argv), target_node_key="linux")
    assert policy["approved"] is True


@pytest.mark.parametrize("argv", [
    ["apt", "show", "/srv/pkg"],
    ["apt", "show", "./pkg"],
    ["pip", "show", "./pkg"],
    ["dnf", "list", "http://10.0.0.5/x"],
    ["npm", "view", "user/repo"],
    ["npm", "view", "pkg:1.0"],
])
def test_package_positionals_reject_urls_paths_and_npm_colon_or_slash(argv):
    with pytest.raises(CheckPlanContractError):
        compile_check_plan(analysis_for(argv), target_node_key="linux")


@pytest.mark.parametrize("argv", [
    ["git", "-C", "/srv/project", "reset", "--hard"],
    ["docker", "compose", "--project-directory", "/srv", "up"],
    ["docker", "compose", "--file", "/srv/compose.yml", "config", "--output=/srv/out"],
])
def test_explicit_directory_cannot_bypass_command_authorization(argv):
    with pytest.raises(CheckPlanContractError):
        compile_check_plan(analysis_for(argv), target_node_key="linux")


@pytest.mark.parametrize("argv", [
    ["git", "-C=/srv/project", "status"],
    ["nginx", "-t", "-c=/srv/nginx.conf"],
    ["docker", "compose", "-f=/srv/compose.yml", "config"],
    ["java", "-cp=/srv/classes", "Main"],
])
def test_short_option_equals_does_not_disguise_a_relative_value(argv):
    assert missing_execution_location({"type": "command", "argv": argv})
    with pytest.raises(CheckPlanContractError):
        compile_check_plan(analysis_for(argv), target_node_key="linux")


def test_git_scope_executes_from_an_unrelated_directory(tmp_path):
    git = shutil.which("git")
    if git is None:
        pytest.skip("Git is required for the local execution check")
    repository = tmp_path / "student project"
    repository.mkdir()
    subprocess.run([git, "init", "-q", str(repository)], check=True, capture_output=True)
    unrelated = tmp_path / "managed-runtime"
    unrelated.mkdir()
    script, _, _, _ = compile_check_plan(
        analysis_for(["git", "-C", str(repository), "rev-parse", "--show-toplevel"]),
        target_node_key="linux",
    )
    script_path = unrelated / "script.py"
    script_path.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script_path)], cwd=unrelated,
        check=True, capture_output=True, text=True, timeout=10,
    )
    check = json.loads(result.stdout)["checks"][0]
    raw = json.loads(check["raw"])
    assert Path(raw["stdout"].strip()) == repository
    # 編譯器注入 -c safe.directory=…，以 root 執行時非 root 擁有的儲存庫
    # 才不會被 dubious ownership 拒絕
    assert raw["argv"] == [
        "git", "-c", "safe.directory=*", "-C", str(repository),
        "rev-parse", "--show-toplevel",
    ]


@pytest.mark.parametrize("scope", ["root", "subdir"])
def test_git_safe_directory_wildcard_handles_different_owner(tmp_path, scope):
    git = shutil.which("git")
    if git is None:
        pytest.skip("Git is required for the local execution check")
    repository = tmp_path / "student project"
    repository.mkdir()
    subprocess.run([git, "init", "-q", str(repository)], check=True, capture_output=True)
    subdir = repository / "src"
    subdir.mkdir()
    unrelated = tmp_path / "managed-runtime"
    unrelated.mkdir()
    scope_path = repository if scope == "root" else subdir
    script, _, _, _ = compile_check_plan(
        analysis_for(["git", "-C", str(scope_path), "rev-parse", "--show-toplevel"]),
        target_node_key="linux",
    )
    script_path = unrelated / "script.py"
    script_path.write_text(script, encoding="utf-8")
    env = {**os.environ, "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
    result = subprocess.run(
        [sys.executable, str(script_path)], cwd=unrelated,
        capture_output=True, text=True, timeout=10, env=env,
    )
    assert result.returncode == 0, result.stderr
    check = json.loads(result.stdout)["checks"][0]
    raw = json.loads(check["raw"])
    assert raw["returncode"] == 0
    assert Path(raw["stdout"].strip()) == repository
    assert raw["argv"] == [
        "git", "-c", "safe.directory=*", "-C", str(scope_path),
        "rev-parse", "--show-toplevel",
    ]


def test_git_check_script_passes_script_policy():
    script, policy, _, _ = compile_check_plan(
        analysis_for(["git", "-C", "/srv/project", "status"]),
        target_node_key="linux",
    )
    assert policy["approved"] is True
    assert check_script_policy(script)["approved"] is True


def _load_generated_script_namespace(script):
    namespace = {"__name__": "generated_script"}
    exec(script, namespace)
    return namespace


def _make_fake_git(fake_bin):
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text(
        "#!/bin/sh\n"
        "if [ -n \"$SUDO_UID\" ]; then\n"
        "  echo \"SUDO_UID=$SUDO_UID\"\n"
        "else\n"
        "  echo \"SUDO_UID_UNSET\"\n"
        "fi\n"
        "echo \"ARGV:$*\"\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)


def _repo_owner_fake_stat(repo, owner_uid, *, git_dirs=None):
    """假的 os.stat：只有 git_dirs（預設 repo 本身）含有 .git，其餘目錄 stat 回 owner_uid。"""
    def fake_stat(path):
        path_str = str(path)
        if path_str.endswith(".git"):
            if os.path.dirname(path_str) in (git_dirs if git_dirs is not None else {str(repo)}):
                return SimpleNamespace(st_uid=owner_uid)
            raise OSError(f"no .git at {path_str}")
        return SimpleNamespace(st_uid=owner_uid)
    return fake_stat


@pytest.mark.skipif(os.name != "posix", reason="fork 只在 POSIX 執行端使用")
@pytest.mark.parametrize("owner_uid", [1000, 0])
def test_git_sets_sudo_uid_for_non_root_repo_owner(tmp_path, monkeypatch, owner_uid):
    """以 root 執行時，儲存庫擁有者不是 root 才帶 SUDO_UID 給子程序。"""
    fake_bin = tmp_path / "bin"
    _make_fake_git(fake_bin)
    repository = tmp_path / "student project"
    repository.mkdir()
    monkeypatch.setenv(
        "PATH", str(fake_bin) + os.pathsep + os.environ.get("PATH", "")
    )
    monkeypatch.delenv("SUDO_UID", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(
        os, "stat", _repo_owner_fake_stat(repository, owner_uid)
    )
    script, _, _, _ = compile_check_plan(
        analysis_for(["git", "-C", str(repository), "status"]),
        target_node_key="linux",
    )
    namespace = _load_generated_script_namespace(script)
    # 編譯器注入的 -c safe.directory=* 也要保留
    result = namespace["run_command"](
        ["git", "-c", "safe.directory=*", "-C", str(repository), "status"], timeout=10
    )
    assert result["returncode"] == 0, result
    if owner_uid:
        assert f"SUDO_UID={owner_uid}" in result["stdout"]
    else:
        assert "SUDO_UID_UNSET" in result["stdout"]
    assert "ARGV:-c safe.directory=* -C" in result["stdout"]


@pytest.mark.skipif(os.name != "posix", reason="fork 只在 POSIX 執行端使用")
def test_git_config_read_also_uses_sudo_uid(tmp_path, monkeypatch):
    """git config 讀取也要帶 SUDO_UID，否則舊版 git 會誤判沒有設定。"""
    fake_bin = tmp_path / "bin"
    _make_fake_git(fake_bin)
    repository = tmp_path / "student project"
    repository.mkdir()
    monkeypatch.setenv(
        "PATH", str(fake_bin) + os.pathsep + os.environ.get("PATH", "")
    )
    monkeypatch.delenv("SUDO_UID", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(os, "stat", _repo_owner_fake_stat(repository, 1000))
    script, _, _, _ = compile_check_plan(
        analysis_for(["git", "-C", str(repository), "config", "--get", "remote.origin.url"]),
        target_node_key="linux",
    )
    namespace = _load_generated_script_namespace(script)
    result = namespace["run_command"](
        [
            "git", "-c", "safe.directory=*", "-C", str(repository),
            "config", "--get", "remote.origin.url",
        ],
        timeout=10,
    )
    assert result["returncode"] == 0, result
    assert "SUDO_UID=1000" in result["stdout"]
    assert "config --get remote.origin.url" in result["stdout"]


def test_git_repo_owner_uid_finds_repo_root(tmp_path, monkeypatch):
    """找擁有者：從 -C／--git-dir／--work-tree 往上找第一個含 .git 的目錄。"""
    repository = tmp_path / "project"
    subdir = repository / "src" / "deep"
    subdir.mkdir(parents=True)
    script, _, _, _ = compile_check_plan(
        analysis_for(["git", "-C", str(repository), "status"]),
        target_node_key="linux",
    )
    namespace = _load_generated_script_namespace(script)
    owner_uid = namespace["_git_repo_owner_uid"]
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(os, "stat", _repo_owner_fake_stat(repository, 1000))
    assert owner_uid(["git", "-C", str(repository), "status"]) == 1000
    assert owner_uid(["git", f"-C{repository}", "status"]) == 1000
    assert owner_uid(["git", "-C", str(subdir), "status"]) == 1000
    assert owner_uid(["git", "--git-dir=" + str(repository), "status"]) == 1000
    assert owner_uid(["git", "--work-tree", str(subdir), "status"]) == 1000
    # 找不到 .git 時用指定的路徑本身
    monkeypatch.setattr(
        os, "stat", _repo_owner_fake_stat(repository, 1000, git_dirs=set())
    )
    assert owner_uid(["git", "-C", str(subdir), "status"]) == 1000
    # 不是 root、不是 git、路徑不存在時回傳 None，照原本執行讓 git 自己回報
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    assert owner_uid(["git", "-C", str(repository), "status"]) is None
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    assert owner_uid(["ls", str(repository)]) is None
    def _missing(path):
        raise OSError("missing")
    monkeypatch.setattr(os, "stat", _missing)
    assert owner_uid(["git", "-C", str(repository), "status"]) is None






