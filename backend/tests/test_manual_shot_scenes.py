"""manual-shots 場景假資料與真實後端／語系的契約回歸測試：

- 用 ``_run_node`` 實際執行 mocks 或場景的 ``mocks``，檢查回應內容
  （例如 overview 的 series、batchJobs 的 spec、節點部分更新）。
- 場景裡用到的英／中文字要跟語系檔的值一致，否則重拍時
  getByRole 找不到按鈕或欄位。
- 假資料的欄位要跟後端 schema 或登記表一致（排程任務清單、
  ``SpecChangeType`` 的 ``expiry``）。
- 每個場景的 ``sections`` 陣列長度要等於英文手冊「Step by step」
  底下的小節數，沿用 ``lib/manual.mjs`` 的 ``parsePage`` 算法。

這些檢查不需要資料庫、瀏覽器或前端建置。場景的截圖順序與
框選細節不在這裡逐行比對，那些在實際拍圖時就會知道。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCENES = ROOT / "website" / "scripts" / "manual-shots" / "scenes"
LOCALES = ROOT / "frontend" / "src" / "locales"


def _scene(name: str) -> str:
    return (SCENES / name).read_text(encoding="utf-8")


def _manual_text(lang: str, name: str) -> str:
    folder = (
        ROOT / "website" / "manual"
        if lang == "en"
        else ROOT / "website" / "zh-TW" / "manual"
    )
    return (folder / name).read_text(encoding="utf-8")


def _locale(lang: str, name: str) -> dict:
    return json.loads((LOCALES / lang / name).read_text(encoding="utf-8"))


def _run_node(script: str) -> str:
    node = shutil.which("node")
    assert node, "需要 node 執行 manual-shots 的假後端"
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


# ── monitoring TASKS 與 coordinator 登記一致 ────────────────────────────────────


def test_monitoring_tasks_match_coordinator_registration() -> None:
    text = _scene("monitoring.mjs")
    match = re.search(r"const TASKS = \[(.*?)\];", text, re.DOTALL)
    assert match, "monitoring.mjs 找不到 TASKS 清單"
    tasks = re.findall(r'"([^"]+)"', match.group(1))

    coordinator = (
        ROOT / "backend" / "app" / "services" / "scheduling" / "coordinator.py"
    ).read_text(encoding="utf-8")
    start = coordinator.index("async def run_scheduler")
    end = coordinator.index("\ndef reap_stale_batch_jobs_task", start)
    registered = re.findall(r'name="([^"]+)"', coordinator[start:end])

    assert registered, "coordinator.py 的 run_scheduler 找不到 ScheduledTask 登記"
    assert tasks == registered, (
        f"monitoring TASKS 與 run_scheduler 登記不一致："
        f"少 {sorted(set(registered) - set(tasks))}，多 {sorted(set(tasks) - set(registered))}"
    )


# ── my-requests 延期規格調整用後端 SpecChangeType 的 expiry ────────────────────────────────────


def test_my_requests_expiry_change_uses_backend_enum_value() -> None:
    text = _scene("my-requests.mjs")
    assert 'change_type: "extend"' not in text

    scr04 = re.search(r'id: "scr-04".*?change_type: "([^"]+)"', text, re.DOTALL)
    assert scr04, "my-requests.mjs 找不到 scr-04 的 change_type"
    assert scr04.group(1) == "expiry"

    model = (ROOT / "backend" / "app" / "models" / "spec_change_request.py").read_text(
        encoding="utf-8"
    )
    enum_block = model[model.index("class SpecChangeType") :]
    enum_block = enum_block[: enum_block.index("\n\nclass ")]
    values = re.findall(r'^\s*\w+ = "([^"]+)"', enum_block, re.MULTILINE)
    assert "expiry" in values
    assert "extend" not in values


# ── 場景用到的英／中文字與語系檔一致 ─────────────────────────────────────────────


# （場景檔、場景英、場景中、語系檔、key、英文值是否以場景英開頭）
# 英文值以場景英開頭的情況是欄位標籤：field() 以 hasText 子字串比對，
# 語系值可以比場景用的字串長，例如 "API Timeout (seconds)"。
LOCALIZED_SCENE_TEXTS = [
    (
        "my-resources.mjs",
        "Launch",
        "啟動並進入",
        "personal.json",
        "ResourceRow.launchStartAndEnter",
        False,
    ),
    (
        "my-resources.mjs",
        "Clear screen",
        "清除畫面",
        "personal.json",
        "TerminalDialog.clear",
        False,
    ),
    (
        "my-resources.mjs",
        "Reset terminal",
        "重設終端機",
        "personal.json",
        "TerminalDialog.reset",
        False,
    ),
    (
        "pve-connections.mjs",
        "Host *",
        "主機位址 *",
        "system.json",
        "SettingsPage.connectionHost",
        False,
    ),
    (
        "pve-connections.mjs",
        "Port",
        "連接埠",
        "system.json",
        "SettingsPage.port",
        False,
    ),
    (
        "pve-connections.mjs",
        "API Timeout",
        "API 逾時（秒）",
        "system.json",
        "SettingsPage.apiTimeoutSeconds",
        True,
    ),
    (
        "pve-connections.mjs",
        "Backup Storage",
        "備份 Storage",
        "system.json",
        "SettingsPage.backupStorage",
        False,
    ),
    (
        "pve-connections.mjs",
        "Gateway IP",
        "閘道 IP",
        "system.json",
        "SettingsPage.gatewayIp",
        False,
    ),
    (
        "pve-connections.mjs",
        "Priority",
        "優先度",
        "system.json",
        "SettingsPage.nodePriorityLabel",
        False,
    ),
    (
        "domain.mjs",
        "Reapply default DNS target",
        "重新套用預設 DNS 目標",
        "system.json",
        "DomainPage.reapplyDns",
        False,
    ),
    (
        "firewall.mjs",
        "Edit service",
        "編輯服務",
        "network.json",
        "ConnectionPanel.editService",
        False,
    ),
    (
        "firewall.mjs",
        "Save changes",
        "儲存變更",
        "components.json",
        "ConnectionDialog.saveChanges",
        False,
    ),
    (
        "ai-monitoring.mjs",
        "Export CSV",
        "匯出 CSV",
        "ai.json",
        "AiMonitoringPage.exportCsv",
        False,
    ),
    (
        "ai-judge.mjs",
        "Discard unsaved reviews or replies and load",
        "放棄未存的核查或回覆並載入",
        "teaching.json",
        "AiJudgePanel.discardReviewsBtn",
        False,
    ),
    (
        "class-setup.mjs",
        "Term",
        "學期",
        "teaching.json",
        "ClassSetupPage.fieldTerm",
        False,
    ),
]


@pytest.mark.parametrize(
    "scene, english, zh_tw, locale_name, key, en_is_prefix",
    LOCALIZED_SCENE_TEXTS,
)
def test_scene_localized_text_matches_locale(
    scene: str, english: str, zh_tw: str, locale_name: str, key: str, en_is_prefix: bool
) -> None:
    text = _scene(scene)
    assert f'"{english}", "{zh_tw}"' in text, (
        f"{scene} 找不到 {english!r} / {zh_tw!r} 這組文字"
    )
    en_value = _locale("en", locale_name)[key]
    if en_is_prefix:
        assert en_value.startswith(english), f"en {key}={en_value!r} 不含 {english!r}"
    else:
        assert en_value == english, f"en {key}={en_value!r} 與場景用的 {english!r} 不符"
    assert _locale("zh-TW", locale_name)[key] == zh_tw, (
        f"zh-TW {key} 與場景用的 {zh_tw!r} 不符"
    )


def test_domain_stale_dns_notice_keeps_count_placeholder() -> None:
    assert (
        "{{count}}" in _locale("en", "system.json")["DomainPage.staleDnsRecordsNotice"]
    )
    assert (
        "{{count}}"
        in _locale("zh-TW", "system.json")["DomainPage.staleDnsRecordsNotice"]
    )


# ── 手冊週次標籤與套用結果文字與語系一致 ──────────────────────────────────────


def test_manual_week_and_apply_result_labels_match_locales() -> None:
    en_workspace = _manual_text("en", "class-workspace.md")
    assert "**Final week**" in en_workspace
    assert "**Last week**" not in en_workspace
    assert (
        _locale("en", "teaching.json")["ClassWorkspacePage.weekLabelLastWeek"]
        == "Final week"
    )

    en_review = _manual_text("en", "request-review.md")
    assert "**Applied**" in en_review
    assert "**Specs applied**" not in en_review
    en_resource = _locale("en", "resource.json")
    assert en_resource["RequestReviewPage.applyResultApplied"] == "Applied"
    assert en_resource["RequestReviewPage.applyResultLabel"] == "Apply Result"
    assert "**Apply Result**" in en_review
    assert en_resource["RequestReviewPage.applyResultApplying"] == (
        "Applying (shutdown → reconfigure → start)"
    )
    assert "**Applying (shutdown → reconfigure → start)**" in en_review
    assert en_resource["RequestReviewPage.applyResultAwaiting"] == (
        "Waiting for the requester to click Apply"
    )
    assert "**Waiting for the requester to click Apply**" in en_review

    zh_review = _manual_text("zh-TW", "request-review.md")
    assert "**已套用**" in zh_review
    assert "**規格已套用**" not in zh_review
    zh_resource = _locale("zh-TW", "resource.json")
    assert zh_resource["RequestReviewPage.applyResultApplied"] == "已套用"
    assert zh_resource["RequestReviewPage.applyResultLabel"] == "套用結果"
    assert "**套用結果**" in zh_review
    assert (
        zh_resource["RequestReviewPage.applyResultApplying"]
        == "套用中（關機 → 改規格 → 開機）"
    )
    assert "**套用中（關機 → 改規格 → 開機）**" in zh_review
    assert (
        zh_resource["RequestReviewPage.applyResultAwaiting"] == "等待申請人按「套用」"
    )
    assert "**等待申請人按「套用」**" in zh_review


def test_ai_judge_manual_uses_current_discard_wording() -> None:
    en_manual = _manual_text("en", "ai-judge.md")
    assert "**Discard unsaved reviews or replies and load**" in en_manual
    assert "unsaved decisions or replies" in en_manual
    assert "**Discard unsaved reviews and load**" not in en_manual

    zh_manual = _manual_text("zh-TW", "ai-judge.md")
    assert "**放棄未存的核查或回覆並載入**" in zh_manual
    assert "未儲存的判定或回覆" in zh_manual
    assert "放棄未存的核查並載入" not in zh_manual


# ── domain 改預設 DNS 目標後才回受管紀錄筆數 ────────────────────────────────────


def test_domain_config_save_reports_stale_dns_only_when_target_changes() -> None:
    # 實際呼叫 domain.mjs 的假後端：預設目標沒變時 stale_dns_record_count
    # 是 0，真的變動時才算受管紀錄筆數，首次設定不能誤報。
    script = (
        f"import scene from {json.dumps((SCENES / 'domain.mjs').as_uri())}\n"
        f"import {{ GATEWAY_PUBLIC_IP }} from {json.dumps((ROOT / 'website' / 'scripts' / 'manual-shots' / 'mocks' / 'network.mjs').as_uri())}\n"
        "const routes = [];\n"
        "const m = { lang: 'en', state: {}, L: (en) => en, use(list) { routes.push(...list); } };\n"
        "scene.mocks(m);\n"
        "const put = routes.find(([method, re]) => method === 'PUT' && re.test('/api/v1/cloudflare/config'))[2];\n"
        "const same = put({ body: { default_dns_target_type: 'A', default_dns_target_value: GATEWAY_PUBLIC_IP } });\n"
        "const changed = put({ body: { default_dns_target_type: 'A', default_dns_target_value: '203.145.220.99' } });\n"
        "const repeated = put({ body: { default_dns_target_type: 'A', default_dns_target_value: '203.145.220.99' } });\n"
        "console.log(JSON.stringify({ same, changed, repeated }));\n"
    )
    result = json.loads(_run_node(script))
    assert result["same"]["stale_dns_record_count"] == 0
    # ntubcloud.tw 的假資料裡有三筆受管紀錄。
    assert result["changed"]["stale_dns_record_count"] == 3
    assert result["repeated"]["stale_dns_record_count"] == 0


# ── ai-judge 假後端回尚未送出的附件 ───────────────────────────────────────────


def test_ai_judge_pending_attachments_mock_returns_empty_list() -> None:
    # 實際呼叫 ai-judge.mjs 第一個小節的 mocks：尚未送出的附件回空清單。
    script = (
        f"import scene from {json.dumps((SCENES / 'ai-judge.mjs').as_uri())}\n"
        "const routes = [];\n"
        "const user = (id) => ({ id, email: `${id}@example`, full_name: id });\n"
        "const m = { lang: 'en', state: {}, L: (en) => en, users: { student: user('student'), teacher: user('teacher'), admin: user('admin') }, use(list) { routes.push(...list); } };\n"
        "scene.sections[0].mocks(m);\n"
        "const handler = routes.find(([method, re]) => method === 'GET' && re.test('/api/v1/teaching-classes/c1a55000-0000-4000-8000-000000000020/judge/sessions/chk-wk5/attachments'))[2];\n"
        "console.log(JSON.stringify(handler({})));\n"
    )
    assert json.loads(_run_node(script)) == []

    route = (
        ROOT / "backend" / "app" / "api" / "routes" / "teacher_judge_sessions.py"
    ).read_text(encoding="utf-8")
    assert '"/{session_id}/attachments"' in route
    assert "response_model=list[TeacherJudgeSessionAttachmentPublic]" in route


# ── gateway 假後端回反向代理設定情境 ──────────────────────────────────────────


def test_gateway_setup_context_mock_is_ready() -> None:
    # 實際呼叫 gateway.mjs 的假後端：設定情境已就緒、只列啟用的 zone。
    script = (
        f"import scene from {json.dumps((SCENES / 'gateway.mjs').as_uri())}\n"
        f"import {{ GATEWAY_PUBLIC_IP }} from {json.dumps((ROOT / 'website' / 'scripts' / 'manual-shots' / 'mocks' / 'network.mjs').as_uri())}\n"
        "const routes = [];\n"
        "const m = { lang: 'en', state: {}, L: (en) => en, use(list) { routes.push(...list); } };\n"
        "scene.mocks(m);\n"
        "const handler = routes.find(([method, re]) => method === 'GET' && re.test('/api/v1/reverse-proxy/setup-context'))[2];\n"
        "console.log(JSON.stringify({ ...handler({}), expected_ip: GATEWAY_PUBLIC_IP }));\n"
    )
    result = json.loads(_run_node(script))
    assert result["enabled"] is True
    assert result["gateway_ready"] is True
    assert result["cloudflare_ready"] is True
    assert result["reasons"] == []
    assert [zone["name"] for zone in result["zones"]] == ["ntubcloud.tw", "imd-lab.dev"]
    assert all(set(zone) == {"id", "name"} for zone in result["zones"])
    assert result["default_dns_target_type"] == "A"
    assert result["default_dns_target_value"] == result["expected_ip"]

    schema = (ROOT / "backend" / "app" / "schemas" / "reverse_proxy.py").read_text(
        encoding="utf-8"
    )
    assert "class ReverseProxySetupContext" in schema
    assert "gateway_ready: bool" in schema
    assert "cloudflare_ready: bool" in schema
    assert "default_dns_target_type: str | None" in schema


# ── monitoring 假後端回挖礦豁免名單 ───────────────────────────────────────────


def test_mining_exemptions_mock_returns_empty_list() -> None:
    # 實際呼叫 monitoring.mjs 的假後端：沒有機器在豁免名單裡。
    script = (
        f"import scene from {json.dumps((SCENES / 'monitoring.mjs').as_uri())}\n"
        "const routes = [];\n"
        "const m = { lang: 'en', state: {}, L: (en) => en, use(list) { routes.push(...list); } };\n"
        "scene.mocks(m);\n"
        "const handler = routes.find(([method, re]) => method === 'GET' && re.test('/api/v1/mining-incidents/exemptions'))[2];\n"
        "console.log(JSON.stringify(handler({})));\n"
    )
    assert json.loads(_run_node(script)) == []


# ── ai-monitoring 用量總覽的 series 要涵蓋起訖格 ──────────────────────────


def test_monitoring_overview_series_covers_start_and_end_buckets() -> None:
    # 實際呼叫 mocks/ai.mjs 的 overview 假後端：第一格要落在 start_date
    # 所在的格子、最後一格落在 end_date 所在的格子，首尾都不能是 0。
    script = (
        f"import {{ monitoringMocks }} from {json.dumps((ROOT / 'website' / 'scripts' / 'manual-shots' / 'mocks' / 'ai.mjs').as_uri())}\n"
        "const routes = [];\n"
        "const m = { lang: 'en', state: {}, L: (en) => en, use(list) { routes.push(...list); } };\n"
        "monitoringMocks(m);\n"
        "const handler = routes.find(([method, re]) => method === 'GET' && re.test('/api/v1/ai-api/monitoring/overview'))[2];\n"
        "console.log(JSON.stringify({\n"
        "  hour: handler({ query: { bucket: 'hour', start_date: '2026-10-05T02:30:00.000Z', end_date: '2026-10-05T10:45:00.000Z' } }),\n"
        "  day: handler({ query: { bucket: 'day', start_date: '2026-09-12T02:00:00.000Z', end_date: '2026-10-12T02:00:00.000Z' } }),\n"
        "}));\n"
    )
    result = json.loads(_run_node(script))
    hour = result["hour"]["series"]
    assert [row["bucket_start"] for row in hour] == [
        f"2026-10-05T{hour_of:02d}:00:00.000Z" for hour_of in range(2, 11)
    ]
    assert all(row["total_calls"] > 0 for row in hour)
    day = result["day"]["series"]
    assert len(day) == 31
    assert day[0]["bucket_start"] == "2026-09-12T00:00:00.000Z"
    assert day[-1]["bucket_start"] == "2026-10-12T00:00:00.000Z"
    assert all(row["total_calls"] > 0 for row in day)


# ── batchJobs 的 spec 要有 template_name，os_info 是老師取的機器名 ──────────────


def test_batch_jobs_specs_carry_template_name_and_localized_machine_names() -> None:
    # 實際呼叫 mocks/resadmin.mjs 的 batchJobs：BatchReviewPage.osLabel 不看
    # os_info（那是老師取的機器名），只看 template_name 等欄位；spec 沒給
    # template_name 時作業系統欄會顯示未設定。
    script = (
        f"import {{ batchJobs }} from {json.dumps((ROOT / 'website' / 'scripts' / 'manual-shots' / 'mocks' / 'resadmin.mjs').as_uri())}\n"
        f"import {{ createMock }} from {json.dumps((ROOT / 'website' / 'scripts' / 'manual-shots' / 'lib' / 'mock.mjs').as_uri())}\n"
        "const specs = (lang) => batchJobs(createMock(lang)).map((j) => j.spec);\n"
        "console.log(JSON.stringify({ en: specs('en'), zh: specs('zh-TW') }));\n"
    )
    result = json.loads(_run_node(script))
    en_specs, zh_specs = result["en"], result["zh"]
    assert len(en_specs) == len(zh_specs) == 10
    for en_spec, zh_spec in zip(en_specs, zh_specs, strict=True):
        assert (
            isinstance(en_spec.get("template_name"), str) and en_spec["template_name"]
        )
        assert en_spec["template_name"] == zh_spec["template_name"]
        # os_info 是機器名稱，依語言取（m.L），不是作業系統或範本名稱。
        assert isinstance(en_spec.get("os_info"), str) and en_spec["os_info"]
        assert en_spec["os_info"] != zh_spec["os_info"]
        for name in (en_spec["os_info"], zh_spec["os_info"]):
            assert not any(
                marker in name
                for marker in ("Ubuntu", "LXC", "LTS", "PostgreSQL", "MySQL", "Node.js")
            )
    en_manual = _manual_text("en", "batch-review.md")
    assert "**Machine Name**" in en_manual
    assert (
        _locale("en", "resource.json")["BatchReviewPage.infoLabelMachineName"]
        == "Machine Name"
    )
    zh_manual = _manual_text("zh-TW", "batch-review.md")
    assert "**機器名稱**" in zh_manual
    assert (
        _locale("zh-TW", "resource.json")["BatchReviewPage.infoLabelMachineName"]
        == "機器名稱"
    )


# ── pve-connections 停用節點只送 enabled，位址與優先度不變 ────────────────────────


def test_pve_node_partial_update_keeps_unsent_fields() -> None:
    script = (
        f"import scene from {json.dumps((SCENES / 'pve-connections.mjs').as_uri())}\n"
        "const routes = [];\n"
        "const m = { lang: 'en', state: {}, L: (en) => en, use(list) { routes.push(...list); } };\n"
        "scene.mocks(m);\n"
        "const put = routes.find(([method, re]) => method === 'PUT' && re.test('/api/v1/proxmox-config/nodes/3'))[2];\n"
        "const disabled = JSON.parse(JSON.stringify(put({ mt: ['', '3'], body: { enabled: false } })));\n"
        "const updated = JSON.parse(JSON.stringify(put({ mt: ['', '3'], body: { priority: '3' } })));\n"
        "console.log(JSON.stringify({ disabled, updated }));\n"
    )
    result = json.loads(_run_node(script))
    # 停用只送 enabled：port 與 priority 保持 pve-03 原值，不可變成 NaN。
    assert result["disabled"]["enabled"] is False
    assert result["disabled"]["port"] == 8006
    assert result["disabled"]["priority"] == 6
    # 改優先度只送 priority：轉成數字，port 與 enabled 維持現值。
    assert result["updated"]["priority"] == 3
    assert result["updated"]["port"] == 8006
    assert result["updated"]["enabled"] is False


# ── my-requests 清單與新申請都要帶磁碟欄位 ────────────────────────────────────────


def test_my_requests_rows_carry_disk_sizes() -> None:
    script = (
        f"import scene from {json.dumps((SCENES / 'my-requests.mjs').as_uri())}\n"
        "const routes = [];\n"
        "const user = (id) => ({ id, email: `${id}@example`, full_name: id });\n"
        "const m = { lang: 'en', state: {}, L: (en) => en, users: { student: user('student'), teacher: user('teacher'), admin: user('admin') }, use(list) { routes.push(...list); } };\n"
        "scene.mocks(m);\n"
        "const list = routes.find(([method, re]) => method === 'GET' && re.test('/api/v1/vm-requests/my'))[2];\n"
        "const post = routes.find(([method, re]) => method === 'POST' && re.test('/api/v1/vm-requests/'))[2];\n"
        "const base = { hostname: 'new-lab', os_info: 'Ubuntu 24.04 (LXC)', cores: 2, memory: 4096, reason: 'lab', start_at: '2026-10-14T08:00:00Z', end_at: '2026-10-20T23:00:00Z' };\n"
        "const lxc = post({ body: { ...base, resource_type: 'lxc', rootfs_size: 24 } });\n"
        "const vm = post({ body: { ...base, resource_type: 'vm', disk_size: 80 } });\n"
        "console.log(JSON.stringify({ rows: list({}).data, lxc, vm }));\n"
    )
    result = json.loads(_run_node(script))
    by_host = {row["hostname"]: row for row in result["rows"]}
    # LXC 看 rootfs_size、VM 看 disk_size；清單的規格欄才不會顯示 —。
    assert by_host["flask-blog-lab"]["rootfs_size"] == 16
    assert by_host["flask-blog-lab"]["disk_size"] is None
    assert by_host["ubuntu-desktop"]["disk_size"] == 64
    assert by_host["ubuntu-desktop"]["rootfs_size"] is None
    assert by_host["cuda-training"]["disk_size"] == 120
    assert by_host["cuda-training"]["rootfs_size"] is None
    # 新送出的申請沿用表單送出的磁碟大小，另一欄是 null。
    assert result["lxc"]["rootfs_size"] == 24
    assert result["lxc"]["disk_size"] is None
    assert result["vm"]["disk_size"] == 80
    assert result["vm"]["rootfs_size"] is None


# ── my-requests 可用性把額滿日標成 unavailable ──────────────────────────────────


def test_my_requests_availability_full_days_are_expected() -> None:
    script = (
        f"import scene from {json.dumps((SCENES / 'my-requests.mjs').as_uri())}\n"
        "const routes = [];\n"
        "const user = (id) => ({ id, email: `${id}@example`, full_name: id });\n"
        "const m = { lang: 'en', state: {}, L: (en) => en, users: { student: user('student'), teacher: user('teacher'), admin: user('admin') }, use(list) { routes.push(...list); } };\n"
        "scene.mocks(m);\n"
        "const avail = routes.find(([method, re]) => method === 'POST' && re.test('/api/v1/vm-requests/availability'))[2];\n"
        "const full = avail({}).days.filter((d) => d.slots.every((s) => s.status === 'unavailable')).map((d) => d.date);\n"
        "console.log(JSON.stringify({ full }));\n"
    )
    result = json.loads(_run_node(script))
    # availability() 以 2026-10-12 起算，額滿日是第 9、10、23 天。
    assert result["full"] == ["2026-10-21", "2026-10-22", "2026-11-04"]


# ── 場景 sections 數與英文手冊小節數一致 ─────────────────────────────────────────


def test_scene_section_counts_match_english_manual() -> None:
    pages = sorted(path.stem for path in SCENES.glob("*.mjs"))
    assert pages, "找不到 manual-shots 場景檔"
    script = (
        f"import {{ parsePage }} from {json.dumps((ROOT / 'website' / 'scripts' / 'manual-shots' / 'lib' / 'manual.mjs').as_uri())}\n"
        f"const pages = {json.dumps(pages)};\n"
        f"const scenesDir = {json.dumps(SCENES.as_uri() + '/')};\n"
        "const out = {};\n"
        "for (const page of pages) {\n"
        "  const scene = (await import(new URL(`${page}.mjs`, scenesDir))).default;\n"
        "  out[page] = { scene: scene.sections.length, manual: parsePage('en', page).sections.length };\n"
        "}\n"
        "console.log(JSON.stringify(out));\n"
    )
    result = json.loads(_run_node(script))
    assert set(result) == set(pages)
    mismatches = {
        page: counts
        for page, counts in result.items()
        if counts["scene"] != counts["manual"]
    }
    assert not mismatches, f"場景 sections 數與手冊小節數不一致：{mismatches}"
