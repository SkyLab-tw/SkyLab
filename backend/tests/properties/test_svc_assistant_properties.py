"""內建助手的頁面目錄與流程卡的不變量：可見範圍、查找、介面語言。

只用 ``catalog``／``flows``／``localize`` 的純函式與內建資料；使用者以只有
``role``、``is_superuser`` 的替身表示，不碰資料庫。
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

from hypothesis import given
from hypothesis import strategies as st

from app.ai.assistant import catalog, flows
from app.ai.assistant.localize import localized
from app.core.i18n import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES, translate
from app.models.user import UserRole

ACCESS_LEVELS = ("all", "learner", "staff", "admin")
roles = st.sampled_from(list(UserRole))
users = st.builds(
    lambda role, superuser: SimpleNamespace(role=role, is_superuser=superuser),
    st.one_of(roles, st.sampled_from(["student", "teacher", "admin", "nobody", None])),
    st.booleans(),
)
whitespace = st.text(alphabet=" \t\n\r", max_size=3)
languages = st.one_of(st.sampled_from(SUPPORTED_LANGUAGES), st.text(max_size=6))
ALL_FLOWS = flows.all_flows()
ALL_ROUTES = catalog.all_routes()
_RAW_KEY = re.compile(r"^aiAssistant\.")
_HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


# ── 可見範圍 ──────────────────────────────────────────────────────────────


@given(role=roles, enrolled=st.booleans())
def test_access_levels_are_nested(role: UserRole, enrolled: bool) -> None:
    """進得了 admin 層的一定進得了 staff 與 learner；all 人人可進。"""
    can = {level: catalog.can_access(level, role, enrolled=enrolled) for level in ACCESS_LEVELS}
    assert can["all"]
    if can["admin"]:
        assert can["staff"] and can["learner"]
    assert catalog.can_access("admin", UserRole.admin)
    assert all(catalog.can_access(level, UserRole.admin) for level in ACCESS_LEVELS)


@given(role=roles, access=st.sampled_from(ACCESS_LEVELS))
def test_enrolling_never_removes_access(role: UserRole, access: str) -> None:
    """「修了課」只會多開放課程頁，不會讓任何頁面變得看不到。"""
    if catalog.can_access(access, role, enrolled=False):  # type: ignore[arg-type]
        assert catalog.can_access(access, role, enrolled=True)  # type: ignore[arg-type]


@given(user=users, enrolled=st.booleans())
def test_every_user_sees_a_subset_of_what_admins_see(user: Any, enrolled: bool) -> None:
    """任何身分看到的頁面與流程都是管理員看得到的子集合，而且照目錄原本的順序。"""
    admin = SimpleNamespace(role=UserRole.admin, is_superuser=False)
    routes = catalog.get_routes_for_user(user, enrolled=enrolled)
    admin_routes = catalog.get_routes_for_user(admin, enrolled=enrolled)
    assert set(routes) <= set(admin_routes) == set(ALL_ROUTES)
    assert list(routes) == [route for route in ALL_ROUTES if route in routes]
    # 步驟帶 dict 狀態，流程物件不能放進 set，改比 flow_id
    visible = [flow.flow_id for flow in flows.get_flows_for_user(user)]
    admin_flows = [flow.flow_id for flow in flows.get_flows_for_user(admin)]
    assert set(visible) <= set(admin_flows) == {flow.flow_id for flow in ALL_FLOWS}
    assert visible == [flow.flow_id for flow in ALL_FLOWS if flow.flow_id in visible]


@given(role=st.one_of(roles, st.sampled_from(["nobody", None])), enrolled=st.booleans())
def test_superusers_are_treated_as_admins(role: Any, enrolled: bool) -> None:
    """超級使用者不論 role 欄位寫什麼，看到的都和管理員一樣（與前端 isAdmin 守衛一致）。"""
    superuser = SimpleNamespace(role=role, is_superuser=True)
    admin = SimpleNamespace(role=UserRole.admin, is_superuser=False)
    assert catalog.get_routes_for_user(superuser, enrolled=enrolled) == catalog.get_routes_for_user(
        admin, enrolled=enrolled
    )
    assert flows.get_flows_for_user(superuser) == flows.get_flows_for_user(admin)


@given(user=users)
def test_flow_steps_only_point_at_pages_the_user_can_open(user: Any) -> None:
    """使用者看得到的流程，每一個有頁面的步驟都在他看得到的頁面目錄裡（修課與否都算）。"""
    reachable = {route.path for route in catalog.get_routes_for_user(user, enrolled=True)}
    for flow in flows.get_flows_for_user(user):
        for step in flow.steps:
            if step.path is not None:
                assert step.path in reachable, (flow.flow_id, step.path)


# ── 查找 ──────────────────────────────────────────────────────────────────


@given(route=st.sampled_from(ALL_ROUTES), left=whitespace, right=whitespace)
def test_route_lookup_ignores_surrounding_whitespace(
    route: catalog.NavigationRoute, left: str, right: str
) -> None:
    """路徑前後多了空白也找得到同一頁。"""
    assert catalog.find_route_by_path(left + route.path + right, ALL_ROUTES) is route


@given(path=st.text(max_size=20))
def test_route_lookup_never_invents_a_page(path: str) -> None:
    """找到的頁面路徑一定等於查詢字串（去掉前後空白）；目錄裡沒有就回 None。"""
    found = catalog.find_route_by_path(path, ALL_ROUTES)
    known = {route.path for route in ALL_ROUTES}
    if path.strip() in known:
        assert found is not None and found.path == path.strip()
    else:
        assert found is None


@given(flow=st.sampled_from(ALL_FLOWS), left=whitespace, right=whitespace)
def test_flow_lookup_ignores_surrounding_whitespace(
    flow: flows.NavigationFlow, left: str, right: str
) -> None:
    """流程 id 前後有空白也找得到；空白字串一定找不到。"""
    assert flows.find_flow_by_id(left + flow.flow_id + right, ALL_FLOWS) is flow
    assert flows.find_flow_by_id(left + right, ALL_FLOWS) is None


def test_flow_text_keys_are_unique() -> None:
    """每個流程的標題與每一步的標題／說明各有自己的翻譯鍵，不會兩處共用同一個鍵。

    流程 id 不含「.」，``flow_text_key`` 拼出的鍵才不會和別的流程、別的步驟撞在一起。
    """
    keys = []
    for flow in ALL_FLOWS:
        assert "." not in flow.flow_id
        keys.append(flows.flow_text_key(flow.flow_id, None, "title"))
        for index, _step in enumerate(flow.steps):
            keys.append(flows.flow_text_key(flow.flow_id, index, "title"))
            keys.append(flows.flow_text_key(flow.flow_id, index, "detail"))
    assert len(keys) == len(set(keys))


# ── 介面語言 ──────────────────────────────────────────────────────────────


@given(flow=st.sampled_from(ALL_FLOWS), lang=languages)
def test_localizing_a_flow_changes_only_its_card_text(flow: flows.NavigationFlow, lang: str) -> None:
    """換語言只換卡片上的標題與步驟文字：流程 id、摘要、關鍵字、可見範圍、步驟數與每一步要去的
    頁面、帶的狀態、動作都不變；任何語言（含不支援的）都不會顯示原始翻譯鍵。

    Regression: 844e254d／28b3266e 流程卡片與頁面按鈕照介面語言顯示，找不到翻譯沿用中文。
    """
    localized_flow = flows.localize_flow(flow, lang)
    assert (
        localized_flow.flow_id, localized_flow.summary, localized_flow.keywords, localized_flow.access
    ) == (flow.flow_id, flow.summary, flow.keywords, flow.access)
    assert len(localized_flow.steps) == len(flow.steps)
    for before, after in zip(flow.steps, localized_flow.steps, strict=True):
        assert (after.path, after.state, after.action) == (before.path, before.state, before.action)
    texts = [localized_flow.title] + [
        text for step in localized_flow.steps for text in (step.title, step.detail)
    ]
    assert all(text and not _RAW_KEY.match(text) for text in texts)
    if lang == DEFAULT_LANGUAGE:
        assert localized_flow is flow
    elif lang not in SUPPORTED_LANGUAGES:
        assert localized_flow == flow


@given(flow=st.sampled_from(ALL_FLOWS))
def test_english_flow_cards_contain_no_chinese(flow: flows.NavigationFlow) -> None:
    """英文介面的流程卡片每一段都有英文翻譯，不會退回中文。

    Regression: 844e254d 之前流程卡片在英日文介面仍顯示中文。
    """
    english = flows.localize_flow(flow, "en")
    for text in [english.title] + [t for step in english.steps for t in (step.title, step.detail)]:
        assert not _HAN.search(text), text


@given(flow=st.sampled_from(ALL_FLOWS), lang=st.sampled_from([lang for lang in SUPPORTED_LANGUAGES if lang != DEFAULT_LANGUAGE]))
def test_every_flow_text_has_a_translation(flow: flows.NavigationFlow, lang: str) -> None:
    """英日文語系檔對每個流程的標題與每一步的標題／說明都有鍵。"""
    keys = [flows.flow_text_key(flow.flow_id, None, "title")] + [
        flows.flow_text_key(flow.flow_id, index, field)
        for index, _step in enumerate(flow.steps)
        for field in ("title", "detail")
    ]
    for key in keys:
        assert translate(key, lang) != key, key


@given(
    suffix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz._", min_size=1, max_size=12),
    lang=languages,
    fallback=st.text(max_size=12),
)
def test_missing_translation_falls_back_to_the_given_text(suffix: str, lang: str, fallback: str) -> None:
    """語系檔沒有的鍵一律回傳呼叫端給的中文，不會把鍵本身顯示出來。"""
    key = f"zzPropertyTest.{suffix}"
    assert localized(key, lang, fallback) == fallback
