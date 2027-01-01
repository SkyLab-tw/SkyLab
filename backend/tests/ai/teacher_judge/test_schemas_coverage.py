"""Validator coverage for app.ai.teacher_judge.schemas."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from app.ai.teacher_judge.automation_support import get_script_generation_blockers
from app.ai.teacher_judge.schemas import (
    TeacherJudgeCommandCollector,
    TeacherJudgeFileTextCollector,
    TeacherJudgeJsonPathEqualsAssertion,
    TeacherJudgeLocalhostHttpCollector,
    TeacherJudgeNumberCompareAssertion,
    TeacherJudgeRubricAnalysis,
    TeacherJudgeRubricCheckStep,
    TeacherJudgeScriptRunCreateRequest,
    TeacherJudgeScriptUpdateRequest,
    TeacherJudgeSessionCreateRequest,
    TeacherJudgeSessionForkRequest,
    TeacherJudgeSessionUpdateRequest,
    TeacherJudgeTargetReviewUpdate,
    TeacherJudgeTextContainsAssertion,
    TeacherJudgeTypedCheckStep,
    sanitize_rubric_missing_information,
)

WEEK = uuid.uuid4()


def test_sanitize_missing_information_passes_non_lists_through() -> None:
    assert sanitize_rubric_missing_information("text") == "text"
    assert sanitize_rubric_missing_information(["成功條件 X", "路徑", 3]) == [
        "路徑",
        3,
    ]


def test_command_collector_rejects_blank_argv() -> None:
    with pytest.raises(ValidationError):
        TeacherJudgeCommandCollector(type="command", argv=["ls", " "])


def test_file_text_collector_line_rules() -> None:
    with pytest.raises(ValidationError, match="head/tail"):
        TeacherJudgeFileTextCollector(type="file_text", path="a", read_mode="head")
    with pytest.raises(ValidationError, match="full"):
        TeacherJudgeFileTextCollector(type="file_text", path="a", lines=3)
    ok = TeacherJudgeFileTextCollector(
        type="file_text", path="a", read_mode="tail", lines=3, cwd=" "
    )
    assert ok.cwd is None


def test_localhost_http_collector_rejects_external_url() -> None:
    with pytest.raises(ValidationError):
        TeacherJudgeLocalhostHttpCollector(
            type="localhost_http", url="http://example.com"
        )
    assert (
        TeacherJudgeLocalhostHttpCollector(
            type="localhost_http", url="http://localhost:8080/x"
        ).url
        == "http://localhost:8080/x"
    )


def test_localhost_http_collector_rejects_unusable_ports_and_whitespace() -> None:
    # 空白／控制字元與無效連接埠由寫入契約擋下，讀取用的 collector
    # 只擋連 urlparse 都失敗的網址。
    for url in (
        "http://localhost:abc/x",
        "http://localhost:99999/x",
        "http://localhost/a b",
        "http://localhost/a\tb",
        "http://localhost/a\x01b",
        "http://[::1/x",
    ):
        with pytest.raises(ValidationError):
            TeacherJudgeTypedCheckStep(
                id="s1",
                title="t",
                collector={"type": "localhost_http", "url": url},
            )
    with pytest.raises(ValidationError):
        TeacherJudgeLocalhostHttpCollector(type="localhost_http", url="http://[::1/x")


def test_localhost_http_collector_percent_encodes_non_ascii() -> None:
    assert (
        TeacherJudgeLocalhostHttpCollector(
            type="localhost_http", url="http://localhost/首頁.html"
        ).url
        == "http://localhost/%E9%A6%96%E9%A0%81.html"
    )
    assert (
        TeacherJudgeLocalhostHttpCollector(
            type="localhost_http", url="http://127.0.0.1:8080/search?q=中文&page=1"
        ).url
        == "http://127.0.0.1:8080/search?q=%E4%B8%AD%E6%96%87&page=1"
    )
    # 已編碼的網址不重複編碼，IPv6 與一般查詢字串保持原樣。
    assert (
        TeacherJudgeLocalhostHttpCollector(
            type="localhost_http", url="http://[::1]:8080/%E9%A6%96?x=1&y=2"
        ).url
        == "http://[::1]:8080/%E9%A6%96?x=1&y=2"
    )


def test_stored_localhost_http_url_with_whitespace_is_readable_but_blocks_generation() -> None:
    analysis = TeacherJudgeRubricAnalysis.model_validate(
        {
            "items": [
                {
                    "id": "web",
                    "title": "首頁",
                    "detectable": "auto",
                    "detection_method": "請求本機網頁",
                    "check_steps": [
                        {
                            "id": "s1",
                            "title": "請求首頁",
                            "collector": {
                                "type": "localhost_http",
                                "url": "http://localhost/a b",
                            },
                            "assertion": {
                                "type": "text_contains",
                                "expected": "healthy",
                            },
                        }
                    ],
                }
            ]
        }
    )

    blockers = get_script_generation_blockers(
        analysis, [], require_typed_plan=True
    )
    assert any(
        blocker["item_id"] == "web"
        and blocker["reason_code"] == "check_plan_contract_invalid"
        for blocker in blockers
    )


def test_stored_localhost_http_url_with_invalid_port_is_readable_but_blocks_generation() -> None:
    analysis = TeacherJudgeRubricAnalysis.model_validate(
        {
            "items": [
                {
                    "id": "web",
                    "title": "首頁",
                    "detectable": "auto",
                    "detection_method": "請求本機網頁",
                    "check_steps": [
                        {
                            "id": "s1",
                            "title": "請求首頁",
                            "collector": {
                                "type": "localhost_http",
                                "url": "http://localhost:abc/x",
                            },
                            "assertion": {
                                "type": "text_contains",
                                "expected": "healthy",
                            },
                        }
                    ],
                }
            ]
        }
    )

    blockers = get_script_generation_blockers(
        analysis, [], require_typed_plan=True
    )
    assert any(
        blocker["item_id"] == "web"
        and blocker["reason_code"] == "check_plan_contract_invalid"
        for blocker in blockers
    )


def test_text_contains_rejects_blank_expected() -> None:
    # 空白檢查由寫入契約擋下，單獨的 assertion 仍可讀回已存資料。
    assert (
        TeacherJudgeTextContainsAssertion(type="text_contains", expected="").expected
        == ""
    )
    for expected, normalize in (
        ("", "none"),
        ("   ", "strip"),
        (" \t", "none"),
    ):
        with pytest.raises(ValidationError):
            TeacherJudgeTypedCheckStep(
                id="s1",
                title="t",
                collector={"type": "peer_ping"},
                assertion={
                    "type": "text_contains",
                    "expected": expected,
                    "normalize": normalize,
                },
            )
    assert (
        TeacherJudgeTextContainsAssertion(
            type="text_contains", expected=" hello ", normalize="strip"
        ).expected
        == " hello "
    )


def test_stored_text_contains_with_blank_expected_is_readable_but_blocks_generation() -> None:
    analysis = TeacherJudgeRubricAnalysis.model_validate(
        {
            "items": [
                {
                    "id": "whoami",
                    "title": "使用者身份",
                    "detectable": "auto",
                    "detection_method": "執行 whoami",
                    "check_steps": [
                        {
                            "id": "s1",
                            "title": "取得使用者",
                            "collector": {
                                "type": "command",
                                "argv": ["whoami"],
                            },
                            "assertion": {
                                "type": "text_contains",
                                "expected": "",
                            },
                        }
                    ],
                }
            ]
        }
    )

    blockers = get_script_generation_blockers(
        analysis, [], require_typed_plan=True
    )
    assert any(
        blocker["item_id"] == "whoami"
        and blocker["reason_code"] == "check_plan_contract_invalid"
        for blocker in blockers
    )


def test_number_compare_rejects_non_finite_expected() -> None:
    for expected in (float("inf"), float("-inf"), float("nan"), "Infinity", "nan", "1e999"):
        with pytest.raises(ValidationError):
            TeacherJudgeNumberCompareAssertion(
                type="number_compare", operator="lt", expected=expected
            )
    assert (
        TeacherJudgeNumberCompareAssertion(
            type="number_compare", operator="gte", expected="3.5"
        ).expected
        == 3.5
    )


def test_json_path_equals_rejects_non_finite_expected() -> None:
    for expected in (
        float("inf"),
        float("nan"),
        {"nested": [1, float("-inf")]},
        [{"nested": float("nan")}],
    ):
        with pytest.raises(ValidationError):
            TeacherJudgeJsonPathEqualsAssertion(
                type="json_path_equals", path="$.value", expected=expected
            )
    assert (
        TeacherJudgeJsonPathEqualsAssertion(
            type="json_path_equals", path="$.value", expected={"nested": [1, 2.5]}
        ).expected
        == {"nested": [1, 2.5]}
    )


def test_typed_check_step_rejects_blank_identity() -> None:
    with pytest.raises(ValidationError):
        TeacherJudgeTypedCheckStep(id=" ", title="t", collector={"type": "peer_ping"})


def test_rubric_check_step_rejects_non_dict_input() -> None:
    with pytest.raises(ValidationError):
        TeacherJudgeRubricCheckStep.model_validate("not-a-step")


def test_rubric_check_step_typed_contract_errors() -> None:
    with pytest.raises(ValidationError, match="unknown fields"):
        TeacherJudgeRubricCheckStep.model_validate(
            {"id": "a", "title": "t", "collector": {"type": "peer_ping"}, "x": 1}
        )
    with pytest.raises(ValidationError, match="requires id"):
        TeacherJudgeRubricCheckStep.model_validate(
            {"title": "t", "collector": {"type": "peer_ping"}}
        )
    with pytest.raises(ValidationError, match="requires title"):
        TeacherJudgeRubricCheckStep.model_validate(
            {"id": "a", "collector": {"type": "peer_ping"}}
        )
    with pytest.raises(ValidationError, match="legacy command fields"):
        TeacherJudgeRubricCheckStep.model_validate(
            {
                "id": "a",
                "title": "t",
                "collector": {"type": "peer_ping"},
                "argv": ["ls"],
            }
        )


def test_rubric_check_step_flat_contract() -> None:
    with pytest.raises(ValidationError, match="requires argv"):
        TeacherJudgeRubricCheckStep.model_validate({"id": "a"})
    with pytest.raises(ValidationError, match="非空字串"):
        TeacherJudgeRubricCheckStep.model_validate({"argv": ["ls", " "]})
    step = TeacherJudgeRubricCheckStep.model_validate(
        {"argv": ["ls"], "cwd": "/srv", "timeout_seconds": 5}
    )
    assert step.model_dump() == {"argv": ["ls"], "cwd": "/srv", "timeout_seconds": 5}


def test_session_create_request_validators() -> None:
    # 一週一個對話：沒有週次就不能建立
    with pytest.raises(ValidationError):
        TeacherJudgeSessionCreateRequest(title="x")
    with pytest.raises(ValidationError):
        TeacherJudgeSessionCreateRequest(teaching_class_week_id=WEEK, title="  ")
    with pytest.raises(ValidationError):
        TeacherJudgeSessionCreateRequest(
            teaching_class_week_id=WEEK, title="標題\x00"
        )
    assert (
        TeacherJudgeSessionCreateRequest(teaching_class_week_id=WEEK, title="x", rubric_name=None).rubric_name
        is None
    )
    with pytest.raises(ValidationError):
        TeacherJudgeSessionCreateRequest(teaching_class_week_id=WEEK, title="x", rubric_name="   ")
    with pytest.raises(ValidationError):
        TeacherJudgeSessionCreateRequest(
            teaching_class_week_id=WEEK,
            title="x",
            creation_mode="blank",
            rubric_name="檢查表\x00",
        )
    assert (
        TeacherJudgeSessionCreateRequest(
            teaching_class_week_id=WEEK, title="x", environment_keys=None
        ).environment_keys
        is None
    )
    assert TeacherJudgeSessionCreateRequest(
        teaching_class_week_id=WEEK, title="x", environment_keys=[" Linux ", "linux", " "]
    ).environment_keys == ["linux"]
    with pytest.raises(ValidationError):
        TeacherJudgeSessionCreateRequest(teaching_class_week_id=WEEK, title="x", environment_keys=["windows"])


def test_session_create_request_creation_mode_rules() -> None:
    file_id = uuid.uuid4()
    with pytest.raises(ValueError):
        TeacherJudgeSessionCreateRequest(
            teaching_class_week_id=WEEK, title="x",
            creation_mode="blank",
            selected_file_id=file_id,
            rubric_name="r",
        )
    with pytest.raises(ValueError):
        TeacherJudgeSessionCreateRequest(teaching_class_week_id=WEEK, title="x", creation_mode="blank")
    with pytest.raises(ValueError):
        TeacherJudgeSessionCreateRequest(teaching_class_week_id=WEEK, title="x", creation_mode="existing")
    with pytest.raises(ValueError):
        TeacherJudgeSessionCreateRequest(
            teaching_class_week_id=WEEK, title="x",
            creation_mode="existing",
            selected_file_id=file_id,
            rubric_name="r",
        )
    ok = TeacherJudgeSessionCreateRequest(
        teaching_class_week_id=WEEK, title="x", creation_mode="existing", selected_file_id=file_id
    )
    assert ok.selected_file_id == file_id


def test_session_update_request_title() -> None:
    assert TeacherJudgeSessionUpdateRequest(title=None).title is None
    assert TeacherJudgeSessionUpdateRequest(title=" t ").title == "t"
    with pytest.raises(ValidationError):
        TeacherJudgeSessionUpdateRequest(title="   ")
    with pytest.raises(ValidationError):
        TeacherJudgeSessionUpdateRequest(title="標題\x00")


def test_script_update_request_name() -> None:
    assert TeacherJudgeScriptUpdateRequest(name=" n ").name == "n"
    with pytest.raises(ValidationError):
        TeacherJudgeScriptUpdateRequest(name="   ")


def test_fork_request_title() -> None:
    assert TeacherJudgeSessionForkRequest(title=None, teaching_class_week_id=WEEK).title is None
    assert TeacherJudgeSessionForkRequest(title=" f ", teaching_class_week_id=WEEK).title == "f"
    with pytest.raises(ValidationError):
        TeacherJudgeSessionForkRequest(title="   ", teaching_class_week_id=WEEK)
    with pytest.raises(ValidationError):
        TeacherJudgeSessionForkRequest(title="標題\x00", teaching_class_week_id=WEEK)
    # 複製一定要指定目標週次
    with pytest.raises(ValidationError):
        TeacherJudgeSessionForkRequest(title="f")


def test_script_run_create_request_selectors() -> None:
    manual = TeacherJudgeScriptRunCreateRequest(target_vmids=[101, 101, 102])
    assert manual.target_vmids == [101, 102]
    with pytest.raises(ValidationError):
        TeacherJudgeScriptRunCreateRequest()

    node = TeacherJudgeScriptRunCreateRequest(
        target_scope="all_students_on_node", target_node_key=" web "
    )
    assert node.target_node_key == "web"
    with pytest.raises(ValidationError):
        TeacherJudgeScriptRunCreateRequest(
            target_scope="all_students_on_node", target_node_key="  "
        )
    with pytest.raises(ValidationError):
        TeacherJudgeScriptRunCreateRequest(
            target_scope="all_students_on_node",
            target_node_key="web",
            target_vmids=[1],
        )

    legacy = TeacherJudgeScriptRunCreateRequest(
        target_scope="all_with_vm", target_node_key=None, target_vmids=[5]
    )
    assert legacy.target_node_key is None
    with pytest.raises(ValidationError):
        TeacherJudgeScriptRunCreateRequest(target_scope="running_only")
    with pytest.raises(ValidationError):
        TeacherJudgeScriptRunCreateRequest(
            target_scope="running_only", target_node_key="web", target_vmids=[5]
        )


def test_target_review_update_decisions() -> None:
    review = TeacherJudgeTargetReviewUpdate(
        feedback="  ok  ", decisions={" c1 ": "pass"}
    )
    assert review.feedback == "ok"
    assert review.decisions == {"c1": "pass"}
    with pytest.raises(ValidationError, match="more than 100"):
        TeacherJudgeTargetReviewUpdate(
            decisions={f"c{index}": "pass" for index in range(101)}
        )
    with pytest.raises(ValidationError, match="1 to 255"):
        TeacherJudgeTargetReviewUpdate(decisions={"  ": "fail"})
