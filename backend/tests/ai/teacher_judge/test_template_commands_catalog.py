"""Split from tests/test_rubric_template_commands.py: template-command catalog & check-step validation.

Shared fixtures live in tests.ai.teacher_judge.helpers.
"""

from __future__ import annotations

import logging

import pytest
from sqlmodel import Session

from app.ai.teacher_judge import rubric_normalization
from app.ai.teacher_judge.template_command_service import (
    GENERAL_COMMAND,
    format_template_commands_for_prompt,
    get_enabled_template_commands,
    validate_check_steps,
    validate_check_steps_with_issues,
)
from app.models.teacher_judge_template_command import TeacherJudgeTemplateCommand
from tests.ai.teacher_judge.helpers import (
    python_entrypoint_command,
    python_version_command,
)
from tests.utils.sqlite import sqlite_engine


def _session_with_commands() -> Session:
    engine = sqlite_engine()
    session = Session(engine)
    session.add(
        TeacherJudgeTemplateCommand(
            template_key="n8n",
            command_key="n8n.port_check",
            command_label="n8n 連接埠檢查",
            category="port",
            command_template="ss -lntp | grep ':5678'",
            description="檢查 n8n 預設 5678 連接埠是否正在監聽。",
        )
    )
    session.add(
        TeacherJudgeTemplateCommand(
            template_key="python",
            command_key="python.version",
            command_label="Python 版本",
            category="runtime",
            command_template="python3 --version",
            description="查看 Python 直譯器版本。",
            enabled=False,
        )
    )
    session.commit()
    return session


def test_get_enabled_template_commands_filters_template_and_enabled() -> None:
    session = _session_with_commands()

    commands = get_enabled_template_commands(session, "n8n")

    assert [command.command_key for command in commands] == ["n8n.port_check"]


def test_get_enabled_template_commands_can_include_cross_template_catalog() -> None:
    session = _session_with_commands()
    session.add(
        TeacherJudgeTemplateCommand(
            template_key="python",
            command_key="python.run_entrypoint",
            command_label="執行 Python 程式入口",
            category="execution",
            command_template="python3 main.py",
            description="受控執行 Python 程式入口。",
        )
    )
    session.commit()

    commands = get_enabled_template_commands(
        session, "n8n", include_cross_template=True
    )

    assert [(command.template_key, command.command_key) for command in commands] == [
        ("n8n", "n8n.port_check"),
        ("linux", "system.run_command"),
        ("python", "python.run_entrypoint"),
    ]


def test_validate_check_steps_allows_catalog_backed_cross_template_step() -> None:
    python_command = python_entrypoint_command()

    items = validate_check_steps(
        "n8n",
        [
            {
                "check_steps": [
                    {
                        "template_key": "python",
                        "command_key": "python.run_entrypoint",
                    },
                    {
                        "template_key": "postgresql",
                        "command_key": "python.run_entrypoint",
                    },
                ]
            }
        ],
        [python_command],
    )

    assert items[0]["check_steps"] == [
        {
            "template_key": "python",
            "command_key": "python.run_entrypoint",
            "command_label": "執行 Python 程式入口",
        }
    ]


def test_validate_other_command_removes_uncoercible_timeout() -> None:
    items = validate_check_steps(
        "python",
        [
            {
                "check_steps": [
                    {
                        "template_key": "python",
                        "command_key": "python.version",
                        "parameters": {"timeout_seconds": "abc"},
                    }
                ]
            }
        ],
        [python_version_command()],
    )

    assert "timeout_seconds" not in items[0]["check_steps"][0]["parameters"]


def test_validate_check_steps_reports_model_owned_unknown_command() -> None:
    result = validate_check_steps_with_issues(
        "linux",
        [
            {
                "id": "item-cpu",
                "check_steps": [
                    {"template_key": "linux", "command_key": "invented.cpu"}
                ],
            }
        ],
        [GENERAL_COMMAND],
    )

    assert result.items[0]["check_steps"] == []
    assert [(issue.owner, issue.item_id, issue.code) for issue in result.issues] == [
        ("model", "item-cpu", "unknown_command")
    ]


def test_validate_check_steps_logs_dropped_step(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        result = validate_check_steps_with_issues(
            "linux",
            [
                {
                    "id": "item-cpu",
                    "check_steps": [
                        {"template_key": "linux", "command_key": "invented.cpu"},
                        {
                            "template_key": "linux",
                            "command_key": "system.run_command",
                            "parameters": {"argv": ["pwd"]},
                        },
                    ],
                }
            ],
            [GENERAL_COMMAND],
        )

    assert len(result.items[0]["check_steps"]) == 1
    assert [issue.code for issue in result.issues] == ["unknown_command"]
    assert any(
        record.levelno == logging.WARNING
        and "item-cpu" in record.getMessage()
        and "unknown_command" in record.getMessage()
        for record in caplog.records
    )


def test_normalize_repairs_flattened_system_command_shape() -> None:
    items = rubric_normalization.normalize_rubric_items(
        [
            {
                "id": "check-main-log-success",
                "title": "檢查日誌關鍵字",
                "detectable": "auto",
                "judgement_mode": "ai",
                "detection_method": "content_search",
                "missing_information": [],
                "check_steps": [
                    {
                        "command_key": "system.run_command",
                        "argv": [
                            "grep",
                            "successful",
                            "/home/student/main.log",
                        ],
                        "cwd": "/home/student",
                        "success_criteria": "exit_code == 0",
                    }
                ],
            }
        ],
        template_key="n8n",
        template_commands=[GENERAL_COMMAND],
    )

    assert items[0].detectable == "auto"
    assert items[0].missing_information == []
    assert items[0].check_steps[0].template_key == "linux"
    assert items[0].check_steps[0].command_key == "system.run_command"
    assert items[0].check_steps[0].parameters == {
        "argv": ["grep", "successful", "/home/student/main.log"],
        "cwd": "/home/student",
        "timeout_seconds": 30,
    }


def test_normalize_reports_dropped_step_instead_of_looking_complete() -> None:
    items = rubric_normalization.normalize_rubric_items(
        [
            {
                "id": "item-mixed",
                "title": "檢查日誌與停用指令",
                "detectable": "auto",
                "judgement_mode": "ai",
                "detection_method": "執行版本查詢與日誌搜尋。",
                "missing_information": [],
                "check_steps": [
                    {
                        "template_key": "linux",
                        "command_key": "system.run_command",
                        "parameters": {
                            "argv": ["grep", "successful", "/home/student/main.log"],
                        },
                    },
                    {
                        "template_key": "linux",
                        "command_key": "disabled.command",
                    },
                ],
            }
        ],
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
    )

    assert len(items[0].check_steps) == 1
    assert items[0].check_steps[0].command_key == "system.run_command"
    assert items[0].detectable == "partial"
    assert any("disabled.command" in entry for entry in items[0].missing_information)


@pytest.mark.parametrize(
    "check_steps",
    [
        [
            {"template_key": "linux", "command_key": "disabled.command"},
            {
                "template_key": "linux",
                "command_key": "free.memory",
                "parameters": {"argv": ["free", "-m"]},
            },
        ],
        [
            {
                "template_key": "linux",
                "command_key": "free.memory",
                "parameters": {"argv": ["free", "-m"]},
            },
            {"template_key": "linux", "command_key": "disabled.command"},
        ],
    ],
)
def test_normalize_recovery_reports_only_the_unrecovered_step(
    check_steps: list[dict],
) -> None:
    items = rubric_normalization.normalize_rubric_items(
        [
            {
                "id": "item-mixed-recovery",
                "title": "檢查停用指令與記憶體",
                "detectable": "auto",
                "judgement_mode": "ai",
                "detection_method": "執行記憶體查詢。",
                "missing_information": [],
                "check_steps": check_steps,
            }
        ],
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
    )

    assert len(items[0].check_steps) == 1
    assert items[0].check_steps[0].command_key == "system.run_command"
    assert items[0].check_steps[0].parameters["argv"] == ["free", "-m"]
    assert items[0].detectable == "partial"
    assert any("disabled.command" in entry for entry in items[0].missing_information)
    assert not any("free.memory" in entry for entry in items[0].missing_information)


def test_normalize_reports_dropped_legacy_step_without_catalog() -> None:
    items = rubric_normalization.normalize_rubric_items(
        [
            {
                "id": "item-legacy",
                "title": "檢查目錄",
                "detectable": "auto",
                "judgement_mode": "ai",
                "detection_method": "列出目錄內容。",
                "missing_information": [],
                "check_steps": [
                    {"argv": ["ls", "/tmp"]},
                    {"argv": []},
                ],
            }
        ],
        template_key="linux",
    )

    assert len(items[0].check_steps) == 1
    assert items[0].detectable == "partial"
    assert items[0].missing_information


def test_validate_check_steps_fills_omitted_template_from_unique_command() -> None:
    python_command = python_version_command()

    items = validate_check_steps(
        "n8n",
        [{"check_steps": [{"command_key": "python.version"}]}],
        [python_command],
    )

    assert items[0]["check_steps"] == [
        {
            "template_key": "python",
            "command_key": "python.version",
            "command_label": "Python 版本",
        }
    ]


def test_prompt_formatter_handles_empty_catalog() -> None:
    assert "沒有 template command catalog" in format_template_commands_for_prompt([])


def test_prompt_formatter_does_not_expose_raw_shell_command() -> None:
    formatted = format_template_commands_for_prompt(
        [
            TeacherJudgeTemplateCommand(
                template_key="n8n",
                command_key="n8n.http_check",
                command_label="n8n HTTP 檢查",
                category="service",
                command_template="curl -I --max-time 5 http://127.0.0.1:5678",
                description="檢查本機 n8n Web 服務是否有 HTTP 回應。",
            )
        ]
    )

    assert "n8n.http_check" in formatted
    assert "template_key: n8n" in formatted
    assert "curl -I" not in formatted
