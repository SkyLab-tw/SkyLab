"""Curated multi-step journeys the assistant can attach to an answer.

A single page is often not the answer: "我要申請一台機器" ends at the request
form, but the user still has to wait for review and then find the machine.  The
model only picks which flow matches (``start_flow``) -- it never invents the
steps -- so the card stays correct even when the model is weak.

Every ``path`` must exist in :mod:`app.ai.assistant.catalog`; the catalog test
checks both against the real router table.

中文寫在這裡；卡片照使用者的介面語言顯示，英日文在
``app/locales/{en,ja}/ai_assistant_flows.json``（見 :func:`localize_flow`）。
改了這裡的流程或步驟，兩個語系檔要一起改，測試會檢查鍵對得上。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from app.ai.assistant.catalog import RouteAccess, can_access, resolve_user_role
from app.core.i18n import DEFAULT_LANGUAGE, translate
from app.models import User


@dataclass(frozen=True)
class NavigationStep:
    title: str
    detail: str
    # 這一步在哪一頁；None 代表這一步不在平台上做（例如在自己電腦的 SSH 工具裡連線），
    # 卡片上只寫說明、不做成可以點的按鈕，免得點了換到不相干的頁面。
    path: str | None = None
    # 傳給 react-router 的 location state，讓落地頁直接進到正確的視圖，
    # 例如 {"create": True} 會讓 /my-requests 直接開啟申請表單。
    state: dict[str, Any] | None = None
    # 這一步不是「去某一頁」，而是就地讓助手做一件事。
    # "recommend" = 依對話規劃一份配置，產出可直接填進申請單的內容（plan_machine）。
    action: str | None = None


@dataclass(frozen=True)
class NavigationFlow:
    flow_id: str
    title: str
    summary: str
    keywords: tuple[str, ...]
    steps: tuple[NavigationStep, ...]
    access: RouteAccess = "all"


_FLOWS: tuple[NavigationFlow, ...] = (
    NavigationFlow(
        flow_id="request_machine",
        title="申請一台機器",
        summary="從填申請單到機器可以使用的完整流程。",
        keywords=(
            "申請機器",
            "申請一台",
            "我要一台",
            "借一台",
            "要機器",
            "開機器",
            "申請 vm",
            "申請 lxc",
            "申請容器",
            "申請虛擬機",
            "要 gpu",
            "申請 gpu",
        ),
        steps=(
            NavigationStep(
                title="打開申請單",
                path="/my-requests",
                detail="填寫需求與時段，帳號密碼自行輸入。",
                state={"create": True},
            ),
            NavigationStep(
                title="AI 協助填寫",
                path="/my-requests",
                detail="回答需求後帶入配置，也可自行填寫。",
                action="recommend",
            ),
            NavigationStep(
                title="等待審核",
                path="/my-requests",
                detail="送出後查看審核狀態。",
            ),
            NavigationStep(
                title="開始使用",
                path="/my-resources",
                detail="核准並建機完成後，即可連線。",
            ),
        ),
    ),
    NavigationFlow(
        flow_id="publish_service",
        title="把機器上的服務對外公開",
        summary="讓別人用網址連到你機器上跑的服務。",
        keywords=(
            "對外公開",
            "公開網站",
            "網站公開",
            "公開服務",
            "服務對外",
            "對外服務",
            "外部連線",
            "外面連",
            "別人連",
            "網址",
            "網站上線",
            "reverse proxy",
            "反向代理",
            "開埠",
            "https",
        ),
        steps=(
            NavigationStep(
                title="確認服務",
                path="/my-resources",
                detail="確認服務已啟動及使用的連接埠。",
            ),
            NavigationStep(
                title="發布對外網址",
                path="/firewall",
                detail="按「新增連線」選「開放服務給外部」與「用網址」。",
            ),
        ),
    ),
    # 網頁的終端機／控制台只適合簡單測試；遠端開發要靠連線 App（SkyLab Connect）
    # 或 WireGuard 設定檔開通道，再用自己電腦上的 SSH 工具連進機器。
    # 「用網頁就好」是另一條路，寫在摘要裡，不當成第 1 步。
    NavigationFlow(
        flow_id="connect_remote",
        title="從自己的電腦遠端連線到機器",
        summary="網頁的「進入機器」只適合簡單測試；要遠端開發或寫程式，先用連線 App（或 WireGuard 設定檔）連上，再用自己電腦上的 SSH 工具（VS Code、終端機等）連進機器。",
        keywords=(
            "遠端連線",
            "遠端主機",
            "連到主機",
            "連進機器",
            "ssh",
            "終端機",
            "vscode",
            "vs code",
            "putty",
            "mobaxterm",
            "遠端桌面",
            "rdp",
            "連線 app",
        ),
        steps=(
            NavigationStep(
                title="安裝連線 App 並連線",
                path="/my-resources",
                detail="不想安裝可改按「WireGuard 設定檔」。",
            ),
            NavigationStep(
                title="查看 IP 與帳密",
                path="/my-resources",
                detail="點機器名稱，看「總覽」的「連線與憑證」。",
            ),
            # 在自己電腦上做的事，沒有頁面可去
            NavigationStep(
                title="用 SSH 工具連線",
                detail="在終端機輸入 ssh 帳號@IP 位址。",
            ),
        ),
    ),
    NavigationFlow(
        flow_id="open_class",
        title="建立班級",
        summary="班級與課表、學生名單、選用或建立教學環境、每週任務，最後送出建機給管理員審核。機器範本是教學環境的可選來源，不是班級。",
        keywords=("開班", "開一個班", "新班級", "建立班級", "建立課堂", "帶班", "開課"),
        access="staff",
        # 步驟與 ClassSetupPage 的 STEPS 一一對應（班級與課表→學生名單→教學環境→每週任務→確認建立）
        steps=(
            NavigationStep(
                title="班級與課表",
                path="/class-setup",
                detail="填班級名稱、上課日期與時間。",
            ),
            NavigationStep(
                title="加入學生名單",
                path="/class-setup",
                detail="貼上學生 Email，或匯入 CSV、群組。",
            ),
            NavigationStep(
                title="選擇教學環境",
                path="/class-setup",
                detail="選已發布環境；沒有合適的再建立。",
            ),
            NavigationStep(
                title="安排每週任務",
                path="/class-setup",
                detail="選填，填每週主題或 Checkpoint。",
            ),
            NavigationStep(
                title="確認建立",
                path="/class-setup",
                detail="容量足夠後送出建機，等管理員審核。",
            ),
        ),
    ),
    NavigationFlow(
        flow_id="prepare_environment",
        title="建立教學環境",
        summary="在教學環境編輯頁填基本資料、加入機器配置，再確認發布並鎖定版本。依套用方式提供正式課程、快速練習或兩者。",
        keywords=(
            "建立教學環境",
            "新增教學環境",
            "環境範本",
            "多機環境",
            "建立課程環境",
        ),
        access="staff",
        steps=(
            NavigationStep(
                title="填寫基本資料",
                path="/course-template-management/new",
                state={"environmentTab": "basic"},
                detail="填名稱，選擇套用方式。",
            ),
            NavigationStep(
                title="設定機器",
                path="/course-template-management/new",
                state={"environmentTab": "machines"},
                detail="加入 1–3 台機器，調整規格。",
            ),
            NavigationStep(
                title="發布環境",
                path="/course-template-management/new",
                state={"environmentTab": "machines"},
                detail="確認後發布，機器配置將鎖定。",
            ),
        ),
    ),
    NavigationFlow(
        flow_id="share_template",
        title="把機器做成範本給別人用",
        summary="裝好一台機器後轉成範本，並決定開放給誰。",
        keywords=(
            "做範本",
            "轉範本",
            "建立範本",
            "建立機器範本",
            "變成範本",
            "範本給學生",
            "共用環境",
            "母範本",
        ),
        access="staff",
        steps=(
            NavigationStep(
                title="準備來源機器",
                path="/my-resources",
                detail="裝好軟體；轉換後來源機器會成為範本。",
            ),
            NavigationStep(
                title="轉換成範本",
                path="/templates",
                detail="按「從 VM 建立範本」，選來源機器並命名。",
            ),
            # 可見範圍只有「私人」「全部可見」兩種（轉換視窗裡就能選，之後從
            # 「編輯 / 可見範圍」改）；全部可見才會進學生申請表單的範本目錄。
            NavigationStep(
                title="設定可見範圍",
                path="/templates",
                detail="選「全部可見」，學生申請時才選得到。",
            ),
        ),
    ),
    NavigationFlow(
        flow_id="review_requests",
        title="處理待審的機器申請",
        summary="審核申請並確認機器真的開出來了。",
        keywords=("審核申請", "處理申請", "待審", "核准", "批准申請"),
        access="admin",
        steps=(
            NavigationStep(
                title="逐筆審核",
                path="/request-review",
                detail="確認需求後按「核准」或「拒絕」。",
            ),
            NavigationStep(
                title="確認建立進度",
                path="/jobs",
                detail="查看建機進度與失敗原因。",
            ),
            NavigationStep(
                title="確認機器已開通",
                path="/resource-mgmt",
                detail="在資源管理確認機器狀態。",
            ),
        ),
    ),
    # 老師在「一鍵建立班級」送出建機後的管理員端：班級審核核准即入列批次建置
    # （batch_provision_service.review_batch_jobs），進度在背景任務（batch_provision）。
    NavigationFlow(
        flow_id="review_class_batch",
        title="審核班級建機",
        summary="老師送出班級後，審核整班機器並確認建立完成。",
        keywords=(
            "班級審核",
            "審核班級",
            "班級建機",
            "批次審核",
            "批次開通",
            "整班機器",
        ),
        access="admin",
        steps=(
            NavigationStep(
                title="審核班級機器",
                path="/batch-review",
                detail="選班級批次，按「核准」或「駁回」。",
            ),
            NavigationStep(
                title="確認建立進度",
                path="/jobs",
                detail="查看批次建立進度與失敗原因。",
            ),
            NavigationStep(
                title="確認機器已開通",
                path="/resource-mgmt",
                detail="在資源管理確認整組機器狀態。",
            ),
        ),
    ),
)


def get_flows_for_user(user: User) -> tuple[NavigationFlow, ...]:
    role = resolve_user_role(user)
    return tuple(flow for flow in _FLOWS if can_access(flow.access, role))


def all_flows() -> tuple[NavigationFlow, ...]:
    return _FLOWS


def flow_text_key(flow_id: str, step_index: int | None, field: str) -> str:
    """英日文翻譯的鍵：``aiAssistant.flow.<flow_id>.title`` 與
    ``aiAssistant.flow.<flow_id>.<步驟序號>.title／detail``（序號從 0 起，調換步驟順序時
    語系檔的序號要一起調）。"""
    if step_index is None:
        return f"aiAssistant.flow.{flow_id}.{field}"
    return f"aiAssistant.flow.{flow_id}.{step_index}.{field}"


def localize_flow(flow: NavigationFlow, lang: str) -> NavigationFlow:
    """換成使用者介面語言的卡片文字（標題與每一步的標題、說明）。

    摘要只給模型挑流程用、不顯示在卡片上，維持中文。找不到翻譯的字沿用中文。
    """
    if lang == DEFAULT_LANGUAGE:
        return flow

    def text(key: str, fallback: str) -> str:
        value = translate(key, lang)
        return fallback if value == key else value

    return replace(
        flow,
        title=text(flow_text_key(flow.flow_id, None, "title"), flow.title),
        steps=tuple(
            replace(
                step,
                title=text(flow_text_key(flow.flow_id, index, "title"), step.title),
                detail=text(flow_text_key(flow.flow_id, index, "detail"), step.detail),
            )
            for index, step in enumerate(flow.steps)
        ),
    )


def find_flow_by_id(
    flow_id: str, flows: Iterable[NavigationFlow]
) -> NavigationFlow | None:
    target = flow_id.strip()
    if not target:
        return None
    for flow in flows:
        if flow.flow_id == target:
            return flow
    return None
