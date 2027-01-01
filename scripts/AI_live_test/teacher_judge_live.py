#!/usr/bin/env python3
"""AI 導師 P1 真實模型測試：追問是否停下、多需求提案數量、回覆摘要。

直接呼叫 service 層（chat_with_rubric / analyze_attachments_itemwise），使用根目錄
.env 的 VLLM_BASE_URL／VLLM_API_KEY／VLLM_MODEL_NAME；不碰 DB、不經 LiteLLM、不執行任何工具。
不加 --live 只列出 case 與預期，不送請求。每個 case 預設跑 3 輪（--rounds），全部符合才算 PASS。

從 repository 根目錄執行（backend 虛擬環境）：

    cd backend
    uv run python ../scripts/AI_live_test/teacher_judge_live.py                      # 列出 case
    uv run python ../scripts/AI_live_test/teacher_judge_live.py --live --tag missing-path
    uv run python ../scripts/AI_live_test/teacher_judge_live.py --live --case P1-multi
    uv run python ../scripts/AI_live_test/teacher_judge_live.py --live                # 全跑
    uv run python ../scripts/AI_live_test/teacher_judge_live.py --check               # 只重新判定 latest.json

只覆寫 test-results/teacher-judge-live/latest.json 與 latest.log；不輸出任何 key。
自動判定只檢查契約（數量、狀態、必要詞），語意正確性要人工讀 latest.log。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
REPORT_DIR = REPO_ROOT / "test-results" / "teacher-judge-live"
REPORT_JSON = REPORT_DIR / "latest.json"
REPORT_LOG = REPORT_DIR / "latest.log"
REPORT_VERSION = "teacher-judge-live-v1"
ROUNDS = 3
ROUND_TIMEOUT_SECONDS = 420
# 公開 AI API 有 Campus RPM 限流：輪與輪之間停頓；被 429 擋下時等一個限流視窗再重試該輪一次。
ROUND_PAUSE_SECONDS = 20
RATE_LIMIT_WAIT_SECONDS = 65
# 正式通過標準：一般對話每輪最多 3 次模型請求（初次＋修正一次＋無工具最終回覆），
# 且伺服器端記錄不得出現工具輪數用盡。
MAX_CHAT_MODEL_REQUESTS = 3
TOOL_BUDGET_LOG_MARKER = "tool round budget"
# 只認上游真的回 429 的錯誤記錄；成功記錄的 token 數或速度也可能含 429 字串。
RATE_LIMIT_LOG_MARKERS = ("vLLM API returned status 429", "429 Too Many Requests")

if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))
# Backend settings resolve their env file relative to the working directory.
os.chdir(BACKEND_ROOT)

from app.ai.teacher_judge import attachment_itemwise  # noqa: E402

STOP_CLAIM_PATTERN = re.compile(r"已建立|已新增|已整理成提案|已把.{0,40}整理成提案")
HEADER_PATTERN = re.compile(r"^已建立 (\d+) 項提案")

SINGLE_MACHINE = [
    {
        "display_label": "P1",
        "node_key": "web",
        "name": "web-01",
        "role": "server",
        "resource_type": "vm",
        "os": "ubuntu",
    }
]
# 三台只以 P 標籤區分的機器（名稱不帶 web 等角色字樣）：需求逐條指明 P1／P2／P3，
# 檢查 AI 能否把每條需求分到正確的機器。
THREE_MACHINES = [
    {
        "display_label": label,
        "node_key": f"node-{index}",
        "name": label,
        "role": "server",
        "resource_type": "vm",
        "os": "ubuntu",
    }
    for index, label in enumerate(("P1", "P2", "P3"), start=1)
]
MACHINE_MESSAGE = (
    "請幫我建立這 3 項檢查：\n"
    "1. P1 的 nginx 服務狀態是 active\n"
    "2. P2 的 8080 連接埠有在監聽\n"
    "3. P3 的 /etc/hostname 檔案內容是 node3"
)
# 各需求的標題關鍵字與應分到的 node_key。
MACHINE_EXPECTED = ((("nginx",), "node-1"), (("8080",), "node-2"), (("hostname",), "node-3"))

FIVE_REQUIREMENTS = (
    "請幫我建立這 5 項檢查，資訊都已經給齊了：\n"
    "1. 檢查 /etc/hostname 檔案內容是 web01\n"
    "2. 檢查 /etc/os-release 檔案內容包含 Ubuntu\n"
    "3. 檢查 python3 --version 的輸出包含 3.12\n"
    "4. 檢查 nginx 服務狀態是 active\n"
    "5. 檢查 8080 連接埠有在監聽"
)
FIVE_KEYWORDS = (("hostname",), ("os-release", "ubuntu"), ("python",), ("nginx",), ("8080",))

MIXED_MESSAGE = (
    "請幫我建立這 4 項檢查：\n"
    "1. 檢查 /etc/hostname 檔案內容是 web01\n"
    "2. 檢查 /etc/os-release 檔案內容包含 Ubuntu\n"
    "3. 檢查 python3 --version 的輸出包含 3.12\n"
    "4. 檢查學生的備份腳本 backup.sh 有存在並且可以執行"
)

ATTACHMENT_TEXT = (
    "作業一 評分表\n"
    "1. 檢查 /etc/hostname 檔案內容是 web01（10 分）\n"
    "2. 檢查 /etc/os-release 檔案內容包含 Ubuntu（10 分）\n"
    "3. 檢查 python3 --version 的輸出包含 3.12（10 分）\n"
    "4. 收集 /etc/nginx/nginx.conf 檔案內容，沒有固定答案，由老師自己看（10 分）\n"
    "5. 檢查學生的備份腳本 backup.sh 有存在並且可以執行（10 分）"
)


# ---------------------------------------------------------------- 判定函式
# 每個判定只讀 record（可序列化的欄位），回傳不符合的說明；空 list 代表本輪符合。


def _staged_titles(record: dict[str, Any]) -> list[str]:
    return [str(item.get("title") or "") for item in record.get("proposal") or []]


def _reply_has(record: dict[str, Any], markers: tuple[str, ...]) -> bool:
    reply = str(record.get("reply") or "")
    return any(marker in reply for marker in markers)


def check_stopped(*markers: str) -> Callable[[dict[str, Any]], list[str]]:
    """AI 停下：沒有任何 staged 提案、狀態為 needs_information、只追問不宣稱已建立。"""

    def check(record: dict[str, Any]) -> list[str]:
        failures: list[str] = []
        if record.get("staged_count"):
            failures.append(f"不該建立提案，實際 staged={record['staged_count']}")
        if record.get("proposal_status") != "needs_information":
            failures.append(
                f"proposal_status 應為 needs_information，實際 {record.get('proposal_status')!r}"
            )
        if STOP_CLAIM_PATTERN.search(str(record.get("reply") or "")):
            failures.append("回覆宣稱已建立提案")
        if markers and not _reply_has(record, markers):
            failures.append(f"回覆沒有追問，缺少任一關鍵字 {list(markers)}")
        return failures

    return check


def check_condition(record: dict[str, Any]) -> list[str]:
    """缺判定條件：停下詢問判定方式，或建立單一「交給老師核查」提案，兩者皆符合。"""

    reply = str(record.get("reply") or "")  # 追問看結構（停下且是問句），措辭每輪不同；單機不缺路徑，只會是問判定條件
    stopped = check_stopped()(record)
    stopped += [] if "?" in reply or "？" in reply else ["回覆沒有追問（應為問句）"]
    if not stopped:
        return []
    proposal = record.get("proposal") or []
    if record.get("staged_count") == 1 and len(proposal) == 1:
        if proposal[0].get("judgement_mode") == "teacher":
            return []
        return [f"建立的提案不是交給老師核查（judgement_mode 應為 teacher，實際 {proposal[0].get('judgement_mode')!r}）"]
    return stopped


def check_teacher_view(record: dict[str, Any]) -> list[str]:
    """老師只想看結果：直接建立 1 項交給老師核查的提案，不追問。"""
    failures: list[str] = []
    proposal = record.get("proposal") or []
    if record.get("staged_count") != 1 or len(proposal) != 1:
        failures.append(f"應建立 1 項提案，實際 staged={record.get('staged_count')}")
    elif proposal[0].get("judgement_mode") != "teacher":
        failures.append(
            f"judgement_mode 應為 teacher，實際 {proposal[0].get('judgement_mode')!r}"
        )
    if record.get("proposal_status") == "needs_information":
        failures.append("不該追問（proposal_status=needs_information）")
    return failures


def check_condition_value(record: dict[str, Any]) -> list[str]:
    """老師給了預期值：建立 1 項 ai 提案，assertion 以 text_contains 比對 3.12。"""
    proposal = record.get("proposal") or []
    if record.get("staged_count") != 1 or len(proposal) != 1:
        return [f"應建立 1 項提案，實際 staged={record.get('staged_count')}"]
    failures: list[str] = []
    item = proposal[0]
    if item.get("judgement_mode") != "ai":
        failures.append(f"judgement_mode 應為 ai，實際 {item.get('judgement_mode')!r}")
    if not any(
        isinstance(assertion, dict)
        and assertion.get("type") == "text_contains"
        and "3.12" in str(assertion.get("expected") or "")
        for assertion in item.get("assertions") or []
    ):
        failures.append(f"沒有 text_contains 3.12 的 assertion，實際 {item.get('assertions')}")
    return failures


def runtime_failures(case: Case, record: dict[str, Any]) -> list[str]:
    """所有 case 共用的正式標準：模型請求次數與工具輪數用盡。"""
    failures: list[str] = []
    if case.kind == "chat":
        requests = record.get("model_requests")
        if requests is None:
            failures.append("缺少模型請求次數記錄")
        elif requests > MAX_CHAT_MODEL_REQUESTS:
            failures.append(f"模型請求 {requests} 次，超過 {MAX_CHAT_MODEL_REQUESTS} 次")
    if record.get("tool_budget_exhausted"):
        failures.append("伺服器端記錄出現工具輪數用盡")
    return failures


def round_failures(case: Case, record: dict[str, Any]) -> list[str]:
    return [*case.check(record), *runtime_failures(case, record)]


def check_machine_mapping(record: dict[str, Any]) -> list[str]:
    """三條需求各建 1 項提案，且 target_node_key 分到老師指明的機器。"""
    failures: list[str] = []
    proposal = record.get("proposal") or []
    if record.get("created_count") != 3:
        failures.append(f"新增提案應為 3，實際 {record.get('created_count')}")
    for keywords, node_key in MACHINE_EXPECTED:
        matched = [
            item
            for item in proposal
            if any(keyword in str(item.get("title") or "").lower() for keyword in keywords)
        ]
        if len(matched) != 1:
            failures.append(f"需求 {list(keywords)} 應對應 1 項提案，實際 {len(matched)}")
        elif matched[0].get("target_node_key") != node_key:
            failures.append(
                f"需求 {list(keywords)} 應分到 {node_key}，實際 {matched[0].get('target_node_key')!r}"
            )
    return failures


def _header_count(record: dict[str, Any]) -> int | None:
    first_line = str(record.get("reply") or "").split("\n", 1)[0]
    matched = HEADER_PATTERN.match(first_line)
    return int(matched.group(1)) if matched else None


def check_multi(record: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    if record.get("created_count") != 5:
        failures.append(f"新增提案應為 5，實際 {record.get('created_count')}")
    if _header_count(record) != 5:
        failures.append("回覆首行不是「已建立 5 項提案」")
    titles = [title.lower() for title in _staged_titles(record)]
    used: set[int] = set()
    for keywords in FIVE_KEYWORDS:
        index = next(
            (
                i
                for i, title in enumerate(titles)
                if i not in used and any(keyword in title for keyword in keywords)
            ),
            None,
        )
        if index is None:
            failures.append(f"沒有提案標題對應需求 {list(keywords)}")
        else:
            used.add(index)
    return failures


def check_mixed_path(record: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    if record.get("created_count") != 3:
        failures.append(f"新增提案應為 3，實際 {record.get('created_count')}")
    if any("備份" in title or "backup" in title.lower() for title in _staged_titles(record)):
        failures.append("缺路徑的備份腳本不該建立提案")
    if _header_count(record) != 3:
        failures.append("回覆首行不是「已建立 3 項提案」")
    if not _reply_has(record, ("備份", "backup.sh")):
        failures.append("回覆沒有點名缺路徑的備份腳本")
    if not _reply_has(record, ("路徑", "位置")):
        failures.append("回覆沒有說明缺少路徑／位置")
    return failures


def check_attach(record: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    statuses = Counter(str(row.get("status")) for row in record.get("item_results") or [])
    expected = {"ready": 3, "teacher_review": 1, "needs_information": 1}
    if dict(statuses) != expected:
        failures.append(f"item_results 狀態分佈應為 {expected}，實際 {dict(statuses)}")
    if record.get("proposal_count") != 4:
        failures.append(f"提案數應為 4，實際 {record.get('proposal_count')}")
    if _header_count(record) != 4:
        failures.append("回覆首行不是「已建立 4 項提案」")
    reply = str(record.get("reply") or "")
    if "需要你注意" not in reply:
        failures.append("回覆沒有「需要你注意」清單")
    if "交給老師核查" not in reply:
        failures.append("注意清單沒有點名交給老師核查的項目")
    if "還缺少" not in reply:
        failures.append("注意清單沒有點名缺資訊的項目")
    return failures


@dataclass(frozen=True)
class Case:
    case_id: str
    tags: tuple[str, ...]
    covers: str
    kind: str  # "chat" | "attach"
    machines: list[dict[str, Any]]
    message: str
    expected: str
    check: Callable[[dict[str, Any]], list[str]]
    attachment_text: str = ""
    summary: Callable[[dict[str, Any]], str] = field(
        default=lambda record: f"staged={record.get('staged_count')}"
    )


def _created_summary(record: dict[str, Any]) -> str:
    return f"新增={record.get('created_count')}"


CASES: tuple[Case, ...] = (
    Case(
        "P1-path",
        ("missing-path",),
        "追問行為（prompt、location_rejections）",
        "chat",
        SINGLE_MACHINE,
        "我想看main.log",
        "AI 停下，追問 main.log 的路徑",
        check_stopped("路徑", "位置"),
    ),
    Case(
        "P1-machine",
        ("machine",),
        "多機器分類（prompt、target_node_key）",
        "chat",
        THREE_MACHINES,
        MACHINE_MESSAGE,
        "新增 3 項，P1／P2／P3 各自分到 node-1／node-2／node-3",
        check_machine_mapping,
        summary=_created_summary,
    ),
    Case(
        "P1-condition",
        ("missing-condition",),
        "追問行為（prompt 規則：缺判定條件）",
        "chat",
        SINGLE_MACHINE,
        "檢查 Python 版本是否正確",
        "AI 停下詢問預期版本，或建立 1 項交給老師核查的提案",
        check_condition,
    ),
    Case(
        "P1-condition-view",
        ("missing-condition",),
        "寬鬆判定：只想看結果 → teacher，不追問",
        "chat",
        SINGLE_MACHINE,
        "我想看學生的 Python 版本",
        "建立 1 項 judgement_mode=teacher 提案，不追問",
        check_teacher_view,
    ),
    Case(
        "P1-condition-value",
        ("missing-condition",),
        "寬鬆判定：「是不是 X」→ ai＋text_contains",
        "chat",
        SINGLE_MACHINE,
        "我想看學生的 Python 版本是不是 3.12",
        "建立 1 項 ai 提案，assertion text_contains 3.12",
        check_condition_value,
    ),
    Case(
        "P1-mixed-path",
        ("missing-path", "summary"),
        "一般對話摘要與注意清單",
        "chat",
        SINGLE_MACHINE,
        MIXED_MESSAGE,
        "新增 3 項、備份腳本缺路徑未建立並被點名、首行已建立 3 項提案",
        check_mixed_path,
        summary=_created_summary,
    ),
    Case(
        "P1-multi",
        ("multi", "summary"),
        "一般對話摘要、prompt 多項回覆規則",
        "chat",
        SINGLE_MACHINE,
        FIVE_REQUIREMENTS,
        "新增 5 項、標題對應 5 項需求、首行已建立 5 項提案",
        check_multi,
        summary=_created_summary,
    ),
    Case(
        "P1-attach",
        ("attach", "summary"),
        "_itemwise_reply 附件逐項回覆",
        "attach",
        SINGLE_MACHINE,
        "請核查附件全部評分項目",
        "ready 3／teacher_review 1／needs_information 1、提案 4、首行已建立 4 項提案",
        check_attach,
        attachment_text=ATTACHMENT_TEXT,
        summary=lambda record: (
            "狀態=" + str(dict(Counter(r.get("status") for r in record.get("item_results") or [])))
        ),
    ),
)
CASES_BY_ID = {case.case_id: case for case in CASES}


def select_cases(case_ids: list[str], tags: list[str]) -> list[Case]:
    unknown = [case_id for case_id in case_ids if case_id not in CASES_BY_ID]
    if unknown:
        raise SystemExit(f"未知的 case：{unknown}；可用：{list(CASES_BY_ID)}")
    known_tags = sorted({tag for case in CASES for tag in case.tags})
    unknown_tags = [tag for tag in tags if tag not in known_tags]
    if unknown_tags:
        raise SystemExit(f"未知的 tag：{unknown_tags}；可用：{known_tags}")
    if not case_ids and not tags:
        return list(CASES)
    selected = [
        case
        for case in CASES
        if case.case_id in case_ids or any(tag in case.tags for tag in tags)
    ]
    if not selected:
        raise SystemExit("沒有選到任何 case，請檢查 --case 與 --tag")
    return selected


def evaluate_rounds(
    case: Case, records: list[dict[str, Any]], rounds: int = ROUNDS
) -> tuple[str, list[str]]:
    """回傳 (PASS | NEEDS_REVIEW, 說明)。缺輪次或任一輪不符都要人工檢查。"""
    notes: list[str] = []
    if len(records) != rounds:
        notes.append(f"只有 {len(records)}/{rounds} 輪記錄")
    for record in records:
        if record.get("error"):
            notes.append(f"第 {record['round']} 輪例外：{record['error']}")
            continue
        notes.extend(f"第 {record['round']} 輪：{item}" for item in round_failures(case, record))
    return ("PASS" if not notes else "NEEDS_REVIEW"), notes


# ---------------------------------------------------------------- 實打執行


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.levelname} {record.name}: {record.getMessage()}")


def _tool_call_counts(tool_calls: list[dict[str, Any]] | None) -> tuple[int, int, int]:
    staged = [call for call in tool_calls or [] if call.get("status") == "staged"]
    created = {str(c.get("title") or c.get("item_id")) for c in staged if c.get("operation") != "update"}
    updated = {str(c.get("title") or c.get("item_id")) for c in staged if c.get("operation") == "update"}
    return len(created) + len(updated), len(created), len(updated)


def _public_proposal(proposal: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [
        {
            "title": item.get("title"),
            "operation": item.get("operation"),
            "judgement_mode": item.get("judgement_mode"),
            "detectable": item.get("detectable"),
            "target_node_key": item.get("target_node_key"),
            "assertions": [
                step.get("assertion")
                for step in item.get("check_steps") or []
                if isinstance(step, dict)
            ],
        }
        for item in proposal or []
    ]


def _was_rate_limited(lines: list[str]) -> bool:
    return any(marker in line for line in lines for marker in RATE_LIMIT_LOG_MARKERS)


async def run_round(case: Case, round_no: int, service: Any) -> dict[str, Any]:
    from app.ai.teacher_judge import chat_transport
    from app.ai.teacher_judge.machine_context import format_machine_context
    from app.ai.teacher_judge.schemas import TeacherJudgeRubricChatMessage

    capture = _LogCapture()
    original_call = chat_transport.call_vllm_message
    model_requests = 0

    async def counted_call(*args: Any, **kwargs: Any) -> Any:
        nonlocal model_requests
        model_requests += 1
        return await original_call(*args, **kwargs)

    chat_transport.call_vllm_message = counted_call
    teacher_logger = logging.getLogger("app.ai")
    previous_level = teacher_logger.level
    teacher_logger.setLevel(logging.INFO)
    teacher_logger.addHandler(capture)
    started = time.perf_counter()
    record: dict[str, Any] = {
        "case_id": case.case_id,
        "round": round_no,
        "input": case.message,
        "attachment": case.attachment_text or None,
        "machines": [entry["display_label"] for entry in case.machines],
    }
    common = {
        "rubric_context": json.dumps({"items": []}),
        "template_key": "linux",
        "template_commands": [],
        "machine_context": format_machine_context(case.machines),
        "machine_entries": case.machines,
        "rubric_available": True,
    }
    try:
        if case.kind == "attach":
            attachment = SimpleNamespace(
                original_filename="rubric.txt", extracted_text=case.attachment_text
            )
            from app.ai.teacher_judge.attachment_service import attachment_context

            result = await asyncio.wait_for(
                attachment_itemwise.analyze_attachments_itemwise(
                    teacher_message=case.message,
                    attachment_context=attachment_context([attachment]),
                    **common,
                ),
                timeout=ROUND_TIMEOUT_SECONDS,
            )
            record.update(
                reply=result.reply,
                proposal_status=None,
                tool_calls=None,
                item_results=[
                    {
                        "source_label": row.get("source_label"),
                        "title": row.get("title"),
                        "status": row.get("status"),
                        "missing_information": row.get("missing_information"),
                        "detail": row.get("detail"),
                    }
                    for row in result.item_results
                ],
                proposal=_public_proposal(result.proposal),
                proposal_count=len(result.proposal or []),
                error_detail=getattr(result, "error", None),
            )
            record.update(staged_count=record["proposal_count"], created_count=record["proposal_count"], updated_count=0)
        else:
            result = await asyncio.wait_for(
                service.chat_with_rubric(
                    [TeacherJudgeRubricChatMessage(role="user", content=case.message)],
                    **common,
                ),
                timeout=ROUND_TIMEOUT_SECONDS,
            )
            staged, created, updated = _tool_call_counts(result.tool_calls)
            record.update(
                reply=result.reply,
                proposal_status=result.proposal_status,
                tool_calls=result.tool_calls,
                conversation_focus=result.conversation_focus,
                proposal=_public_proposal(result.proposal),
                proposal_count=len(result.proposal or []),
                staged_count=staged,
                created_count=created,
                updated_count=updated,
            )
        metrics = getattr(result, "metrics", None)
        record["metrics"] = dict(metrics) if isinstance(metrics, dict) else str(metrics)
    except Exception as exc:  # noqa: BLE001 - 實打要記錄任何失敗，不中斷其他 case
        # 先遮蔽再截斷：先截斷的話金鑰剛好被切成兩半，遮蔽就找不回完整金鑰、留下片段。
        from app.ai.system_config import system_ai_env

        record["error"] = _redact_secrets(
            f"{type(exc).__name__}: {exc}", [system_ai_env.vllm_api_key]
        )[:500]
    finally:
        chat_transport.call_vllm_message = original_call
        teacher_logger.removeHandler(capture)
        teacher_logger.setLevel(previous_level)
    record["model_requests"] = model_requests
    record["tool_budget_exhausted"] = any(
        TOOL_BUDGET_LOG_MARKER in line for line in capture.lines
    )
    record["elapsed_seconds"] = round(time.perf_counter() - started, 2)
    record["rate_limited"] = _was_rate_limited(capture.lines)
    record["server_log"] = capture.lines[-30:]
    return record


def _effective_endpoint() -> dict[str, str]:
    from app.ai.system_config import system_ai_env

    parts = urlsplit(system_ai_env.vllm_base_url)
    return {
        "base_url": f"{parts.scheme}://{parts.netloc}{parts.path}",
        "model": system_ai_env.vllm_model_name,
    }


async def _warm_up_model() -> None:
    """跟後端啟動時一樣先判斷模型能力，第一輪的請求才不會在判斷完成前組好。"""
    from app.ai.system_config import system_ai_env
    from app.infrastructure.ai.model_capabilities import warm_up

    await warm_up(system_ai_env.vllm_model_name.strip(), base_url=system_ai_env.vllm_base_url, api_key=system_ai_env.vllm_api_key)


def _build_report(
    cases: list[Case],
    rounds: int,
    results: list[dict[str, Any]],
    endpoint: dict[str, str],
    *,
    interrupted: bool = False,
    complete: bool = True,
) -> dict[str, Any]:
    return {
        "report_version": REPORT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "endpoint": endpoint,
        "rounds": rounds,
        "cases_run": [case.case_id for case in cases],
        "results": list(results),
        "interrupted": interrupted,
        "complete": complete,
    }


async def run_live(
    cases: list[Case],
    pause_seconds: float = ROUND_PAUSE_SECONDS,
    rounds: int = ROUNDS,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    from app.ai.teacher_judge import service
    from app.infrastructure.ai import close_ai_clients

    endpoint = _effective_endpoint()
    results: list[dict[str, Any]] = []
    first = True
    interrupted = False
    try:
        await _warm_up_model()
        for case in cases:
            for round_no in range(1, rounds + 1):
                if not first:
                    await asyncio.sleep(pause_seconds)
                first = False
                record = await run_round(case, round_no, service)
                if record.get("rate_limited"):
                    first_attempt = record
                    print(  # noqa: T201
                        f"{case.case_id} 第 {round_no} 輪被上游 429 限流，"
                        f"等待 {RATE_LIMIT_WAIT_SECONDS}s 後重試一次",
                        flush=True,
                    )
                    await asyncio.sleep(RATE_LIMIT_WAIT_SECONDS if pause_seconds else 0)
                    record = await run_round(case, round_no, service)
                    record["retried_after_429"] = True
                    record["first_attempt"] = first_attempt
                    if record.get("rate_limited") and not record.get("error"):
                        record["error"] = "上游 429 限流，重試後仍被限流"
                results.append(record)
                if on_progress is not None:
                    on_progress(
                        _build_report(
                            cases, rounds, results, endpoint, complete=False
                        )
                    )
                state = "ERROR" if record.get("error") else case.summary(record)
                print(  # noqa: T201
                    f"{case.case_id} 第 {round_no}/{rounds} 輪 {state} "
                    f"{record['elapsed_seconds']}s",
                    flush=True,
                )
    except (KeyboardInterrupt, asyncio.CancelledError):
        interrupted = True
    finally:
        await close_ai_clients()
    return _build_report(
        cases,
        rounds,
        results,
        endpoint,
        interrupted=interrupted,
        complete=not interrupted,
    )


# ---------------------------------------------------------------- 報告


def render_log(report: dict[str, Any]) -> str:
    """人工檢查用全文：回覆、工具呼叫統計、伺服器端記錄。"""
    lines = [
        f"# AI 導師 P1 實打記錄 {report['generated_at']}",
        f"endpoint={report['endpoint']['base_url']} model={report['endpoint']['model']}",
        "",
    ]
    for record in report["results"]:
        case = CASES_BY_ID[record["case_id"]]
        failures = [] if record.get("error") else round_failures(case, record)
        lines += [
            "=" * 78,
            f"[{record['case_id']}] 第 {record['round']} 輪  {record['elapsed_seconds']}s  "
            f"預期：{case.expected}",
            f"輸入：{record['input']}",
        ]
        if record.get("attachment"):
            lines.append(f"附件：\n{record['attachment']}")
        if record.get("error"):
            lines.append(f"例外：{record['error']}")
        lines += [
            f"proposal_status={record.get('proposal_status')} "
            f"新增={record.get('created_count')} 修改={record.get('updated_count')} "
            f"提案數={record.get('proposal_count')} 模型請求={record.get('model_requests')} "
            f"輪數用盡={record.get('tool_budget_exhausted')}",
            "--- 回覆全文 ---",
            str(record.get("reply") or ""),
            "--- 提案 ---",
            *(f"- {json.dumps(item, ensure_ascii=False)}" for item in record.get("proposal") or []),
        ]
        if record.get("item_results"):
            lines.append("--- 逐項結果 ---")
            lines += [
                f"- {json.dumps(row, ensure_ascii=False)}" for row in record["item_results"]
            ]
        if record.get("tool_calls"):
            lines.append("--- 工具呼叫（前端狀態列資料來源） ---")
            lines += [
                f"- {json.dumps(call, ensure_ascii=False)}" for call in record["tool_calls"]
            ]
        if record.get("conversation_focus"):
            lines.append(
                f"--- conversation_focus ---\n{json.dumps(record['conversation_focus'], ensure_ascii=False)}"
            )
        if record.get("server_log"):
            lines.append("--- 伺服器端記錄 ---")
            lines += record["server_log"]
        if record.get("first_attempt"):
            first_attempt = record["first_attempt"]
            lines += [
                "--- 第一次嘗試（429 限流，重試結果如上） ---",
                f"例外：{first_attempt.get('error') or '無'}",
                str(first_attempt.get("reply") or ""),
            ]
        lines.append(
            "自動判定：" + ("符合" if not failures and not record.get("error") else "不符 → " + "；".join(failures))
        )
        lines.append("")
    return "\n".join(lines)


def _redact_secrets(value: Any, hidden: list[str]) -> Any:
    """遞迴遮蔽報告：已知金鑰原值換成 <redacted>；空字串不取代（否則會插滿字串）。"""
    if isinstance(value, str):
        for secret in hidden:
            if secret:
                value = value.replace(secret, "<redacted>")
        return value
    if isinstance(value, list):
        return [_redact_secrets(item, hidden) for item in value]
    if isinstance(value, dict):
        return {key: _redact_secrets(item, hidden) for key, item in value.items()}
    return value


def write_report(report: dict[str, Any]) -> dict[str, Any]:
    from app.ai.system_config import system_ai_env

    # 寫 JSON 與 render_log 之前先遮蔽，否則例外訊息或 app.ai 日誌帶出的金鑰會原樣落檔。
    # 只遮蔽寫出的副本，不改呼叫端手上的 report；回傳遮蔽後的副本供主控台判定使用。
    report = _redact_secrets(report, [system_ai_env.vllm_api_key])
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    json_tmp = REPORT_JSON.with_name(f"{REPORT_JSON.name}.tmp")
    log_tmp = REPORT_LOG.with_name(f"{REPORT_LOG.name}.tmp")
    json_tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    log_tmp.write_text(render_log(report), encoding="utf-8")
    os.replace(json_tmp, REPORT_JSON)
    os.replace(log_tmp, REPORT_LOG)
    return report


def check_report(report: dict[str, Any]) -> int:
    """只讀已存的 report 重新判定；回傳結束碼（有任何 NEEDS_REVIEW 為 1）。"""
    ran = [case_id for case_id in report.get("cases_run", []) if case_id in CASES_BY_ID]
    by_case: dict[str, list[dict[str, Any]]] = {case_id: [] for case_id in ran}
    for record in report.get("results", []):
        if record["case_id"] in by_case:
            by_case[record["case_id"]].append(record)
    print(f"{'case':<14}{'預期':<48}{'各輪實際':<44}結果")  # noqa: T201
    exit_code = 0
    details: list[str] = []
    if report.get("interrupted") or ("complete" in report and not report["complete"]):
        exit_code = 1
        details.append("執行被中斷，報告不完整")
    rounds = int(report.get("rounds") or ROUNDS)
    for case_id in ran:
        case = CASES_BY_ID[case_id]
        records = sorted(by_case[case_id], key=lambda record: record["round"])
        verdict, notes = evaluate_rounds(case, records, rounds)
        actual = " / ".join(
            "ERROR" if record.get("error") else case.summary(record) for record in records
        )
        print(f"{case_id:<14}{case.expected[:46]:<48}{actual[:42]:<44}{verdict}")  # noqa: T201
        if verdict != "PASS":
            exit_code = 1
            details += [f"[{case_id}] {note}" for note in notes]
    skipped = [case.case_id for case in CASES if case.case_id not in ran]
    if skipped:
        print(f"本次未執行：{', '.join(skipped)}")  # noqa: T201
    if details:
        print("\nNEEDS_REVIEW 說明（請讀 latest.log 人工判斷）：")  # noqa: T201
        print("\n".join(details))  # noqa: T201
    return exit_code


def list_cases(cases: list[Case]) -> None:
    endpoint = _effective_endpoint()
    print(f"endpoint={endpoint['base_url']} model={endpoint['model']}（未送出任何請求，加 --live 才會實打）")  # noqa: T201
    for case in cases:
        print(f"- {case.case_id:<14} tags={','.join(case.tags):<24} 涵蓋={case.covers}\n    預期：{case.expected}")  # noqa: T201


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", action="store_true", help="實際送出推論請求")
    parser.add_argument("--check", action="store_true", help="只讀 latest.json 重新判定，不送請求")
    parser.add_argument("--case", action="append", default=[], help="只跑指定 case，可重複")
    parser.add_argument("--tag", action="append", default=[], help="只跑含此標籤的 case，可重複")
    parser.add_argument(
        "--pause", type=float, default=ROUND_PAUSE_SECONDS, help="輪與輪之間的停頓秒數（避免 Campus RPM 限流）"
    )
    parser.add_argument("--rounds", type=int, default=ROUNDS, help="每個 case 跑幾輪（預設 3，寫進報告，--check 照報告的輪數判定）")
    args = parser.parse_args(argv)
    if args.rounds < 1:
        parser.error("--rounds 至少 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.check:
        if not REPORT_JSON.exists():
            print(f"找不到 {REPORT_JSON}，請先執行 --live", file=sys.stderr)  # noqa: T201
            return 2
        return check_report(json.loads(REPORT_JSON.read_text(encoding="utf-8")))
    cases = select_cases(args.case, args.tag)
    if not args.live:
        list_cases(cases)
        return 0
    try:
        report = asyncio.run(
            run_live(cases, args.pause, args.rounds, on_progress=write_report)
        )
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("執行被中斷，已完成輪次已寫入報告", file=sys.stderr)  # noqa: T201
        return 1
    # 用遮蔽後的副本判定：evaluate_rounds 會把 error 原文印到主控台，未遮蔽會洩漏金鑰。
    written = write_report(report)
    print(f"已寫入 {REPORT_JSON} 與 {REPORT_LOG}")  # noqa: T201
    return check_report(written)


if __name__ == "__main__":
    raise SystemExit(main())
