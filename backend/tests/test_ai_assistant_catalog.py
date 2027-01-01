"""The assistant's page catalogue must describe the router the frontend actually has.

Before this guard existed the catalogue still served paths like /applications and
/admin/domains, and the frontend carried a PATH_MAP translation table to patch
them up at runtime.  A stale entry is worse than a missing one: the assistant
confidently sends the user to a route that redirects them away.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app.ai.assistant.catalog import all_routes, can_access
from app.ai.assistant.flows import all_flows, flow_text_key
from app.models.user import UserRole

_APP_JSX = Path(__file__).resolve().parents[2] / "frontend" / "src" / "App.jsx"
_LOCALES = Path(__file__).resolve().parents[1] / "app" / "locales"
_PATH_ATTR = re.compile(r'path="([^"]+)"')


def _route_chunks(source: str) -> list[str]:
    """把 App.jsx 切成一個 <Route ...> 一段；<Routes> 不算（後者後面是 s）。"""
    starts = [match.start() for match in re.finditer(r"<Route\b", source)]
    return [
        source[start : starts[index + 1] if index + 1 < len(starts) else len(source)]
        for index, start in enumerate(starts)
    ]


def _is_redirect_only(element_text: str) -> bool:
    """element 裡出現的元件全是 Navigate 或名稱以 Redirect 結尾的包裝元件。

    條件式路由（canTeach ? <Page /> : <Navigate />）同時有真實頁面元件，
    不是純轉址，要保留；只有 <Navigate> 或 <Legacy...Redirect /> 這種
    永遠把人轉走的才算。
    """
    names = re.findall(r"<([A-Z][\w]*)", element_text)
    if not names:
        return False
    return all(name == "Navigate" or name.endswith("Redirect") for name in names)


def _route_path(chunk: str) -> str | None:
    match = _PATH_ATTR.search(chunk)
    return match.group(1) if match else None


def _redirect_only_paths() -> set[str]:
    paths = set()
    for chunk in _route_chunks(_APP_JSX.read_text(encoding="utf-8")):
        raw = _route_path(chunk)
        if raw is None or ":" in raw or "*" in raw:
            continue
        if "element=" not in chunk:
            continue
        if _is_redirect_only(chunk.split("element=", 1)[1]):
            paths.add(raw)
    return paths


def _router_paths() -> set[str]:
    source = _APP_JSX.read_text(encoding="utf-8")
    paths = set()
    for chunk in _route_chunks(source):
        raw = _route_path(chunk)
        # 帶參數與萬用路由無法直接導覽，導覽目錄本來就不該收錄。
        if raw is None or ":" in raw or "*" in raw:
            continue
        # 純轉址路由（舊路徑留下的 <Navigate> 或 Redirect 包裝元件）永遠
        # 把人轉走，不算可導覽的頁面；只看 path="..." 會把它們算進來。
        if "element=" in chunk and _is_redirect_only(chunk.split("element=", 1)[1]):
            continue
        paths.add(raw)
    return paths


def test_app_jsx_is_readable() -> None:
    assert _APP_JSX.exists(), f"找不到前端路由表：{_APP_JSX}"
    assert _router_paths(), "沒有從 App.jsx 解析到任何路由，正則可能要更新"


@pytest.mark.parametrize("route", all_routes(), ids=lambda route: route.path)
def test_every_catalog_path_exists_in_the_router(route) -> None:
    assert route.path in _router_paths(), (
        f"導覽目錄的 {route.path} 不在 App.jsx 的路由表裡"
    )


@pytest.mark.parametrize("route", all_routes(), ids=lambda route: route.path)
def test_every_catalog_path_is_not_a_pure_redirect(route) -> None:
    assert route.path not in _redirect_only_paths(), (
        f"導覽目錄的 {route.path} 是純轉址路由，會把使用者轉走"
    )


def test_redirect_only_routes_are_excluded_from_the_router() -> None:
    # 現行 App.jsx 的純轉址舊路徑：直接 <Navigate> 與 Redirect 包裝元件。
    redirect_only = {"/quotas", "/nodes", "/settings", "/ai-management"}
    assert redirect_only <= _redirect_only_paths()
    assert redirect_only.isdisjoint(_router_paths())


def test_conditional_routes_with_a_real_page_are_kept() -> None:
    # 這些路由對一部分身分是 <Navigate>，但另一部分身分有真實頁面。
    for path in ("/templates", "/class-management", "/class-setup", "/login"):
        assert path in _router_paths(), path
        assert path not in _redirect_only_paths(), path


@pytest.mark.parametrize("flow", all_flows(), ids=lambda flow: flow.flow_id)
def test_every_flow_step_points_at_a_catalog_route(flow) -> None:
    catalog_paths = {route.path for route in all_routes()}
    for step in flow.steps:
        if step.path is None:  # 只說明的步驟（在自己電腦上做的事），沒有頁面
            continue
        assert step.path in catalog_paths, (
            f"流程 {flow.flow_id} 的步驟「{step.title}」指向未登錄的 {step.path}"
        )


@pytest.mark.parametrize(
    ("access", "roles"),
    [
        ("all", {UserRole.student, UserRole.teacher, UserRole.admin}),
        # 學生的課程頁：沒修課的老師側欄沒有這一項，所以不是 all
        ("learner", {UserRole.student, UserRole.admin}),
        ("staff", {UserRole.teacher, UserRole.admin}),
        ("admin", {UserRole.admin}),
    ],
)
def test_access_levels_map_to_the_roles_that_may_enter(access, roles) -> None:
    assert {role for role in UserRole if can_access(access, role)} == roles


def test_every_route_and_flow_uses_a_known_access_level() -> None:
    known = {"all", "learner", "staff", "admin"}
    assert {route.access for route in all_routes()} <= known
    assert {flow.access for flow in all_flows()} <= known


@pytest.mark.parametrize("lang", ["en", "ja"])
def test_every_flow_card_is_translated(lang: str) -> None:
    """卡片照介面語言顯示：每張卡的標題與每一步的標題、說明都要有翻譯，也不能留著
    已經拿掉的流程或步驟（步驟增減時語系檔要一起改）。"""
    path = _LOCALES / lang / "ai_assistant_flows.json"
    catalog = json.loads(path.read_text(encoding="utf-8"))
    expected = set()
    for flow in all_flows():
        expected.add(flow_text_key(flow.flow_id, None, "title"))
        for index, _step in enumerate(flow.steps):
            expected.add(flow_text_key(flow.flow_id, index, "title"))
            expected.add(flow_text_key(flow.flow_id, index, "detail"))
    assert sorted(expected - catalog.keys()) == [], "缺翻譯"
    assert sorted(catalog.keys() - expected) == [], "語系檔有用不到的鍵"
    assert all(value.strip() for value in catalog.values())
