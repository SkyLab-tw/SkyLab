"""後端翻譯目錄的不變量。

靜態掃描整個 ``app/`` 與三個語系的全部 key，逐一檢查（不是抽樣）：這些規則
沒有寫在任何地方，但 ``core/i18n.translate`` 的行為靠它們成立。

- 找不到 key 時 ``translate`` 直接回傳 key 本身，使用者會看到 ``errors.xxx``。
- 樣板要的參數沒給時 ``str.format`` 拋 KeyError，``translate`` 吞掉後回傳未套用
  的樣板，使用者會看到 ``{name}``。
- 樣板有落單的大括號時 ``str.format`` 拋 ValueError，沒有人接，變成 500。
"""

import ast
import json
import re
import string
from collections import defaultdict
from functools import cache
from pathlib import Path

import pytest

from app.core import i18n

APP_DIR = Path(i18n.__file__).resolve().parent.parent
LANGS = sorted(i18n.SUPPORTED_LANGUAGES)


@cache
def _files(lang: str) -> dict[str, dict[str, str]]:
    return {
        path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((i18n._LOCALES_DIR / lang).glob("*.json"))
    }


@cache
def _catalog(lang: str) -> dict[str, str]:
    merged: dict[str, str] = {}
    for entries in _files(lang).values():
        merged.update(entries)
    return merged


def _placeholders(template: str) -> set[str]:
    names = set()
    for _literal, field, _spec, _conversion in string.Formatter().parse(template):
        if field is not None:
            names.add(re.split(r"[.\[]", field)[0])
    return names


class _Call:
    __slots__ = ("path", "line", "key", "keywords", "open_ended")

    def __init__(
        self, path: str, line: int, key: str, keywords: set[str], open_ended: bool
    ) -> None:
        self.path = path
        self.line = line
        self.key = key
        self.keywords = keywords
        self.open_ended = open_ended

    def where(self) -> str:
        return f"{self.path}:{self.line} t({self.key!r})"


def _is_translate_call(node: ast.Call, names: set[str]) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in names
    return False


@cache
def _calls() -> tuple[_Call, ...]:
    """``app/`` 裡每一個第一個參數是字串常值的 ``t(...)`` 呼叫。"""
    found: list[_Call] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        if "alembic" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        # 這個檔案把 app.core.i18n.t 匯入成哪些名字
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "app.core.i18n":
                for alias in node.names:
                    if alias.name == "t":
                        names.add(alias.asname or alias.name)
        if not names:
            continue
        rel = path.relative_to(APP_DIR.parent).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not _is_translate_call(node, names):
                continue
            if not node.args or not isinstance(node.args[0], ast.Constant):
                continue
            key = node.args[0].value
            if not isinstance(key, str):
                continue
            keywords = {kw.arg for kw in node.keywords if kw.arg is not None}
            open_ended = any(kw.arg is None for kw in node.keywords)
            found.append(_Call(rel, node.lineno, key, keywords, open_ended))
    return tuple(found)


def test_scanner_finds_the_calls() -> None:
    """掃描器真的找得到呼叫（否則下面的檢查全部空轉也會通過）。"""
    assert len(_calls()) > 1000
    assert all(_catalog(lang) for lang in LANGS)


@pytest.mark.parametrize("lang", LANGS)
def test_no_key_is_defined_in_two_files(lang: str) -> None:
    """同一個語系裡，一個 key 只定義在一個檔案。

    目錄是依檔名順序 ``update`` 合併的：重複的 key 後面的檔案會無聲蓋掉前面的。
    """
    owners: dict[str, list[str]] = defaultdict(list)
    for name, entries in _files(lang).items():
        for key in entries:
            owners[key].append(name)
    duplicated = {key: files for key, files in owners.items() if len(files) > 1}
    assert duplicated == {}


# 助手的畫面、流程、路由名稱：中文寫在 `config/assistant/` 的 yaml，只有英日文
# 放在翻譯目錄（`ai/assistant/localize.py`），所以這幾組 key 中文目錄沒有。
_TRANSLATED_FROM_YAML = ("aiAssistant.page.", "aiAssistant.flow.", "aiAssistant.route.")


def test_every_language_has_the_same_keys() -> None:
    """英日文的 key 完全一致；中文只少了助手那幾組由 yaml 提供原文的 key。"""
    default = set(_catalog(i18n.DEFAULT_LANGUAGE))
    others = [lang for lang in LANGS if lang != i18n.DEFAULT_LANGUAGE]
    reference = set(_catalog(others[0]))
    for lang in others[1:]:
        assert set(_catalog(lang)) == reference, lang
    assert sorted(default - reference) == []
    only_translated = sorted(
        key for key in reference - default if not key.startswith(_TRANSLATED_FROM_YAML)
    )
    assert only_translated == []


@pytest.mark.parametrize("lang", LANGS)
def test_every_template_is_a_valid_format_string(lang: str) -> None:
    """每一條翻譯都能交給 ``str.format``（沒有落單的大括號）。"""
    broken = []
    for key, template in _catalog(lang).items():
        try:
            _placeholders(template)
        except ValueError as exc:
            broken.append(f"{key}: {exc}")
    assert broken == []


def test_placeholders_are_the_same_in_every_language() -> None:
    """同一個 key 在三個語系用到的參數名稱相同。"""
    reference = LANGS[0]
    different = []
    for key, template in _catalog(reference).items():
        expected = _placeholders(template)
        for lang in LANGS[1:]:
            other = _catalog(lang).get(key)
            if other is not None and _placeholders(other) != expected:
                different.append(
                    f"{key}: {reference}={sorted(expected)} "
                    f"{lang}={sorted(_placeholders(other))}"
                )
    assert different == []


@pytest.mark.parametrize("lang", LANGS)
def test_every_key_used_in_code_is_translated(lang: str) -> None:
    """程式裡每一個寫死的 key 在每個語系都有翻譯。"""
    catalog = _catalog(lang)
    missing = sorted({call.where() for call in _calls() if call.key not in catalog})
    assert missing == []


@pytest.mark.parametrize("lang", LANGS)
def test_every_call_supplies_the_parameters_its_template_needs(lang: str) -> None:
    """樣板要的每一個參數，呼叫的地方都有給。"""
    catalog = _catalog(lang)
    short = []
    for call in _calls():
        template = catalog.get(call.key)
        if template is None or call.open_ended:
            continue
        needed = _placeholders(template)
        if not needed <= call.keywords:
            short.append(f"{call.where()} 缺 {sorted(needed - call.keywords)}")
    assert sorted(set(short)) == []


@pytest.mark.parametrize("lang", LANGS)
def test_templates_used_without_parameters_have_no_escaped_braces(lang: str) -> None:
    """不帶參數的呼叫不會經過 ``format``：樣板裡的 ``{{``／``}}`` 會原樣顯示。"""
    catalog = _catalog(lang)
    shown = sorted(
        {
            call.where()
            for call in _calls()
            if not call.keywords
            and not call.open_ended
            and re.search(r"\{\{|\}\}", catalog.get(call.key, ""))
        }
    )
    assert shown == []


@cache
def _string_constants() -> frozenset[str]:
    """``app/`` 裡所有字串常數：鍵出現在任何常數裡就算被引用（比照審查的 AST 比對）。"""
    found: set[str] = set()
    for path in sorted(APP_DIR.rglob("*.py")):
        if "alembic" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                found.add(node.value)
    return frozenset(found)


def _locale_file(lang: str, name: str) -> dict[str, str]:
    path = i18n._LOCALES_DIR / lang / name
    return json.loads(path.read_text(encoding="utf-8"))


# 動態組鍵的前綴：鍵的尾巴在呼叫處組出來，字串常數掃描看不到，仍在使用中。
_DYNAMIC_PREFIXES = (
    "ai_api_key.",  # api/deps/ai_api_key.py：t(f"ai_api_key.{reason}")
    "username_policy.",  # domain/username_policy.py：t(f"username_policy.{code}", **params)
    "teacherJudgeSessions.weekday",  # api/routes/teacher_judge_sessions.py：t(f"teacherJudgeSessions.weekday{slot.weekday}")
    "lease.operation.",  # services/resource/operation_lease_service.py：_operation_label 用 f"lease.operation.{operation}" 組鍵
    "aiAssistant.plan.",  # ai/assistant/machine_plan.py：translate(f"aiAssistant.plan.{key}.options"／".question")
    "aiAssistant.page.",  # ai/assistant/knowledge.py：page_text_key 用 f"aiAssistant.page.{surface_id}.{field}" 組鍵
    "aiAssistant.flow.",  # ai/assistant/flows.py：flow_text_key 用 f"aiAssistant.flow.{flow_id}..." 組鍵
    "aiAssistant.route.",  # ai/assistant/knowledge.py：route_text_key 用 f"aiAssistant.route.{path}.title" 組鍵
    "resource.action.",  # services/resource/resource_service.py：_translated_action 用 f"resource.action.{action}" 組鍵
)


@pytest.mark.parametrize("lang", LANGS)
def test_all_locale_files_have_no_unused_keys(lang: str) -> None:
    """全部語系檔不留死鍵：每個鍵都要在程式碼裡以字串常數出現，或屬於動態組鍵前綴。"""
    catalog = _catalog(lang)
    assert len(catalog) > 1000  # 掃描器真的讀到全部檔案（否則空集合也會通過）
    unused = sorted(
        key
        for key in catalog
        if key not in _string_constants() and not key.startswith(_DYNAMIC_PREFIXES)
    )
    assert unused == []


_CIDR_RECYCLE_BIN_MARKERS = {
    "zh-TW": ("資源回收桶", "永久刪除"),
    "en": ("Recycle Bin", "permanently deleted"),
    "ja": ("ごみ箱", "完全に削除"),
}


@pytest.mark.parametrize("lang", LANGS)
def test_ip_blocked_messages_mention_recycle_bin(lang: str) -> None:
    """改 CIDR／刪除子網被擋時要說回收桶裡的機器仍佔 IP、永久刪除才釋放。"""
    network = _locale_file(lang, "network.json")
    markers = _CIDR_RECYCLE_BIN_MARKERS[lang]
    for key in (
        "ipManagement.cidrChangeBlockedByAllocations",
        "ipManagement.subnetConfigDeleteBlocked",
    ):
        for marker in markers:
            assert marker in network[key], (lang, key, marker)


@pytest.mark.parametrize(
    "lang,page_name",
    [("zh-TW", "網域管理"), ("en", "Domain Management"), ("ja", "ドメイン管理")],
)
def test_default_dns_target_message_uses_domain_management_page(
    lang: str, page_name: str
) -> None:
    """未設定預設 DNS 指向時要指向現有的網域管理頁，不再寫不存在的 admin/domains。"""
    message = _locale_file(lang, "network.json")[
        "cloudflare.defaultDnsTargetNotConfigured"
    ]
    assert page_name in message
    assert "admin/domains" not in message


@pytest.mark.parametrize(
    "lang,page_name,admin_word,old_name",
    [
        ("zh-TW", "閘道 VM", "管理員", "Gateway VM 管理"),
        ("en", "Gateway VM", "administrator", "Gateway VM Management"),
        ("ja", "ゲートウェイ VM", "管理者", "Gateway VM 管理"),
    ],
)
def test_gateway_not_configured_message_uses_gateway_vm_page(
    lang: str, page_name: str, admin_word: str, old_name: str
) -> None:
    """建立外部存取被擋時要用實際頁名「閘道 VM」並說明要由管理員設定。"""
    message = _locale_file(lang, "network.json")[
        "firewall.gatewayNotConfiguredForExternalAccess"
    ]
    assert page_name in message
    assert admin_word in message
    assert old_name not in message


@pytest.mark.parametrize(
    "lang,markers",
    [
        ("zh-TW", ("進階設定", "生命週期", "延長到期日", "重新申請")),
        ("en", ("Advanced settings", "Lifecycle", "expiry extension", "new request")),
        ("ja", ("ライフサイクル", "有効期限の延長", "再申請")),
    ],
)
def test_start_window_ended_mentions_expiry_extension(
    lang: str, markers: tuple[str, ...]
) -> None:
    """時段結束後開機被擋時，要先提到申請延長到期日，再提到重新申請。"""
    message = _locale_file(lang, "proxmox_resource.json")["resource.start_window_ended"]
    for marker in markers:
        assert marker in message, (lang, marker)


@pytest.mark.parametrize(
    "lang,markers",
    [
        ("zh-TW", ("CPU", "記憶體", "磁碟")),
        ("en", ("CPU", "memory", "disk")),
        ("ja", ("CPU", "メモリ", "ディスク")),
    ],
)
def test_snapshot_spec_restore_failed_mentions_disk(
    lang: str, markers: tuple[str, ...]
) -> None:
    """快照回滾也會把磁碟大小寫回回滾前，寫不回去的警告要提到磁碟，不只 CPU 與記憶體。"""
    message = _locale_file(lang, "network.json")["snapshot.specRestoreFailed"]
    for marker in markers:
        assert marker in message, (lang, marker)


def test_japanese_request_review_assistant_text_uses_reject_wording() -> None:
    """申請審核的按鈕寫「却下」，助手流程與頁面說明也不能再寫「拒否」。"""
    flow_detail = _locale_file("ja", "ai_assistant_flows.json")[
        "aiAssistant.flow.review_requests.0.detail"
    ]
    assert "却下" in flow_detail
    assert "拒否" not in flow_detail
    page_reason = _locale_file("ja", "ai_assistant_pages.json")[
        "aiAssistant.page.request-review.reason"
    ]
    assert "却下" in page_reason
    assert "拒否" not in page_reason


def test_japanese_catalog_has_no_quick_exercise_name() -> None:
    """快速練習的日文名稱統一為「クイック練習」，整個日文目錄不留「クイック演習」。"""
    offenders = sorted(
        key for key, message in _catalog("ja").items() if "クイック演習" in message
    )
    assert offenders == []
