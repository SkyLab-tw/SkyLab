from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Any

import httpx

from app.ai.monitoring import usage_metrics
from app.ai.role_contracts import OutputMode, RoleContract
from app.ai.template_recommendation.config import settings
from app.ai.template_recommendation.node_service import summarize_device_nodes
from app.ai.template_recommendation.prompt import (
    build_fast_ai_plan_prompt,
)
from app.ai.template_recommendation.schemas import (
    PRESET_RESOURCE_BASELINES,
    ChatMessage,
    ChatRequest,
    DeviceNode,
    ExtractedIntent,
    IntakeFactsContext,
    RecommendationRequest,
)
from app.ai.utils import (
    apply_thinking_control,
    ensure_form_context_within_limits,
    keyword_spans,
    mentions_term,
    safe_bool,
    safe_int,
)
from app.core.i18n import t
from app.exceptions import AppError, UpstreamServiceError
from app.infrastructure.ai import VLLMRequestProfile
from app.infrastructure.ai.template_recommendation import client
from app.models.user import UserRole

logger = logging.getLogger(__name__)

TEMPLATE_CHAT_CONTRACT = RoleContract(
    role_id="template_recommendation",
    output_mode=OutputMode.MODEL_FREE_TEXT,
    contract_version="template-recommendation-v1",
    fallback_key="template_recommendation.scope_clarification",
)
TEMPLATE_RECOMMENDATION_CONTRACT = RoleContract(
    role_id="template_recommendation",
    output_mode=OutputMode.MODEL_ACTION,
    contract_version="template-recommendation-v1",
    fallback_key="template_recommendation.scope_clarification",
)
TEMPLATE_ADHERENCE_FALLBACK = (
    "我只能協助規劃 SkyLab 的 VM、LXC 與硬體資源；請描述工作負載、作業系統與資源需求。"
)

MIN_VM_DISK_GB = 20
MIN_LXC_DISK_GB = 8

# 只放真的指名 Windows 的字。GUI、遠端桌面、RDP 也可能是 Linux 桌面（xrdp、VNC），
# 放這裡會讓要 Linux 桌面的人被配到 Windows 映像；那些字在 DESKTOP_KEYWORDS。
WINDOWS_KEYWORDS = (
    "windows",
    "window",
    "win11",
    "win10",
)

GPU_KEYWORDS = (
    "gpu",
    "cuda",
    "nvidia",
    "pytorch",
    "tensorflow",
    "llm",
    "stable diffusion",
    "comfyui",
    "yolo",
    "ai training",
    "inference",
    "模型訓練",
    "模型推論",
    "深度學習",
    "機器學習",
    "顯卡",
    "加速卡",
    "訓練模型",
    "跑模型",
)

DATABASE_KEYWORDS = (
    "database",
    "db",
    "mysql",
    "postgres",
    "postgresql",
    "mariadb",
    "mongodb",
    "redis",
    "sql",
    "資料庫",
    "關聯式資料庫",
    "資料庫伺服器",
    "儲存資料",
    "存資料",
)

PUBLIC_WEB_KEYWORDS = (
    "public",
    "internet",
    "external",
    "domain",
    "webhook",
    "public ip",
    "public-ip",
    "外網",
    "公開網路",
    "網際網路",
    "網域",
    "域名",
    "公開存取",
    "對外服務",
    "外部連線",
    "公網",
)


# 只用在推薦的需求判斷，不併進 GPU_KEYWORDS：intake 用那份表判斷「GPU 這題答了沒」，
# 選「AI 訓練」當用途不該順便把 GPU 題當成已回答。
_GPU_WORKLOAD_HINTS = ("ai 訓練", "ai訓練", "顯示卡")
# 圖形桌面會把選擇推向 VM，但不代表要 Windows（Linux 桌面也是桌面）。
DESKTOP_KEYWORDS = (
    "圖形桌面",
    "桌面環境",
    "遠端桌面",
    "圖形介面",
    "視窗",
    "gui",
    "vnc",
    "rdp",
    "remote desktop",
)
_NEGATIONS = (
    "不需要",
    "不要",
    "不用",
    "不必",
    "無需",
    "取消",
    "沒有要",
    "用不到",
    "不會用到",
    "不會需要",
    "不會有",
    "不會使用到",
    "no",
    "without",
    "don't need",
)
_UNSURE = ("不確定", "你幫我判斷", "都可以")
# 否定詞與關鍵字之間可能還隔著同句提到的其他需求（「不需要 GPU 或 Windows」），
# 往前剝字時把結尾的關鍵字也剝掉再看一次；長的先剝，避免「database」
# 只剝掉尾巴的「db」
_DEMAND_KEYWORDS_BY_LENGTH = tuple(
    sorted(
        {
            *GPU_KEYWORDS,
            *_GPU_WORKLOAD_HINTS,
            *WINDOWS_KEYWORDS,
            *DESKTOP_KEYWORDS,
            *DATABASE_KEYWORDS,
            *PUBLIC_WEB_KEYWORDS,
        },
        key=len,
        reverse=True,
    )
)


def _contains_any(text: str, keywords: tuple[str, ...]) -> bool:
    return mentions_term(text, keywords)


def _extract_user_signal_flags(messages: list[ChatMessage]) -> dict[str, bool]:
    user_text = "\n".join(
        str(message.content)
        for message in messages
        if str(message.role).strip().lower() == "user"
    )

    normalized_text = _normalize_user_text_for_intent(user_text)

    return {
        "needs_windows": _contains_any(normalized_text, WINDOWS_KEYWORDS),
        "needs_desktop": _contains_any(normalized_text, DESKTOP_KEYWORDS),
        "requires_gpu": _contains_any(
            normalized_text, GPU_KEYWORDS + _GPU_WORKLOAD_HINTS
        ),
        "needs_database": _contains_any(normalized_text, DATABASE_KEYWORDS),
        "needs_public_web": _contains_any(normalized_text, PUBLIC_WEB_KEYWORDS),
    }


# 子句邊界：否定只在同一個子句內有效，逗號後面的話不該把前面的否定帶過來
_CLAUSE_DELIMITERS = "，。！？、；：,.;!?\n"
# 關鍵字前面夾在否定詞與關鍵字之間的少量字（「不需要用到 GPU」「不要獨立顯卡」）
_NEGATION_FILLERS = (
    "用到",
    "使用",
    "獨立的",
    "獨立",
    "任何",
    "nvidia",
    "有",
    "用",
    "架",
    "連",
    "a",
)
# 兩個需求之間的連接詞：前一個需求的否定可以經由連接詞帶到後一個需求
# （「不需要 GPU 或 Windows」）。只有空白隔開同一組關鍵字時（「不需要 GPU
# 加速卡」）仍可往前看；動詞填充字（用／架／連／有）是另一個需求的開始，
# 不可把前面的否定帶過去（「不用 GPU 用 Windows」）
_CONJUNCTIONS = ("或", "和", "及", "與", "or", "and")
# 動詞填充字：剝掉後不可再剝前面的關鍵字，否則會把前一個需求的否定誤帶過來
_NEGATION_VERB_FILLERS = ("用", "架", "連", "有")
_SUFFIX_NEGATION_PHRASES = ("not needed", "not required", "no need", "no longer needed")
# 否定詞後面只剩語尾時才算否定前面的關鍵字（「GPU 不需要了」）；後面還接受詞
# 或形容（「不要 Windows」「不用太好」）時，否定的是那個受詞或程度，不是關鍵字
_SUFFIX_TAILS = ("謝謝", "用到", "了", "喔", "啦", "吧")
# 關鍵字後面先接的少量字（「GPU 就不用了」），比對否定詞前先略過
_SUFFIX_LEAD_INS = ("應該", "就", "都")


def _ends_with_negation_word(remaining: str) -> bool:
    for word in _NEGATIONS:
        if word.isascii():
            # 英文否定詞要整個字比對：結尾是「no」或「without」的其他字
            # （例如 notebook）不算否定
            if remaining.endswith(word) and (
                len(remaining) == len(word)
                or not (remaining[-len(word) - 1].isascii() and remaining[-len(word) - 1].isalnum())
            ):
                return True
        elif remaining.endswith(word):
            return True
    return False


def _prefix_is_negated(prefix: str, keywords: tuple[str, ...] = ()) -> bool:
    remaining = prefix
    # 剝掉關鍵字時能往前看的程度：True 可剝任何關鍵字；"same_group" 只可
    # 剝與這次判斷同一組（keywords）的關鍵字；False 不可剝。空白分隔時降為
    # "same_group"（「不需要 GPU 加速卡」兩個詞是同一個需求），動詞填充字
    # （用／架／連／有）隔開時降為 False（另一個需求的開始，不可帶否定過去）
    peel_mode: bool | str = True
    while remaining:
        if remaining != remaining.rstrip():
            remaining = remaining.rstrip()
            peel_mode = "same_group"
            continue
        if _ends_with_negation_word(remaining):
            return True
        # 先直接比對否定詞；比對不到時才剝掉夾在中間的字再看一次，
        # 避免「不用」被剝成「不」而漏判
        for conjunction in sorted(_CONJUNCTIONS, key=len, reverse=True):
            if remaining.endswith(conjunction) and (
                not conjunction.isascii()
                or len(remaining) == len(conjunction)
                or not (
                    remaining[-len(conjunction) - 1].isascii()
                    and remaining[-len(conjunction) - 1].isalnum()
                )
            ):
                remaining = remaining[: -len(conjunction)].rstrip()
                peel_mode = True
                break
        else:
            for filler in _NEGATION_FILLERS:
                if remaining.endswith(filler) and len(remaining) > len(filler):
                    remaining = remaining[: -len(filler)].rstrip()
                    if filler in _NEGATION_VERB_FILLERS:
                        peel_mode = False
                    break
            else:
                # 關鍵字前面可能還隔著同句提到的其他需求（「不需要 GPU 或 Windows」
                # 查 Windows 時前文有 gpu、「不需要 GPU 加速卡」查加速卡時前文有 gpu）：
                # 把結尾的關鍵字也剝掉再看一次；空白隔開時只剝同一組的關鍵字，
                # 動詞填充字隔開時不可剝（「不用 GPU Windows」不可把 GPU 的
                # 否定帶到 Windows）
                for keyword in _DEMAND_KEYWORDS_BY_LENGTH:
                    if remaining.endswith(keyword) and len(remaining) > len(keyword):
                        if peel_mode is False:
                            return False
                        if peel_mode == "same_group" and keyword not in keywords:
                            return False
                        had_space_before = remaining[-len(keyword) - 1].isspace()
                        remaining = remaining[: -len(keyword)].rstrip()
                        if had_space_before:
                            peel_mode = "same_group"
                        break
                else:
                    return False
    return False


def _is_only_suffix_tails(remainder: str) -> bool:
    remainder = remainder.strip()
    while remainder:
        for tail in _SUFFIX_TAILS:
            if remainder == tail:
                return True
            if remainder.startswith(tail):
                remainder = remainder[len(tail) :].strip()
                break
        else:
            return False
    return True


def _suffix_is_negated(suffix: str) -> bool:
    # 否定詞前面可能先有「就」「應該」「都」（「GPU 就不用了」），先略過再比對
    while suffix:
        for lead in _SUFFIX_LEAD_INS:
            if suffix.startswith(lead):
                suffix = suffix[len(lead) :].strip()
                break
        else:
            break
    # 中文否定詞只在它之後子句就結束（只剩語尾）時才否定前面的關鍵字
    for word in sorted(
        (word for word in _NEGATIONS if not word.isascii()), key=len, reverse=True
    ):
        if suffix.startswith(word):
            return _is_only_suffix_tails(suffix[len(word) :])
    # 英文後綴只認完整的否定片語；單獨的 no／without 不算（「node」「notes」
    # 等字以 no 開頭，但不是否定）
    for phrase in _SUFFIX_NEGATION_PHRASES:
        if suffix.startswith(phrase) and (
            len(suffix) == len(phrase)
            or not (suffix[len(phrase)].isascii() and suffix[len(phrase)].isalnum())
        ):
            return True
    return False


def _last_mention_is_negated(text: str, keywords: tuple[str, ...]) -> bool:
    """這句話最後一次提到這類需求時是不是在否定它。

    要看「最後一次」：前端的記憶區塊依序是原始目標、已回答的事實、本輪要求，
    原始目標說要 GPU、後來改口不需要時，只看第一次出現會永遠關不掉。
    否定詞可以出現在關鍵字前面（「不需要用到 GPU」）或後面（「GPU 不需要」），
    前後都只看同一個子句，標點切開的部分不算。
    """
    spans = [
        found[-1] for keyword in keywords if (found := keyword_spans(text, keyword))
    ]
    if not spans:
        return False
    # 關鍵字會互相包含（mysql 裡有 sql）：從蓋住最後那個位置的最長字開始往前看，
    # 否則「不要mysql」會只看到「不要my」
    last_start = max(start for start, _ in spans)
    mention_start = min(start for start, end in spans if start <= last_start < end)
    mention_end = max(
        end for start, end in spans if start == mention_start and end > mention_start
    )
    clause_start = 0
    for delimiter in _CLAUSE_DELIMITERS:
        clause_start = max(clause_start, text.rfind(delimiter, 0, mention_start) + 1)
    clause_end = len(text)
    for delimiter in _CLAUSE_DELIMITERS:
        position = text.find(delimiter, mention_end)
        if position != -1:
            clause_end = min(clause_end, position)
    # 保留結尾的空白：它代表前一個關鍵字與這個關鍵字之間有分隔，
    # _prefix_is_negated 要據此決定能不能把前面的否定帶過來
    prefix = text[clause_start:mention_start].lstrip()
    suffix = text[mention_end:clause_end].strip()
    return _prefix_is_negated(prefix, keywords) or _suffix_is_negated(suffix)


def _apply_intake_facts(
    flags: dict[str, bool],
    facts: IntakeFactsContext,
    conversation_text: str = "",
) -> bool:
    """配置模式問到的答案優先於關鍵字猜測。

    回傳使用者有沒有明確回答「不需要 GPU」：GPU 題答了否定才算，
    「不確定」交給系統判斷、其餘答案都算需要，不可跟「沒提到 GPU」混為一談。
    """
    purpose = _normalize_user_text_for_intent(facts.purpose or "")
    gpu = _normalize_user_text_for_intent(facts.gpu or "")
    gpu_declined = False
    if gpu:
        if _contains_any(gpu, _UNSURE):
            # 交給系統判斷：看用途是不是 GPU 類的工作
            flags["requires_gpu"] = _contains_any(
                purpose, GPU_KEYWORDS + _GPU_WORKLOAD_HINTS
            )
        elif _contains_any(gpu, _NEGATIONS):
            flags["requires_gpu"] = False
            gpu_declined = True
        else:
            flags["requires_gpu"] = True
    display = _normalize_user_text_for_intent(facts.display or "")
    if display:
        if _contains_any(display, _UNSURE):
            # 「不確定，你幫我判斷」不是否定答案：比照 GPU 看用途，
            # 並保留對話裡已經判出的旗標，不要覆寫成 False。但整段對話
            # 最後一次提到 Windows／桌面若是否定，就不可用用途把旗標
            # 重新打開（前端最後補的摘要訊息看不到前一則的否定）
            windows_negated = bool(conversation_text) and _last_mention_is_negated(
                conversation_text, WINDOWS_KEYWORDS
            )
            desktop_negated = bool(conversation_text) and _last_mention_is_negated(
                conversation_text, DESKTOP_KEYWORDS
            )
            flags["needs_windows"] = not windows_negated and (
                bool(flags.get("needs_windows"))
                or _contains_any(purpose, WINDOWS_KEYWORDS)
            )
            flags["needs_desktop"] = not desktop_negated and (
                bool(flags.get("needs_desktop"))
                or flags["needs_windows"]
                or _contains_any(purpose, DESKTOP_KEYWORDS + ("桌面",))
            )
        else:
            flags["needs_windows"] = "windows" in display or "win1" in display
            flags["needs_desktop"] = flags["needs_windows"] or _contains_any(
                display, DESKTOP_KEYWORDS + ("桌面",)
            )
    return gpu_declined


# 申請表單的時段最多只能排到 90 天後
MAX_SCHEDULE_DAYS = 90
_CJK_AMOUNTS = {
    "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "半": 0.5,
}
# 量詞全部設上限、「個」前後的空白只有一種切法：使用者輸入整串 0 或空白時
# 回溯不會變成多項式時間（CodeQL py/polynomial-redos）
_DURATION_PATTERN = re.compile(
    r"(?<!\d)(\d{1,3}(?:\.\d{1,2})?|[一二兩三四五六七八九十半])"
    r"(?:\s{0,3}個)?\s{0,3}"
    r"(月|週|周|星期|禮拜|天|日|months?|weeks?|days?)",
    re.IGNORECASE,
)


def parse_duration_days(text: str | None) -> int | None:
    """把「3天」「2周」「1個月」這類使用時間換成天數；講不出長度就回 None。"""
    text = (text or "").strip()
    if not text:
        return None
    if "學期" in text or "semester" in text.lower():
        return MAX_SCHEDULE_DAYS
    match = _DURATION_PATTERN.search(text)
    if not match:
        return None
    amount, unit = match.groups()
    value = float(amount) if amount[0].isdigit() else _CJK_AMOUNTS[amount]
    unit = unit.lower()
    per_unit = 30 if unit[0] in "月m" else 7 if unit[0] in "週周星禮w" else 1
    return min(max(round(value * per_unit), 1), MAX_SCHEDULE_DAYS)


def _schedule_days(option: Any) -> int:
    # 時段的結束時間固定是當地 23:59:59，當天任何時刻開始都算同一個日曆天：
    # 直接進位即可，晚上 22:00 後開始的 14 天時段也還是 14 天，不扣時區誤差
    seconds = (option.end_at - option.start_at).total_seconds()
    return max(math.ceil(seconds / 86400), 1)


def _schedule_for_duration(options: list[Any], days: int | None) -> Any | None:
    """挑長度剛好的時段；排不滿就挑最長的較短時段，不替使用者多申請。"""
    if not days or not options:
        return None
    exact = next((option for option in options if _schedule_days(option) == days), None)
    if exact:
        return exact
    shorter = [option for option in options if _schedule_days(option) < days]
    if shorter:
        return max(shorter, key=_schedule_days)
    return min(options, key=_schedule_days)


def _period_days(start_at: datetime, end_at: datetime) -> int:
    """表單時段的長度（天），與 _schedule_days 的取整方式一致。"""
    return max(math.ceil((end_at - start_at).total_seconds() / 86400), 1)


def _schedule_starting_at(
    options: list[Any], start_at: datetime, days: int | None
) -> Any | None:
    """挑從使用者選定的開始日出發、長度剛好的時段；沒有就不硬湊。"""
    if not days:
        return None
    return next(
        (
            option
            for option in options
            if option.start_at == start_at and _schedule_days(option) == days
        ),
        None,
    )


def _end_after_days(start_at: datetime, days: int) -> datetime:
    """從開始時間起經過 duration 天的結束時間（立即模式用）。"""
    return start_at + timedelta(days=days) - timedelta(seconds=1)


def _end_of_day_after_days(
    start_at: datetime, days: int, reference_end_at: datetime | None = None
) -> datetime:
    """第 days 個日曆天的當地日尾（預約模式用，與 schedule_options 慣例一致）。

    以開始日的「日曆日」為準：start_at 是「現在」（例如 14:00）時，直接加
    天數再扣一秒會把結束時間落在第 days+1 個日曆天，前端再推到當天
    23:59 就多一天（90 天還可能碰到表單的範圍上限）。

    後端不知道使用者時區，前端送來的 start_at／end_at 都是 UTC，固定對齊
    到 UTC 的 23:59:59 會讓台北時間多出一個日曆天。因此把參考日尾的時分秒
    套到 start_at 的日期，若結果早於或等於 start_at 就加一天，得到開始日
    當地的日尾，再往後加 days-1 天。參考日尾優先用 schedule_options[0] 的
    end_at（前端組這些時段時結束一定是當地 23:59:59），沒有 schedule_options
    時才用表單原本的 end_at（預約模式手填的任意時刻），都要先轉成 UTC 再取
    時分秒；start_at 有時區時也先轉成 UTC，避免把 UTC 的時分秒套到當地日期。
    完全沒有參考值時無法得知時區，不猜 UTC 日尾，退回 _end_after_days 的
    「經過 days 天再扣一秒」。
    """
    if reference_end_at is None:
        return _end_after_days(start_at, days)
    if start_at.tzinfo is not None:
        start_at = start_at.astimezone(timezone.utc)
    reference_utc = (
        reference_end_at
        if reference_end_at.tzinfo is None
        else reference_end_at.astimezone(timezone.utc)
    )
    candidate = start_at.replace(
        hour=reference_utc.hour,
        minute=reference_utc.minute,
        second=reference_utc.second,
        microsecond=0,
    )
    if candidate <= start_at:
        candidate += timedelta(days=1)
    return candidate + timedelta(days=max(days - 1, 0))


def infer_intent_from_chat(
    request: ChatRequest, actor_role: UserRole | str | None = None
) -> ExtractedIntent:
    """Build a fast intent seed locally; the planner still interprets full chat context.

    ``actor_role`` 是登入者的實際角色（路由以 ``current_user.role`` 傳入）；
    沒有傳入時一律當學生。對話裡出現「老師」等字只代表使用者在談老師，
    不能拿來判定登入者是老師。
    """
    recent = request.messages[-12:]
    user_texts = [
        str(message.content).strip()
        for message in recent
        if str(message.role).strip().lower() == "user" and str(message.content).strip()
    ]
    default_goal = "請依目前表單內容提供完整配置建議"
    goal_summary = "\n".join(user_texts)[-4000:]
    # RecommendationRequest.goal 要求至少 3 字；「hi」「好的」這種短句要補上預設目標，
    # 否則在 route 建 RecommendationRequest 時會丟 ValidationError 變成 500
    if len(goal_summary.strip()) < 3:
        goal_summary = (
            f"{default_goal}：{goal_summary}" if goal_summary else default_goal
        )
    flags = _extract_user_signal_flags(recent)
    normalized = _normalize_user_text_for_intent(goal_summary)

    # 否定要看全部使用者訊息裡最後一次提到該需求的地方：前端最後補的
    # 摘要訊息不含前一則的否定，只看最後一則會把「不要 Windows」漏掉。
    # 用依序串起來的 normalized 保住兩種改口順序（先要後不要、先不要後要）。
    for flag, keywords in (
        ("requires_gpu", GPU_KEYWORDS + _GPU_WORKLOAD_HINTS),
        ("needs_windows", WINDOWS_KEYWORDS),
        ("needs_desktop", DESKTOP_KEYWORDS),
        ("needs_database", DATABASE_KEYWORDS),
        ("needs_public_web", PUBLIC_WEB_KEYWORDS),
    ):
        if _last_mention_is_negated(normalized, keywords):
            flags[flag] = False
    gpu_declined = False
    if request.intake_facts is not None:
        gpu_declined = _apply_intake_facts(flags, request.intake_facts, normalized)
    # 角色只看實際登入者：學生提到老師也不變成老師；文字關鍵字只在登入者
    # 確實是老師時才用來判斷是不是教學用途，其餘角色一律是學生。
    is_teacher = actor_role == UserRole.teacher
    role = "teacher" if is_teacher else "student"
    course_context = (
        "teaching"
        if is_teacher
        and any(word in normalized for word in ("teacher", "教授", "老師", "教學"))
        else (
            "research"
            if any(word in normalized for word in ("research", "研究", "實驗"))
            else "coursework"
        )
    )
    budget_mode = (
        "performance"
        if any(word in normalized for word in ("performance", "效能", "速度優先"))
        else (
            "resource-saving"
            if any(word in normalized for word in ("省資源", "低成本", "節省"))
            else "balanced"
        )
    )
    return ExtractedIntent(
        goal_summary=goal_summary,
        role=role,
        course_context=course_context,
        budget_mode=budget_mode,
        gpu_declined=gpu_declined,
        **flags,
    )


def _normalize_user_text_for_intent(text: str) -> str:
    return str(text or "").casefold().replace("　", " ")


def _minimum_disk_gb(resource_type: str) -> int:
    return MIN_VM_DISK_GB if resource_type == "vm" else MIN_LXC_DISK_GB


def _gpu_option_label(option: dict[str, Any]) -> str:
    description = str(option.get("description") or "").strip()
    mapping_id = str(option.get("mapping_id") or "").strip()
    node = str(option.get("node") or "").strip()
    if description:
        return description
    if mapping_id and node:
        return f"{mapping_id} ({node})"
    return mapping_id or node or "GPU"


def _best_gpu_option(options: list[dict[str, Any]]) -> dict[str, Any] | None:
    available = [
        option for option in options if int(option.get("available_count") or 0) > 0
    ]
    if not available:
        return None
    return sorted(
        available,
        key=lambda option: (
            -int(option.get("available_count") or 0),
            -int(option.get("total_vram_mb") or 0),
            str(option.get("mapping_id") or ""),
        ),
    )[0]


def _build_submission_reason(
    *,
    request: RecommendationRequest,
    resource_type: str,
    service_name: str,
    cores: int,
    memory_mb: int,
    disk_gb: int,
) -> str:
    usage_label = {
        "coursework": t("recommendation.usageLabel.coursework"),
        "teaching": t("recommendation.usageLabel.teaching"),
        "research": t("recommendation.usageLabel.research"),
    }.get(request.course_context, t("recommendation.usageLabel.general"))
    scope_label = (
        t("recommendation.scopeLabel.personal")
        if request.sharing_scope == "personal"
        else t("recommendation.scopeLabel.shared")
    )
    env_label = "LXC" if resource_type == "lxc" else "VM"
    return t(
        "recommendation.submissionReason",
        env=env_label,
        service=service_name,
        scope=scope_label,
        usage=usage_label,
        cores=cores,
        memory=memory_mb,
        disk=disk_gb,
    )


# 前端帶來的選項清單不放進 prompt；模型用的是後端即時查到的 resource_options
_PROMPT_FORM_CONTEXT_EXCLUDE = frozenset(
    {
        "gpu_options",
        "lxc_os_options",
        "vm_os_options",
        "resource_options_from_client",
    }
)


def prompt_form_context(request: RecommendationRequest) -> dict[str, Any] | None:
    """回傳會塞進 prompt 的表單快照（已排除選項清單）。"""
    if not request.form_context:
        return None
    return request.form_context.model_dump(
        mode="json", exclude=set(_PROMPT_FORM_CONTEXT_EXCLUDE)
    )


def ensure_recommendation_form_context_within_limits(
    request: RecommendationRequest,
) -> None:
    """表單快照不算在對話字數上限裡，呼叫模型之前另外擋總量（過大一律 400）。

    路由要在記錄 AI 用量的 try 之前呼叫，客戶端錯誤才不會被記成上游失敗。
    """
    ensure_form_context_within_limits(
        json.dumps(prompt_form_context(request) or {}, ensure_ascii=False, default=str)
    )


async def generate_ai_plan(
    request: RecommendationRequest,
    chat_history: list[ChatMessage],
    *,
    resource_options: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    model_name = settings.VLLM_MODEL_NAME
    if not model_name:
        raise AppError(t("templateRec.modelBindingMissing"), 503)

    user_context = {
        "goal": request.goal,
        "role": request.role,
        "preset": request.preset,
        "course_context": request.course_context,
        "sharing_scope": request.sharing_scope,
        "expected_users": request.expected_users,
        "budget_mode": request.budget_mode,
        "resource_baseline": request.resource_baseline,
        "needs_public_web": request.needs_public_web,
        "needs_database": request.needs_database,
        "requires_gpu": request.requires_gpu,
        "needs_windows": request.needs_windows,
        "needs_desktop": request.needs_desktop,
        "form_context": prompt_form_context(request),
    }
    # 第二道防線：路由應已在記錄用量的 try 之前呼叫
    # ensure_recommendation_form_context_within_limits
    ensure_form_context_within_limits(
        json.dumps(user_context["form_context"] or {}, ensure_ascii=False, default=str)
    )
    resource_options = resource_options or {
        "lxc_os_images": [],
        "vm_operating_systems": [],
        "gpu_options": [],
    }
    gpu_options = list(resource_options.get("gpu_options") or [])
    # 不跟模型要說明文字：說明由伺服器依驗證過的欄位產生（render_plan_summary），
    # 模型的自由文字會寫出清單裡沒有的 GPU 或機型。
    plan_schema = {
        "application_target": {
            "service_name": "short service name, e.g. Node.js 網站",
        },
        "form_prefill": {
            "resource_type": "lxc|vm",
            "mode": "immediate|scheduled",
            "hostname": "string",
            "lxc_os_image": "real-lxc-os-image-or-empty",
            "lxc_template_id": "integer-or-0",
            "vm_template_id": "integer-or-0",
            "gpu_mapping_id": "gpu-mapping-id-or-empty",
            "start_at": "ISO-8601-datetime-or-empty",
            "end_at": "ISO-8601-datetime-or-empty",
            "immediate_no_end": "boolean",
            "cores": "integer",
            "memory_mb": "integer",
            "disk_gb": "integer",
        },
    }
    payload = apply_thinking_control(
        {
            "model": model_name,
            "messages": [
                {
                    "role": "user",
                    "content": build_fast_ai_plan_prompt(
                        user_context=user_context,
                        resource_options={
                            **resource_options,
                            "gpu_options": gpu_options,
                        },
                        plan_schema=plan_schema,
                        conversation_history=[
                            {"role": str(item.role), "content": str(item.content)}
                            for item in chat_history[-12:]
                            if str(item.role).strip().lower() in {"user", "assistant"}
                        ],
                    ),
                }
            ],
            "max_tokens": settings.VLLM_MAX_TOKENS,
            "temperature": settings.VLLM_TEMPERATURE,
            "top_p": settings.VLLM_TOP_P,
            "top_k": settings.VLLM_TOP_K,
            "min_p": settings.VLLM_MIN_P,
            "presence_penalty": settings.VLLM_PRESENCE_PENALTY,
            "repetition_penalty": settings.VLLM_REPETITION_PENALTY,
            "response_format": {"type": "json_object"},
        },
        settings.VLLM_ENABLE_THINKING,
    )

    try:
        started_at = perf_counter()
        started_at_utc = datetime.now(timezone.utc)
        data = await client.create_chat_completion(
            payload,
            profile=VLLMRequestProfile.STRUCTURED_OBJECT,
            timeout=min(float(settings.VLLM_TIMEOUT), settings.VLLM_PLANNER_TIMEOUT),
            request_id=request_id,
        )
        metrics = usage_metrics(
            data,
            perf_counter() - started_at,
            request_id=request_id,
            started_at=started_at_utc,
        )
        elapsed_seconds = metrics["elapsed_seconds"]
        metrics["tokens_per_second"] = (
            round(metrics["completion_tokens"] / elapsed_seconds, 2)
            if elapsed_seconds > 0
            else 0.0
        )
        parsed = json.loads(data["choices"][0]["message"]["content"])
    except httpx.HTTPError:
        # 交給 route 對應成通用的 upstreamError，不把上游網址等細節回給前端
        raise
    except Exception as exc:
        logger.warning("AI plan generation failed", exc_info=True)
        raise UpstreamServiceError(t("aiTemplateRecommendation.upstreamError")) from exc
    # 模型可能回合法 JSON 但不是物件（例如 []），normalize_ai_result 只吃 dict
    if not isinstance(parsed, dict):
        raise UpstreamServiceError(t("aiTemplateRecommendation.upstreamError"))
    return parsed, metrics


def _rule_based_spec(
    request: RecommendationRequest, resource_type: str
) -> dict[str, int]:
    """模型沒給規格時的預設：從身分預設的基準出發，再依需求往上調。"""
    baseline = dict(
        request.resource_baseline.get(resource_type)
        or PRESET_RESOURCE_BASELINES["student_individual"][resource_type]
    )
    cores = int(baseline.get("cpu") or 1)
    memory_mb = int(baseline.get("memory_mb") or 1024)
    disk_gb = int(baseline.get("disk_gb") or _minimum_disk_gb(resource_type))
    if resource_type == "vm" and request.requires_gpu:
        cores, memory_mb, disk_gb = (
            max(cores, 4),
            max(memory_mb, 8192),
            max(disk_gb, 50),
        )
    elif resource_type == "vm" and request.needs_windows:
        cores, memory_mb, disk_gb = (
            max(cores, 2),
            max(memory_mb, 4096),
            max(disk_gb, 64),
        )
    elif resource_type == "vm" and request.needs_desktop:
        cores, memory_mb, disk_gb = (
            max(cores, 2),
            max(memory_mb, 4096),
            max(disk_gb, 32),
        )
    elif request.needs_database:
        memory_mb, disk_gb = max(memory_mb, 2048), max(disk_gb, 20)
    return {
        "cores": cores,
        "memory_mb": memory_mb,
        "disk_gb": max(disk_gb, _minimum_disk_gb(resource_type)),
    }


def _is_windows_label(label: Any) -> bool:
    lowered = str(label or "").casefold()
    return any(
        token in lowered
        for token in (
            "windows",
            "win11",
            "win10",
            "win-server",
            "win_server",
            "win2016",
            "win2019",
            "win2022",
            "win2k",
        )
    )


def _candidate_is_windows(item: dict[str, Any]) -> bool:
    # is_windows 由 ostype 算出，查不到時上游回 False（不是真的不是 Windows）：
    # 只有明確的 True 才直接採用，False 或沒帶時仍看名稱，避免 PVE 短暫
    # 讀不到時名稱寫著 Windows 的來源被當成 Linux
    if item.get("is_windows") is True:
        return True
    return _is_windows_label(item.get("label"))


# 與申請表單（RequestFormPage 的 GPU_MARKER_RE）同一條規則：名稱結尾 -GPU 代表這個
# 來源需要 GPU。表單只在來源需要 GPU 時才顯示 GPU 欄位，其餘情況會清掉已選的 GPU。
_GPU_SOURCE_MARKER = re.compile(r"-gpu$", re.IGNORECASE)


def _vm_source_takes_gpu(item: dict[str, Any], gpu_template_ids: set[int]) -> bool:
    """這個 VM 來源選下去之後，申請表單上能不能選 GPU。"""
    if int(item.get("template_id") or 0) in gpu_template_ids:
        return True
    return bool(_GPU_SOURCE_MARKER.search(str(item.get("label") or "").strip()))


def _default_vm_candidate(
    candidates: list[dict[str, Any]],
    *,
    wants_windows: bool,
    gpu_template_ids: set[int] | None = None,
    gpu_nodes: set[str] | None = None,
    exclude_gpu_sources: bool = False,
    node_connections: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """沒有指定 VM 來源時，挑一個符合需求的，不要盲選第一個。

    ``gpu_template_ids`` 不是 None 代表這次需要 GPU：先在掛得上 GPU 的來源裡挑；
    一個都沒有才退回全部候選。``exclude_gpu_sources`` 代表使用者明確說不需要
    GPU：先在掛不上 GPU 的來源裡挑，一個都沒有才退回全部候選。``gpu_nodes``
    是有空卡的節點：全部候選都有節點時，先在這些節點的來源裡挑；有候選沒帶
    節點（不知道它在哪個連線）時保留它，不要因為不知道就排除。帶了
    ``node_connections``（節點 → 連線 id）時，GPU 只要在同一個連線就算可用，
    不必在來源的節點上；任何一邊的節點查不到連線時也不排除那個來源。
    """
    pool = candidates
    if exclude_gpu_sources:
        pool = [
            item
            for item in candidates
            if not _vm_source_takes_gpu(item, gpu_template_ids or set())
        ] or candidates
    elif gpu_template_ids is not None:
        pool = [
            item
            for item in candidates
            if _vm_source_takes_gpu(item, gpu_template_ids)
        ] or candidates
    if gpu_nodes:
        def _node_of(item: dict[str, Any]) -> str:
            return str(item.get("node") or "").strip()

        def _is_definite_gpu(item: dict[str, Any]) -> bool:
            node = _node_of(item)
            if node in gpu_nodes:
                return True
            if node_connections is None or not node:
                return False
            connection = node_connections.get(node)
            if connection is None:
                return False
            return any(
                node_connections.get(gpu_node) == connection
                for gpu_node in gpu_nodes
                if node_connections.get(gpu_node) is not None
            )

        def _keep_for_gpu(item: dict[str, Any]) -> bool:
            if _is_definite_gpu(item):
                return True
            node = _node_of(item)
            if not node:
                return True
            if node_connections is not None and node_connections.get(node) is None:
                # 節點查不到連線：不要因為不知道就排除
                return True
            return False

        if any(_is_definite_gpu(item) for item in pool):
            pool = [item for item in pool if _keep_for_gpu(item)]
    if wants_windows and pool:
        # GPU／節點條件縮小後的 pool 可能沒有 Windows 來源：要 Windows 時
        # 回到全部候選找，不要退回 pool[0] 挑到 Linux 來源
        if not any(_candidate_is_windows(item) for item in pool):
            windows_in_all = [
                item for item in candidates if _candidate_is_windows(item)
            ]
            if windows_in_all:
                return windows_in_all[0]
    return next(
        (
            item
            for item in pool
            if _candidate_is_windows(item) == wants_windows
        ),
        pool[0],
    )


def rule_based_ai_result(
    request: RecommendationRequest,
    *,
    resource_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """不經模型、只靠需求與候選清單產生的規劃輸入。

    模型逾時、上游錯誤或檢查不放行時用它：使用者已經回答的需求足以規劃出一份
    合理配置，不該只留下一句「已保留你的需求」。輸出仍交給 normalize_ai_result
    逐欄驗證，跟模型的輸出走同一條路。
    """
    goal = _normalize_user_text_for_intent(request.goal)
    application_templates = list((resource_options or {}).get("application_templates") or [])
    for item in application_templates:
        name = str(item.get("name") or "").strip()
        if len(name) < 2 or name.casefold() not in goal:
            continue
        resource_type = "lxc" if str(item.get("resource_type")) == "lxc" else "vm"
        template_id = int(item.get("template_id") or 0)
        return {
            "application_target": {"service_name": name},
            "form_prefill": {
                "resource_type": resource_type,
                "lxc_template_id": template_id if resource_type == "lxc" else 0,
                "vm_template_id": template_id if resource_type == "vm" else 0,
                "cores": item.get("cores"),
                "memory_mb": item.get("memory_mb"),
                "disk_gb": item.get("disk_gb"),
            },
        }
    # 對話沒提到範本名稱時，表單已選的容器範本仍要保留：選了範本時
    # ostemplate 會被清空，快照裡只剩 lxc_template_id，沒它就只剩第一個映像。
    # 仍要以候選清單確認是 LXC 範本，查不到就維持原本的空結果。
    form_context = request.form_context
    if form_context and form_context.lxc_template_id:
        for item in application_templates:
            if (
                int(item.get("template_id") or 0) == form_context.lxc_template_id
                and str(item.get("resource_type")) == "lxc"
            ):
                return {
                    "application_target": {
                        "service_name": str(item.get("name") or "").strip()
                    },
                    "form_prefill": {
                        "resource_type": "lxc",
                        "lxc_template_id": form_context.lxc_template_id,
                        "vm_template_id": 0,
                        "cores": item.get("cores"),
                        "memory_mb": item.get("memory_mb"),
                        "disk_gb": item.get("disk_gb"),
                    },
                }
    return {}


def _format_memory_gb(memory_mb: int) -> str:
    return f"{round(memory_mb / 1024, 1):g}"


def render_plan_summary(
    *,
    resource_type: str,
    source_label: str,
    from_template: bool,
    cores: int,
    memory_mb: int,
    disk_gb: int,
    gpu_label: str,
    gpu_missing: bool,
    fallback: bool,
    windows_missing: bool = False,
    gpu_lookup_failed: bool = False,
) -> str:
    """配置說明一律由伺服器依驗證過的欄位產生。

    提到的作業系統、範本、GPU 都來自候選清單，不會出現平台沒有的型號。
    """
    if not source_label:
        source = t("recommendation.summary.sourceMissing")
    elif from_template:
        source = t("recommendation.summary.sourceTemplate", name=source_label)
    else:
        source = t("recommendation.summary.sourceImage", name=source_label)
    parts = [
        t(
            "recommendation.summary.base",
            env="VM" if resource_type == "vm" else "LXC",
            source=source,
            cores=cores,
            memory=_format_memory_gb(memory_mb),
            disk=disk_gb,
        )
    ]
    if gpu_label:
        parts.append(t("recommendation.summary.gpuSelected", gpu=gpu_label))
    elif gpu_missing and gpu_lookup_failed:
        # 查不到不代表沒有：不能跟「真的沒有可用 GPU」寫同一句；
        # 只有這份配置真的需要 GPU 時才提 GPU 狀態
        parts.append(t("recommendation.summary.gpuLookupFailed"))
    elif gpu_missing:
        parts.append(t("recommendation.summary.gpuUnavailable"))
    if fallback:
        parts.append(t("recommendation.summary.fallback"))
    if windows_missing:
        parts.append(t("recommendation.summary.windowsUnavailable"))
    return "".join(parts)


def _gpu_declined(request: RecommendationRequest) -> bool:
    """使用者這一輪有沒有明確說「不需要 GPU」。

    正式欄位 ``gpu_declined`` 來自 intake 的結構化回答（GPU 題答了否定），
    這比從對話文字猜更可靠。沒有正式欄位時（例如直接組的請求），才退回
    看 ``goal`` 的最後一次提到 GPU 是不是否定：``goal`` 是最近的使用者
    訊息依序組成的記憶，最早說要 GPU、後來改口不用的人，要以最後一次
    為準。``requires_gpu`` 已為真時不算拒絕。
    """
    if bool(getattr(request, "gpu_declined", False)):
        return True
    if request.requires_gpu:
        return False
    goal = _normalize_user_text_for_intent(request.goal or "")
    return bool(goal) and _last_mention_is_negated(
        goal, GPU_KEYWORDS + _GPU_WORKLOAD_HINTS
    )


def _gpu_option_nodes(option: dict[str, Any]) -> set[str]:
    """一張 GPU 選項可能跨多個節點（``node`` 用逗號連起來），拆開比對。"""
    return {
        part.strip()
        for part in str(option.get("node") or "").split(",")
        if part.strip()
    }


def _environment_reason(
    request: RecommendationRequest, resource_type: str, *, gpu_selected: bool
) -> str:
    if resource_type != "vm":
        return t("recommendation.environmentReason.lxc")
    if gpu_selected:
        return t("recommendation.environmentReason.gpu")
    if request.needs_windows:
        return t("recommendation.environmentReason.windows")
    if request.needs_desktop:
        return t("recommendation.environmentReason.desktop")
    return t("recommendation.environmentReason.vm")


def normalize_ai_result(
    ai_result: dict[str, Any],
    request: RecommendationRequest,
    nodes: list[DeviceNode],
    *,
    resource_options: dict[str, Any] | None = None,
    fallback: bool = False,
    gpu_window_adjuster: Callable[
        [datetime | None, datetime | None, bool], list[dict[str, Any]] | None
    ]
    | None = None,
) -> dict[str, Any]:
    resource_options = resource_options or {
        "lxc_os_images": [],
        "vm_operating_systems": [],
        "gpu_options": [],
    }
    lxc_os_images = list(resource_options.get("lxc_os_images") or [])
    vm_operating_systems = list(resource_options.get("vm_operating_systems") or [])
    gpu_options = list(resource_options.get("gpu_options") or [])
    form_context = request.form_context
    # 模型輸出沒有型別保證：null 或型別錯的欄位一律當成沒給
    prefill_value = ai_result.get("form_prefill")
    raw_prefill: dict[str, Any] = (
        dict(prefill_value) if isinstance(prefill_value, dict) else {}
    )
    target_value = ai_result.get("application_target")
    application_target: dict[str, Any] = (
        target_value if isinstance(target_value, dict) else {}
    )

    # 時段先決定：GPU 空位要照最終時段重算，來源與挑卡才不會用預估時段的
    # 剩餘額度。時段只依模型輸出、表單快照與 duration_days，不依賴來源或 GPU。
    mode = (
        str(
            raw_prefill.get("mode")
            or (form_context.mode if form_context else "")
            or "scheduled"
        )
        .strip()
        .lower()
    )
    if mode not in {"immediate", "scheduled"}:
        mode = "scheduled"

    def _parse_datetime(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None

    start_at = form_context.start_at if form_context and form_context.start_at else None
    end_at = form_context.end_at if form_context and form_context.end_at else None
    if mode == "scheduled":
        schedule_options = list(form_context.schedule_options) if form_context else []
        if start_at and end_at:
            # 表單已有時段時，使用者改口的使用時間要生效：長度不同就依
            # duration_days 重新挑，優先保留原本的起始日；長度相同才沿用。
            # 找不到同起始日的選項時只重算結束時間，不可改用其他起始日的
            # 選項把使用者自選的開始日換掉；沒有選項時一樣依開始日重算。
            if request.duration_days and _period_days(start_at, end_at) != request.duration_days:
                anchored = _schedule_starting_at(
                    schedule_options, start_at, request.duration_days
                )
                end_at = (
                    anchored.end_at
                    if anchored
                    else _end_of_day_after_days(
                        start_at,
                        request.duration_days,
                        # 時段的結束時間一定是當地日尾；表單的 end_at 是
                        # 手填的任意時刻，優先用 schedule_options[0] 的日尾
                        reference_end_at=(
                            schedule_options[0].end_at if schedule_options else end_at
                        ),
                    )
                )
        elif start_at:
            # 只填了開始時間（學生只選開始日、或老師勾選預約無期限時
            # 前端刻意送 end_at=null）：開始日是使用者自己選的，不可換成
            # 第一個可用時段。只依 duration_days 補結束時間，不動 start_at。
            if request.duration_days:
                anchored = _schedule_starting_at(
                    schedule_options, start_at, request.duration_days
                )
                end_at = (
                    anchored.end_at
                    if anchored
                    else _end_of_day_after_days(
                        start_at,
                        request.duration_days,
                        reference_end_at=(
                            schedule_options[0].end_at if schedule_options else None
                        ),
                    )
                )
        else:
            requested_start = _parse_datetime(raw_prefill.get("start_at"))
            requested_end = _parse_datetime(raw_prefill.get("end_at"))
            # 使用者在配置模式選過使用時間就照那個長度挑，不讓模型改
            selected_schedule = _schedule_for_duration(
                schedule_options, request.duration_days
            ) or next(
                (
                    option
                    for option in schedule_options
                    if option.start_at == requested_start and option.end_at == requested_end
                ),
                schedule_options[0] if schedule_options else None,
            )
            if selected_schedule:
                start_at, end_at = selected_schedule.start_at, selected_schedule.end_at
    if mode == "immediate":
        start_at = None
        now = datetime.now(timezone.utc)

        def _as_aware(value: datetime) -> datetime:
            return value if value.tzinfo is not None else value.replace(
                tzinfo=timezone.utc
            )

        def _future_model_end() -> datetime | None:
            parsed = _parse_datetime(raw_prefill.get("end_at"))
            if parsed is None:
                return None
            parsed = _as_aware(parsed)
            return parsed if parsed > now else None

        if request.duration_days:
            # 使用者在配置模式選過使用時間就照那個長度算，不讓模型旗標或
            # 表單舊的結束時間改：不論模型回無期限與否，一律從現在起算；
            # 表單結束時間與現在的距離正好是這個長度時才沿用，否則重算。
            if end_at is None or (
                round((_as_aware(end_at) - now).total_seconds() / 86400)
                != request.duration_days
            ):
                end_at = _end_after_days(now, request.duration_days)
        else:
            # 沒有 duration_days 時才看模型旗標與模型的結束時間；模型的
            # 結束時間要晚於現在才採用，沒有時區時先補上 UTC。模型常回
            # 字串 "false"；bool("false") 是 True 會把結束時間吃掉，要用 safe_bool
            model_no_end = raw_prefill.get("immediate_no_end")
            if model_no_end is not None:
                if safe_bool(model_no_end):
                    end_at = None
                elif end_at is None:
                    end_at = _future_model_end()
            elif form_context and form_context.immediate_no_end and end_at is not None:
                # 表單已勾無期限：清掉殘留的結束時間（既有行為）
                end_at = None
            elif end_at is None:
                end_at = _future_model_end()

    # 時段決定後，以實際時段重算 GPU 空位：清單載入時只能預估時段，
    # 預估與實際不同（例如模型給的時段、開始日改口）時，預估扣掉的預約
    # 會讓可用的卡被漏掉或不可用的卡被挑到。回傳 None 代表重算失敗，
    # 保留載入時的清單，不把重算失敗寫成「沒有 GPU」。
    if (
        gpu_window_adjuster is not None
        and mode == "scheduled"
        and start_at is not None
    ):
        adjusted_gpu_options = gpu_window_adjuster(start_at, end_at, end_at is None)
        if adjusted_gpu_options is not None:
            gpu_options = list(adjusted_gpu_options)

    # GPU 只能掛在 VM 上：需要 GPU 且真的有空的卡，才把整台推向 VM；
    # GPU 清單查詢失敗時也維持 VM，不能因為查不到就改配 LXC
    gpu_lookup_failed = bool(resource_options.get("gpu_lookup_failed"))
    gpu_available = _best_gpu_option(gpu_options) is not None
    gpu_forces_vm = request.requires_gpu and (gpu_available or gpu_lookup_failed)
    default_resource_type = (
        "vm"
        if request.needs_windows or request.needs_desktop or gpu_forces_vm
        else "lxc"
    )
    requested_resource_type = str(raw_prefill.get("resource_type") or "").strip().lower()
    form_lxc_upgraded_to_vm = False
    if requested_resource_type in {"lxc", "vm"}:
        resource_type = requested_resource_type
    elif form_context and (
        form_context.vm_template_id
        or form_context.lxc_template_id
        or str(form_context.lxc_os_image or "").strip()
    ):
        # 模型沒給類型時，表單已選過來源（VM 範本或 LXC 映像／範本）就沿用表單的類型，
        # 不要用需求預設把已選好的 VM 改成 LXC；但表單殘留的 LXC 來源在需求
        # 需要 VM（桌面、Windows、GPU）時不該保留，改用 VM
        form_resource_type = str(form_context.resource_type or "").strip().lower()
        if form_resource_type in {"lxc", "vm"}:
            resource_type = form_resource_type
        elif form_context.vm_template_id:
            resource_type = "vm"
        else:
            resource_type = "lxc"
        if resource_type == "lxc" and default_resource_type == "vm":
            resource_type = "vm"
            form_lxc_upgraded_to_vm = True
    else:
        resource_type = default_resource_type
    # 強制改成 VM 時，raw_prefill／表單裡的規格是替 LXC 配的，後面要以規則
    # 規格當下限，不能讓容器那份規格直接沿用
    pre_force_resource_type = resource_type
    if request.needs_windows or gpu_forces_vm:
        resource_type = "vm"
    force_changed_type = (
        pre_force_resource_type != resource_type or form_lxc_upgraded_to_vm
    )
    gpu_declined = _gpu_declined(request)

    hostname_seed = str(
        raw_prefill.get("hostname")
        or (form_context.hostname if form_context else "")
        or "ai-generated-host"
    ).lower()
    # 只留 ASCII 英數與連字號：str.isalnum() 對中文、日文回 True，
    # 中文主機名會原樣留下來、預設值永遠用不到，截斷後也要再去尾端連字號
    hostname = (
        re.sub(r"[^a-z0-9-]+", "-", hostname_seed.replace("_", "-"))
        .strip("-")[:63]
        .strip("-")
    )
    if not hostname:
        hostname = "ai-generated-host"

    application_templates = list(resource_options.get("application_templates") or [])
    catalog_by_id = {
        int(item.get("template_id") or 0): item for item in application_templates
    }

    # 應用範本優先：選到範本就走克隆路徑，基礎映像欄位必須清空
    selected_lxc_template_id = 0
    if resource_type == "lxc":
        # 模型沒指定時沿用表單已選的容器範本（比照 VM 的 vm_template_id）：
        # 選了範本時 ostemplate 會被清空，lxc_template_id 是快照裡唯一的線索。
        # 只有模型完全沒指定 LXC 來源才沿用：lxc_template_id 為 0 且
        # lxc_os_image 為空或不在候選清單裡。模型改選了清單內的基礎映像
        # 就是明確換來源，不可被表單範本蓋掉；兩種情況都仍以候選清單
        # 驗證是 LXC 範本。
        model_lxc_template_id = safe_int(
            raw_prefill.get("lxc_template_id"), 0, minimum=0, extract_digits=True
        )
        model_lxc_image = str(raw_prefill.get("lxc_os_image") or "").strip()
        model_chose_image = bool(model_lxc_image) and any(
            isinstance(item, dict) and item.get("value") == model_lxc_image
            for item in lxc_os_images
        )
        requested_lxc_template_id = model_lxc_template_id
        if not model_lxc_template_id and not model_chose_image:
            requested_lxc_template_id = safe_int(
                form_context.lxc_template_id if form_context else 0,
                0,
                minimum=0,
                extract_digits=True,
            )
        candidate = catalog_by_id.get(requested_lxc_template_id)
        if candidate is not None and str(candidate.get("resource_type")) == "lxc":
            selected_lxc_template_id = requested_lxc_template_id

    selected_lxc_image = ""
    selected_lxc_label = ""
    if resource_type == "lxc" and not selected_lxc_template_id and lxc_os_images:
        requested_image = str(
            raw_prefill.get("lxc_os_image")
            or (form_context.lxc_os_image if form_context else "")
            or ""
        ).strip()
        selected_image = next(
            (item for item in lxc_os_images if item["value"] == requested_image),
            lxc_os_images[0],
        )
        selected_lxc_image = selected_image["value"]
        selected_lxc_label = str(selected_image.get("label") or "").strip()

    # VM 的候選 = 基礎映像 + 應用範本（後者在伺服器端不會出現在基礎映像清單裡）
    vm_candidates = list(vm_operating_systems) + [
        {
            "template_id": int(item.get("template_id") or 0),
            "label": item.get("name") or "",
            "is_windows": item.get("is_windows"),
            # 帶上節點與 requires_gpu：GPU 只能掛在同一連線的來源上，
            # 挑來源與挑卡都要用得上（目錄沒帶節點時就保持未知，不猜）
            "node": item.get("node"),
            "requires_gpu": bool(item.get("requires_gpu")),
        }
        for item in application_templates
        if str(item.get("resource_type")) != "lxc"
        and int(item.get("template_id") or 0)
        not in {int(row.get("template_id") or 0) for row in vm_operating_systems}
    ]

    # 需要 GPU 而且真的有空的卡時，來源優先挑「選了之後表單上能選 GPU」的那種，
    # 否則規劃出來的 GPU 填進表單時會被擋下（表單會提示作業系統不是 GPU 版）。
    # 一個這種來源都沒有時維持原本的挑法，由表單照實提示。
    gpu_template_ids = {
        int(item.get("template_id") or 0)
        for item in application_templates
        if item.get("requires_gpu")
    }
    needs_gpu_source = request.requires_gpu and (gpu_available or gpu_lookup_failed)

    selected_vm: dict[str, Any] | None = None
    selected_vm_template_id = 0
    selected_vm_os = ""
    if resource_type == "vm" and vm_candidates:
        model_vm_template_id = safe_int(
            raw_prefill.get("vm_template_id"), 0, minimum=0, extract_digits=True
        )
        requested_vm_template_id = model_vm_template_id or safe_int(
            form_context.vm_template_id if form_context else 0,
            0,
            minimum=0,
            extract_digits=True,
        )
        selected_vm = next(
            (
                item
                for item in vm_candidates
                if int(item.get("template_id") or 0) == requested_vm_template_id
            ),
            None,
        )
        if (
            selected_vm is not None
            and request.needs_windows
            and not _candidate_is_windows(selected_vm)
            and any(
                _candidate_is_windows(item) for item in vm_candidates
            )
        ):
            # 需要 Windows 時只強制類型不夠：模型或表單殘留的 Linux 來源
            # 要改挑 Windows 來源，沒有 Windows 來源時才保留原來源
            selected_vm = None
        elif (
            selected_vm is not None
            and gpu_declined
            and _vm_source_takes_gpu(selected_vm, gpu_template_ids)
        ):
            # 使用者改口說不需要 GPU：GPU 版來源（含表單殘留的）不該保留
            selected_vm = None
        elif (
            selected_vm is not None
            and needs_gpu_source
            and model_vm_template_id
            and not _vm_source_takes_gpu(selected_vm, gpu_template_ids)
        ):
            # 模型挑的來源掛不上 GPU：改用預設挑法。使用者自己在表單上選的來源不動。
            selected_vm = None
        if selected_vm is None:
            gpu_nodes = {
                node
                for option in gpu_options
                if int(option.get("available_count") or 0) > 0
                for node in _gpu_option_nodes(option)
            }
            selected_vm = _default_vm_candidate(
                vm_candidates,
                wants_windows=request.needs_windows,
                gpu_template_ids=(
                    gpu_template_ids if needs_gpu_source or gpu_declined else None
                ),
                gpu_nodes=gpu_nodes if needs_gpu_source else None,
                exclude_gpu_sources=gpu_declined,
                node_connections=(
                    resource_options.get("node_connections")
                    if isinstance(resource_options.get("node_connections"), dict)
                    else None
                ),
            )
        selected_vm_template_id = int(selected_vm.get("template_id") or 0)
        selected_vm_os = str(selected_vm.get("label") or "").strip()

    # 選到的來源本身標記需要 GPU（requires_gpu 或 -GPU 名稱）時，就算需求
    # 旗標沒說要 GPU，這份配置也缺了必填的 GPU；反過來使用者明確拒絕 GPU
    # 時，來源的標記不推翻拒絕
    source_requires_gpu = bool(
        selected_vm is not None
        and _vm_source_takes_gpu(selected_vm, gpu_template_ids)
    )
    effective_requires_gpu = (
        request.requires_gpu or source_requires_gpu
    ) and not gpu_declined

    # GPU 不能跨 PVE 連線：來源節點已知且清單有節點時，只看同連線的卡。
    # 帶了 node_connections 時依連線比對（同連線的不同節點也算），任何一邊
    # 的節點查不到連線時不排除那張卡；沒帶映射時維持只看同節點的舊行為。
    eligible_gpu_options = gpu_options
    selected_node = (
        str(selected_vm.get("node") or "").strip() if selected_vm else ""
    )
    if selected_node and gpu_options and any(
        _gpu_option_nodes(option) for option in gpu_options
    ):
        node_connections = resource_options.get("node_connections")
        if isinstance(node_connections, dict):
            selected_connection = node_connections.get(selected_node)

            def _same_connection(option: dict[str, Any]) -> bool:
                if selected_connection is None:
                    return True
                option_nodes = _gpu_option_nodes(option)
                if not option_nodes:
                    return True
                for option_node in option_nodes:
                    connection = node_connections.get(option_node)
                    if connection is None:
                        # 卡的節點查不到連線：不排除
                        return True
                    if connection == selected_connection:
                        return True
                return False

            eligible_gpu_options = [
                option for option in gpu_options if _same_connection(option)
            ]
        else:
            eligible_gpu_options = [
                option
                for option in gpu_options
                if selected_node in _gpu_option_nodes(option)
            ]

    # 模型挑的 GPU 只在需要 GPU 時採用；表單上已選的照舊保留，但使用者
    # 明確說不需要 GPU 時，表單殘留的卡也要清掉
    form_gpu_mapping_id = "" if gpu_declined else str(
        (form_context.selected_gpu_mapping_id if form_context else "") or ""
    ).strip()
    model_gpu_mapping_id = (
        str(raw_prefill.get("gpu_mapping_id") or "").strip()
        if effective_requires_gpu
        else ""
    )
    requested_gpu_mapping_id = model_gpu_mapping_id or form_gpu_mapping_id
    selected_gpu: dict[str, Any] | None = None
    if resource_type == "vm" and eligible_gpu_options:
        if requested_gpu_mapping_id:
            selected_gpu = next(
                (
                    option
                    for option in eligible_gpu_options
                    if str(option.get("mapping_id") or "").strip()
                    == requested_gpu_mapping_id
                    and int(option.get("available_count") or 0) > 0
                ),
                None,
            )
        if not selected_gpu and (effective_requires_gpu or form_gpu_mapping_id):
            selected_gpu = _best_gpu_option(eligible_gpu_options)

    gpu_reason = ""
    gpu_candidates: list[dict[str, Any]] = []
    if resource_type == "vm" and eligible_gpu_options:
        for option in eligible_gpu_options[:3]:
            if int(option.get("available_count") or 0) <= 0:
                continue
            gpu_candidates.append(
                {
                    "mapping_id": str(option.get("mapping_id") or "").strip(),
                    "label": _gpu_option_label(option),
                    "reason": t("recommendation.gpuCandidateReason"),
                }
            )
    if selected_gpu:
        gpu_reason = t("recommendation.gpuReasonSelected")
    elif effective_requires_gpu and gpu_lookup_failed:
        gpu_reason = t("recommendation.gpuReasonLookupFailed")
    elif effective_requires_gpu:
        gpu_reason = t("recommendation.gpuReasonInsufficient")

    selected_gpu_mapping_id = ""
    selected_gpu_label = ""
    if selected_gpu:
        selected_gpu_mapping_id = str(selected_gpu.get("mapping_id") or "").strip()
        selected_gpu_label = _gpu_option_label(selected_gpu)

    selected_template = catalog_by_id.get(
        selected_lxc_template_id if resource_type == "lxc" else selected_vm_template_id
    )
    spec = _rule_based_spec(request, resource_type)
    cores = safe_int(
        raw_prefill.get("cores") or (form_context.cores if form_context else None),
        spec["cores"],
        minimum=1,
        extract_digits=True,
    )
    memory_mb = safe_int(
        raw_prefill.get("memory_mb")
        or (form_context.memory_mb if form_context else None),
        spec["memory_mb"],
        minimum=512,
        extract_digits=True,
    )
    # 克隆出來的硬碟不能比範本本身小：應用範本查目錄，基礎 VM 映像
    # 查選到的映像本身的 disk_gb（兩邊都可能沒有，才只剩型別下限）
    minimum_disk_gb = max(
        _minimum_disk_gb(resource_type),
        safe_int((selected_template or {}).get("disk_gb"), 0, minimum=0),
        safe_int((selected_vm or {}).get("disk_gb"), 0, minimum=0),
    )
    disk_gb = safe_int(
        raw_prefill.get("disk_gb") or (form_context.disk_gb if form_context else None),
        max(spec["disk_gb"], minimum_disk_gb),
        minimum=minimum_disk_gb,
        extract_digits=True,
    )
    if fallback or force_changed_type:
        # 規則備援時表單預設值（2 核／2048 MB／20 GB）與模型沒比對到範本
        # 時的空值都會蓋過規則規格；強制改型時 raw_prefill 還是替 LXC 配的
        # 值。兩種情況都以 _rule_based_spec 當下限，表單或模型給的較大值保留
        cores = max(cores, spec["cores"])
        memory_mb = max(memory_mb, spec["memory_mb"])
        disk_gb = max(disk_gb, spec["disk_gb"], minimum_disk_gb)
    username = ""
    if resource_type == "vm":
        username = (
            str(
                raw_prefill.get("username")
                or (form_context.username if form_context else "")
                or "student"
            ).strip()
            or "student"
        )

    immediate_no_end = mode == "immediate" and end_at is None
    storage = (
        str(
            raw_prefill.get("storage")
            or (form_context.storage if form_context else "")
            or "local-lvm"
        ).strip()
        or "local-lvm"
    )

    # 服務名稱依序取模型值、選到的範本名稱、intake 的用途摘要，最後才用
    # goal。goal 是整段對話串起來的文字，不是用途摘要；purpose 是乾淨的
    # 單一用途，範本名稱則對得上選到的來源
    service_name_source = (
        str(application_target.get("service_name") or "").strip()
        or str((selected_template or {}).get("name") or "").strip()
        or str(request.purpose or "").strip()
        or request.goal
    )
    service_name = " ".join(str(service_name_source).split())[:40]

    form_prefill = {
        "resource_type": resource_type,
        "mode": mode,
        "hostname": hostname,
        "lxc_os_image": selected_lxc_image if resource_type == "lxc" else "",
        "lxc_template_id": selected_lxc_template_id if resource_type == "lxc" else 0,
        "vm_os_choice": selected_vm_os if resource_type == "vm" else "",
        "vm_template_id": selected_vm_template_id if resource_type == "vm" else 0,
        "gpu_mapping_id": selected_gpu_mapping_id if resource_type == "vm" else "",
        "start_at": start_at.isoformat() if start_at else "",
        "end_at": end_at.isoformat() if end_at else "",
        "immediate_no_end": immediate_no_end,
        # 表單還沒開、沒有可用時段可挑時，申請頁載入可用日期後照這個長度帶入
        "duration_days": request.duration_days,
        "cores": cores,
        "memory_mb": memory_mb,
        "disk_gb": disk_gb,
        "storage": storage,
        "username": username,
        "reason": _build_submission_reason(
            request=request,
            resource_type=resource_type,
            service_name=service_name,
            cores=cores,
            memory_mb=memory_mb,
            disk_gb=disk_gb,
        ),
    }

    if resource_type == "lxc":
        source_label = (
            str(selected_template.get("name") or "")
            if selected_template
            else selected_lxc_label or selected_lxc_image
        )
    else:
        source_label = selected_vm_os
    summary = render_plan_summary(
        resource_type=resource_type,
        source_label=source_label,
        from_template=selected_template is not None,
        cores=cores,
        memory_mb=memory_mb,
        disk_gb=disk_gb,
        gpu_label=selected_gpu_label,
        gpu_missing=effective_requires_gpu and not selected_gpu,
        fallback=fallback,
        # 只有這份配置真的需要 GPU、或表單已選 GPU 且結果是 VM 時才把
        # 查詢失敗傳進去：不需要 GPU 的 LXC 配置不該看到 GPU 狀態的提示
        gpu_lookup_failed=gpu_lookup_failed
        and (
            effective_requires_gpu
            or (bool(form_gpu_mapping_id) and resource_type == "vm")
        ),
        windows_missing=bool(
            request.needs_windows
            and selected_vm is not None
            and not _candidate_is_windows(selected_vm)
        ),
    )
    environment_reason = _environment_reason(
        request, resource_type, gpu_selected=bool(selected_gpu)
    )

    return {
        "persona": {
            "role": request.role,
            "preset": request.preset,
            "course_context": request.course_context,
            "sharing_scope": request.sharing_scope,
            "budget_mode": request.budget_mode,
            "resource_baseline": request.resource_baseline,
        },
        "device_profile": summarize_device_nodes(nodes),
        "summary": summary,
        "fallback": fallback,
        "workload_profile": "rule-based" if fallback else "ai-planned",
        "rule_basis": {
            "reasons": [
                reason for reason in (environment_reason, gpu_reason) if reason
            ],
        },
        "recommended_path": {
            "fit": "rule-based plan" if fallback else "ai-generated plan",
            "why": [t("recommendation.recommendedPathWhy")],
            "upgrade_when": "",
        },
        "final_plan": {
            "summary": summary,
            "fallback": fallback,
            "application_target": {
                "service_name": service_name,
                "execution_environment": resource_type,
                "environment_reason": environment_reason,
            },
            "form_prefill": form_prefill,
            "gpu_recommendation": {
                "should_use_gpu": bool(selected_gpu_mapping_id),
                "selected_gpu_mapping_id": selected_gpu_mapping_id,
                "selected_gpu_label": selected_gpu_label,
                "reason": gpu_reason,
                "candidates": gpu_candidates,
            },
        },
    }
