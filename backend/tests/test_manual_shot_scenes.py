"""manual-shots 場景假資料與真實後端／語系的契約回歸測試：

- L-014：monitoring.mjs 的 TASKS 要與 coordinator.run_scheduler 登記的
  ScheduledTask 完全一致（名稱與順序），否則手冊的排程工作清單會比真實
  平台少項。
- L-015：my-requests.mjs 的延期規格調整要用後端 SpecChangeType 的
  ``expiry``，不是後端沒有的 ``extend``。
- L-016／L-017：my-resources.mjs 的按鈕名稱要跟 en／zh-TW 語系檔一致
  （``Launch``、``Clear screen``／``清除畫面``、``Reset terminal``／
  ``重設終端機``），否則重拍時 getByRole 找不到按鈕。
- L-018：pve-connections.mjs 找欄位要用 ``s.t`` 依語言取名稱，不能寫死
  英文 label，否則 zh-TW 版找不到欄位。

這些場景檔沒有可匯入的純函式，這裡用純文字與語系 JSON 檢查契約，
不需要資料庫、瀏覽器或前端建置。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCENES = ROOT / "website" / "scripts" / "manual-shots" / "scenes"
LOCALES = ROOT / "frontend" / "src" / "locales"


def _scene(name: str) -> str:
    return (SCENES / name).read_text(encoding="utf-8")


def _locale(lang: str, name: str) -> dict:
    return json.loads((LOCALES / lang / name).read_text(encoding="utf-8"))


# ── L-014 ────────────────────────────────────────────────────────────────────


def test_monitoring_tasks_match_coordinator_registration() -> None:
    text = _scene("monitoring.mjs")
    match = re.search(r"const TASKS = \[(.*?)\];", text, re.DOTALL)
    assert match, "monitoring.mjs 找不到 TASKS 清單"
    tasks = re.findall(r'"([^"]+)"', match.group(1))

    coordinator = (ROOT / "backend" / "app" / "services" / "scheduling" / "coordinator.py").read_text(
        encoding="utf-8"
    )
    start = coordinator.index("async def run_scheduler")
    end = coordinator.index("\ndef reap_stale_batch_jobs_task", start)
    registered = re.findall(r'name="([^"]+)"', coordinator[start:end])

    assert registered, "coordinator.py 的 run_scheduler 找不到 ScheduledTask 登記"
    assert tasks == registered, (
        f"monitoring TASKS 與 run_scheduler 登記不一致："
        f"少 {sorted(set(registered) - set(tasks))}，多 {sorted(set(tasks) - set(registered))}"
    )


# ── L-015 ────────────────────────────────────────────────────────────────────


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


# ── L-016 ────────────────────────────────────────────────────────────────────


def test_my_resources_launch_button_uses_current_locale_names() -> None:
    text = _scene("my-resources.mjs")
    assert 's.t("Launch", "啟動並進入")' in text
    assert "Start & Enter" not in text
    assert _locale("en", "personal.json")["ResourceRow.launchStartAndEnter"] == "Launch"
    assert _locale("zh-TW", "personal.json")["ResourceRow.launchStartAndEnter"] == "啟動並進入"


# ── L-017 ────────────────────────────────────────────────────────────────────


def test_my_resources_terminal_buttons_use_current_locale_names() -> None:
    text = _scene("my-resources.mjs")
    assert 's.t("Clear screen", "清除畫面")' in text
    assert 's.t("Reset terminal", "重設終端機")' in text
    assert 's.t("Clear", "清除")' not in text
    assert 's.t("Reset", "重置")' not in text
    assert "重置" not in text
    assert _locale("en", "personal.json")["TerminalDialog.clear"] == "Clear screen"
    assert _locale("zh-TW", "personal.json")["TerminalDialog.clear"] == "清除畫面"
    assert _locale("en", "personal.json")["TerminalDialog.reset"] == "Reset terminal"
    assert _locale("zh-TW", "personal.json")["TerminalDialog.reset"] == "重設終端機"


# ── L-018 ────────────────────────────────────────────────────────────────────


def test_pve_connections_fields_use_localized_labels() -> None:
    text = _scene("pve-connections.mjs")
    # (場景裡的英文、zh-TW、語系 key、出現次數下限)
    fields = [
        ("Host *", "主機位址 *", "SettingsPage.connectionHost", 2),
        ("Port", "連接埠", "SettingsPage.port", 2),
        ("API Timeout", "API 逾時（秒）", "SettingsPage.apiTimeoutSeconds", 2),
        ("Backup Storage", "備份 Storage", "SettingsPage.backupStorage", 2),
        ("Gateway IP", "閘道 IP", "SettingsPage.gatewayIp", 1),
        ("Host", "主機位址", "SettingsPage.nodeHost", 1),
    ]
    en = _locale("en", "system.json")
    zh = _locale("zh-TW", "system.json")
    for english, zh_tw, key, minimum in fields:
        assert text.count(f'field(d, s.t("{english}", "{zh_tw}"))') >= minimum, (
            f"{english} 應以 s.t 找欄位，至少 {minimum} 處"
        )
        assert f'field(d, "{english}")' not in text, f"{english} 仍寫死英文 label"
        # field() 以 hasText 子字串比對 label，英文 label 要含場景用的字串。
        assert en[key].startswith(english), f"en {key}={en[key]!r} 不含 {english!r}"
        assert zh[key] == zh_tw, f"zh-TW {key}={zh[key]!r} 與場景用的 {zh_tw!r} 不符"
    # ISO Storage 兩種語言都叫同一個名稱，所以寫死英文是正確的。
    assert 'field(d, "ISO Storage")' in text
