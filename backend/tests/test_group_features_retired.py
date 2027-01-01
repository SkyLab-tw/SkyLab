"""Regression checks for the formal-class cutover."""


from app.main import app
from app.models import SQLModel
from tests.utils.routes import iter_api_routes, registered_paths


def test_retired_group_pair_routes_are_not_registered() -> None:
    paths = registered_paths(app.routes)

    assert not any(path.startswith("/api/v1/groups") for path in paths)
    assert not any(path.startswith("/api/v1/pair-sessions") for path in paths)
    assert not any(path.startswith("/api/v1/teaching/") for path in paths)


def test_ai_pve_is_registered_as_a_standalone_admin_tool() -> None:
    pve_routes = [
        (path, route)
        for path, route in iter_api_routes(app.routes)
        if path.startswith("/api/v1/ai/pve-log")
    ]
    paths = {path for path, _ in pve_routes}

    assert "/api/v1/ai/pve-log/chat" in paths
    assert "/api/v1/ai/pve-log/ssh/confirm" in paths
    assert all(
        "get_current_active_superuser"
        in {
            getattr(dependency.call, "__name__", "")
            for dependency in route.dependant.dependencies
        }
        for _, route in pve_routes
    )


def test_teacher_judge_routes_are_owned_by_formal_classes() -> None:
    routes = [
        (path, set(route.methods or set()))
        for path, route in iter_api_routes(app.routes)
    ]
    paths = {path for path, _ in routes}
    script_root = "/api/v1/teaching-classes/{teaching_class_id}/judge/scripts/"
    session_scripts = (
        "/api/v1/teaching-classes/{teaching_class_id}/judge/"
        "sessions/{session_id}/scripts"
    )
    script_regenerate = f"{script_root}{{script_id}}/regenerate"
    script_set_root = (
        "/api/v1/teaching-classes/{teaching_class_id}/judge/"
        "sessions/{session_id}/script-sets"
    )

    assert "/api/v1/teaching-classes/{teaching_class_id}/judge/files/" in paths
    assert script_root in paths
    assert (script_root, {"GET"}) in routes
    assert not any(path == script_root and "POST" in methods for path, methods in routes)
    assert session_scripts not in paths
    assert script_regenerate not in paths
    assert (script_set_root, {"POST"}) in routes


def test_teacher_judge_direct_rubric_mutations_are_retired() -> None:
    routes = [
        (path, set(route.methods or set()))
        for path, route in iter_api_routes(app.routes)
    ]
    file_root = "/api/v1/teaching-classes/{teaching_class_id}/judge/files/"
    file_item = "/api/v1/teaching-classes/{teaching_class_id}/judge/files/{file_id}"

    assert (file_root, {"GET"}) in routes
    assert not any(path == file_root and "POST" in methods for path, methods in routes)
    assert not any(path == f"{file_root}blank" for path, _ in routes)
    assert not any(path == file_item for path, _ in routes)
    assert not any(path in {"/api/v1/rubric/upload", "/api/v1/rubric/chat"} for path, _ in routes)
    assert any(path == "/api/v1/rubric/download-excel" for path, _ in routes)


def test_group_tables_and_foreign_keys_are_absent_from_current_metadata() -> None:
    assert "group" not in SQLModel.metadata.tables
    assert "group_member" not in SQLModel.metadata.tables
    assert "vm_template_group_links" not in SQLModel.metadata.tables

    group_foreign_keys = [
        foreign_key.target_fullname
        for table in SQLModel.metadata.sorted_tables
        for foreign_key in table.foreign_keys
        if foreign_key.target_fullname.startswith(("group.", "group_member."))
    ]
    assert group_foreign_keys == []
