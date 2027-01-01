"""Public schemas for AI Teacher Judge workflows.

Canonical names use the ``TeacherJudge`` prefix so API contracts are easy to
trace back to this feature.
"""

from __future__ import annotations

import math
import uuid
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote, urlparse, urlunparse

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

from app.ai.teacher_judge.template_command_service import (
    SUPPORTED_TEMPLATE_KEYS,
    sanitize_check_step_parameters,
)
from app.core.i18n import t

_RETIRED_RUBRIC_GAP_MARKERS = (
    "success_criteria",
    "成功條件",
    "客觀成功條件",
    "判定條件",
)


def sanitize_rubric_missing_information(value: Any) -> Any:
    """Ignore obsolete standalone result-condition gaps from old rubrics."""
    if not isinstance(value, list):
        return value
    return [
        entry
        for entry in value
        if not (
            isinstance(entry, str)
            and any(
                marker.casefold() in entry.casefold()
                for marker in _RETIRED_RUBRIC_GAP_MARKERS
            )
        )
    ]


class TeacherJudgeLocatedCollector(BaseModel):
    """Read old stored directories without exposing them in the write schema."""
    model_config = ConfigDict(extra="forbid")

    cwd: str | None = Field(
        default=None,
        max_length=1024,
        description="Legacy stored directory; read only. Replace the step with absolute file paths before execution.",
    )

    @field_validator("cwd")
    @classmethod
    def normalize_cwd(cls, value: str | None) -> str | None:
        return None if isinstance(value, str) and value.strip().casefold() in {"", "null", "none"} else value

    @model_serializer(mode="wrap")
    def omit_absent_legacy_directory(self, handler: Any) -> dict[str, Any]:
        result = handler(self)
        if self.cwd is None:
            result.pop("cwd", None)
        return cast("dict[str, Any]", result)

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> dict[str, Any]:
        schema = handler(core_schema)
        schema.get("properties", {}).pop("cwd", None)
        return cast("dict[str, Any]", schema)


class TeacherJudgeCommandCollector(TeacherJudgeLocatedCollector):
    type: Literal["command"]
    argv: list[str] = Field(..., min_length=1, max_length=32)
    timeout_seconds: int = Field(default=30, ge=1, le=300)

    @field_validator("argv")
    @classmethod
    def validate_argv(cls, value: list[str]) -> list[str]:
        if any(not isinstance(part, str) or not part.strip() for part in value):
            raise ValueError("collector.argv 必須只包含非空字串")
        return value


class TeacherJudgeFileTextCollector(TeacherJudgeLocatedCollector):
    type: Literal["file_text"]
    path: str = Field(..., min_length=1, max_length=1024)
    encoding: Literal["utf-8"] = "utf-8"
    read_mode: Literal["full", "head", "tail"] = "full"
    lines: int | None = Field(default=None, ge=1, le=1000)
    max_chars: int = Field(default=12000, ge=1, le=12000)

    @model_validator(mode="after")
    def validate_lines(self) -> TeacherJudgeFileTextCollector:
        if self.read_mode in {"head", "tail"} and self.lines is None:
            raise ValueError("file_text 的 head/tail 必須提供 lines")
        if self.read_mode == "full" and self.lines is not None:
            raise ValueError("file_text 的 full 不應提供 lines")
        return self


class TeacherJudgeFileStatCollector(TeacherJudgeLocatedCollector):
    type: Literal["file_stat"]
    path: str = Field(..., min_length=1, max_length=1024)


def _percent_encode_non_ascii(value: str) -> str:
    """只做百分比編碼非 ASCII 字元，ASCII 原樣保留。

    ``urlopen`` 送不出去非 ASCII 的路徑／查詢字串，所以儲存時先編碼。
    ASCII（含空白與控制字元）原樣保留，讓寫入契約檢查仍看得到
    這些字元；若在此編掉，讀取已存資料後就無法再分辨出壞網址。
    """
    return "".join(
        quote(char, safe="") if ord(char) > 127 else char for char in value
    )


class TeacherJudgeLocalhostHttpCollector(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["localhost_http"]
    method: Literal["GET", "HEAD"] = "GET"
    url: str = Field(..., min_length=1, max_length=2048)
    timeout_seconds: int = Field(default=10, ge=1, le=60)
    max_chars: int = Field(default=12000, ge=1, le=12000)

    @field_validator("url")
    @classmethod
    def validate_localhost_url(cls, value: str) -> str:
        # 只檢查主機與百分比編碼：空白／控制字元與連接埠是否可用
        # 是寫入契約 TeacherJudgeTypedCheckStep 的責任，讀取已存資料
        # 時這些問題不能讓整份檢查表讀不回來。urlparse 本身失敗
        # （例如未閉合的 IPv6 括號）仍由這裡拒絕。
        parsed = urlparse(value)
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.hostname not in {
                "localhost",
                "127.0.0.1",
                "::1",
            }
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("localhost_http.url 必須指向 localhost、127.0.0.1 或 ::1")
        # urllib.request.urlopen 送不出去非 ASCII 的路徑／查詢字串，
        # 儲存時先做百分比編碼，讓執行時收到的是合法的網址。
        return urlunparse(
            parsed._replace(
                path=_percent_encode_non_ascii(parsed.path),
                params=_percent_encode_non_ascii(parsed.params),
                query=_percent_encode_non_ascii(parsed.query),
                fragment=_percent_encode_non_ascii(parsed.fragment),
            )
        )


class TeacherJudgePeerPingCollector(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["peer_ping"]
    timeout_seconds: int = Field(default=10, ge=1, le=60)


TeacherJudgeCollector = Annotated[
    TeacherJudgeCommandCollector
    | TeacherJudgeFileTextCollector
    | TeacherJudgeFileStatCollector
    | TeacherJudgeLocalhostHttpCollector
    | TeacherJudgePeerPingCollector,
    Field(discriminator="type"),
]


class TeacherJudgeReturncodeAssertion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["returncode_equals"]
    expected: int


class TeacherJudgeTextEqualsAssertion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["text_equals"]
    expected: str
    normalize: Literal["strip", "none"] = "strip"


class TeacherJudgeTextContainsAssertion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["text_contains"]
    # 空白檢查放在寫入契約 TeacherJudgeTypedCheckStep：讀取已存
    # 資料時，空 expected 不能讓整份檢查表讀不回來。
    expected: str = Field(...)
    normalize: Literal["strip", "none"] = "none"


class TeacherJudgeNumberCompareAssertion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["number_compare"]
    # NaN／Infinity 不是合法的 JSON，寫進 PostgreSQL json 欄位會失敗。
    expected: float = Field(..., allow_inf_nan=False)
    operator: Literal["eq", "ne", "gt", "gte", "lt", "lte"]


class TeacherJudgeJsonPathEqualsAssertion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["json_path_equals"]
    path: str = Field(..., min_length=1, max_length=255)
    expected: Any

    @field_validator("expected")
    @classmethod
    def reject_non_finite_expected(cls, value: Any) -> Any:
        # 巢狀結構裡的 NaN／Infinity 同樣不是合法 JSON，寫入後無法再讀回。
        pending: list[Any] = [value]
        while pending:
            current = pending.pop()
            if isinstance(current, float) and not math.isfinite(current):
                raise ValueError("json_path_equals.expected 不可包含 NaN 或 Infinity")
            if isinstance(current, dict):
                pending.extend(current.keys())
                pending.extend(current.values())
            elif isinstance(current, (list, tuple, set, frozenset)):
                pending.extend(current)
        return value


class TeacherJudgeExistsAssertion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["exists"]
    expected: bool


TeacherJudgeAssertion = Annotated[
    TeacherJudgeReturncodeAssertion
    | TeacherJudgeTextEqualsAssertion
    | TeacherJudgeTextContainsAssertion
    | TeacherJudgeNumberCompareAssertion
    | TeacherJudgeJsonPathEqualsAssertion
    | TeacherJudgeExistsAssertion,
    Field(discriminator="type"),
]


class TeacherJudgeTypedCheckStep(BaseModel):
    """The single write contract; legacy steps are decoded separately."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=240)
    collector: TeacherJudgeCollector
    assertion: TeacherJudgeAssertion | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_working_directory(cls, value: Any) -> Any:
        collector = value.get("collector") if isinstance(value, dict) else None
        if isinstance(collector, dict) and "cwd" in collector:
            raise ValueError("不再支援 collector.cwd；檔案與程式位置必須使用絕對路徑")
        return value

    @model_validator(mode="before")
    @classmethod
    def reject_unusable_localhost_url(cls, value: Any) -> Any:
        # urlparse 會先把網址裡的 tab／換行刪掉，after 驗證看到的
        # 已是清洗過的網址；空白與控制字元要在欄位驗證前檢查原始輸入。
        # 連接埠與其餘字元也一併在這裡擋，after 驗證再檢查清洗後
        # 的 collector（例如由 model_dump 迴圈進來的步驟）。
        if not isinstance(value, dict):
            return value
        collector = value.get("collector")
        if not isinstance(collector, dict) or collector.get("type") != "localhost_http":
            return value
        url = collector.get("url")
        if not isinstance(url, str):
            return value
        if any(ord(char) < 32 or ord(char) == 127 or char.isspace() for char in url):
            raise ValueError("localhost_http.url 不可包含空白或控制字元")
        try:
            _port = urlparse(url).port
        except ValueError:
            raise ValueError("localhost_http.url 的連接埠無效") from None
        return value

    @field_validator("id", "title")
    @classmethod
    def reject_blank_identity(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("step id/title 不可空白")
        return value

    @model_validator(mode="after")
    def validate_write_contract(self) -> TeacherJudgeTypedCheckStep:
        # 寫入契約才擋送不出去的 localhost_http 網址與沒有檢查內容的
        # text_contains：讀取已存資料走 TeacherJudgeRubricCheckStep，
        # 壞資料要能讀回來，再由製作腳本的阻擋檢查逐項回報。
        if isinstance(self.collector, TeacherJudgeLocalhostHttpCollector):
            if any(
                ord(char) < 32 or ord(char) == 127 or char.isspace()
                for char in self.collector.url
            ):
                raise ValueError("localhost_http.url 不可包含空白或控制字元")
            parsed = urlparse(self.collector.url)
            try:
                # 連接埠不是數字或超出範圍時，讀取 .port 會拋 ValueError。
                _port = parsed.port
            except ValueError:
                raise ValueError("localhost_http.url 的連接埠無效") from None
        if isinstance(self.assertion, TeacherJudgeTextContainsAssertion) and not (
            self.assertion.expected.strip()
        ):
            # 空字串（或純空白）永遠出現在任何輸出中，這種檢查沒有檢查內容。
            raise ValueError("text_contains.expected 不可為空白")
        return self


class TeacherJudgeRubricCheckStep(BaseModel):
    """Canonical executable step with a read-compatible legacy shape.

    All new proposal data uses typed ``collector``/``assertion`` fields. The
    flat and template/command fields remain optional so persisted rubrics can
    be read without making the retired keys part of new writes.
    """

    id: str | None = Field(default=None, min_length=1, max_length=120)
    title: str | None = Field(default=None, max_length=240)
    collector: TeacherJudgeCollector | None = Field(
        default=None,
        description="Typed read-only evidence collector; required by the new Check Plan contract",
    )
    assertion: TeacherJudgeAssertion | None = Field(
        default=None,
        description="Typed deterministic assertion; omitted for teacher judgement",
    )
    template_key: str | None = Field(
        default=None,
        description="Legacy template key; read/convert only",
    )
    command_key: str | None = Field(
        default=None,
        description="Legacy command catalog key; read/convert only",
    )
    command_label: str | None = Field(
        default=None,
        description="Legacy command display name",
    )
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Legacy nested execution parameters",
    )
    argv: list[str] | None = Field(
        default=None,
        min_length=1,
        description="Legacy flat argv; read/convert only. New steps use collector.argv",
    )
    cwd: str | None = Field(
        default=None,
        description="Legacy stored cwd; read only. New steps require absolute file paths and omit cwd",
    )
    timeout_seconds: int | None = Field(
        default=None,
        ge=1,
        le=300,
        description="Legacy flat timeout; read/convert only. New command steps use collector.timeout_seconds",
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_flat_parameters(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if data.get("collector") is not None:
            unknown = set(data) - {
                "id",
                "title",
                "collector",
                "assertion",
                "template_key",
                "command_key",
                "command_label",
                "parameters",
                "argv",
                "cwd",
                "timeout_seconds",
            }
            if unknown:
                raise ValueError(
                    "typed check step contains unknown fields: "
                    + ", ".join(sorted(unknown))
                )
            return data
        raw_parameters = data.get("parameters")
        parameters = dict(raw_parameters) if isinstance(raw_parameters, dict) else {}
        for key in ("argv", "cwd", "timeout_seconds"):
            if key in data and data[key] is not None:
                parameters.setdefault(key, data[key])
        if parameters:
            data["parameters"] = parameters
        if not data.get("template_key") and not data.get("command_key"):
            for key in ("argv", "cwd", "timeout_seconds"):
                if key not in data:
                    data[key] = parameters.get(key)
        return data

    @field_validator("parameters", mode="before")
    @classmethod
    def _drop_retired_parameters(cls, value: Any) -> Any:
        return sanitize_check_step_parameters(value)

    @field_validator("argv")
    @classmethod
    def validate_flat_argv(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if any(not part.strip() for part in value):
            raise ValueError("argv 必須只包含非空字串")
        return value

    @model_validator(mode="after")
    def require_legacy_identity_or_flat_argv(self) -> TeacherJudgeRubricCheckStep:
        if self.collector is not None:
            if not self.id:
                raise ValueError("typed check step requires id")
            if not self.title or not self.title.strip():
                raise ValueError("typed check step requires title")
            if (
                self.template_key
                or self.command_key
                or self.command_label
                or self.parameters
                or self.argv is not None
                or self.cwd is not None
                or self.timeout_seconds is not None
            ):
                raise ValueError("typed check step cannot include legacy command fields")
            return self
        if not self.template_key and not self.command_key and self.argv is None:
            raise ValueError("flat check step requires argv")
        return self

    @model_serializer(mode="plain")
    def _serialize_contract(self) -> dict[str, Any]:
        if self.collector is not None:
            typed_result: dict[str, Any] = {
                "id": self.id,
                "title": self.title,
                "collector": self.collector.model_dump(mode="json"),
            }
            if self.assertion is not None:
                typed_result["assertion"] = self.assertion.model_dump(mode="json")
            return typed_result
        if self.template_key or self.command_key:
            result: dict[str, Any] = {
                "template_key": self.template_key,
                "command_key": self.command_key,
                "parameters": self.parameters,
            }
            if self.command_label is not None:
                result["command_label"] = self.command_label
            return result
        result = {}
        if self.argv is not None:
            result["argv"] = self.argv
        if self.cwd is not None:
            result["cwd"] = self.cwd
        if self.timeout_seconds is not None:
            result["timeout_seconds"] = self.timeout_seconds
        return result

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: Any,
        handler: Any,
    ) -> dict[str, Any]:
        """Advertise only current writes; stored legacy rows remain readable."""
        return cast("dict[str, Any]", handler(TeacherJudgeTypedCheckStep.__pydantic_core_schema__))


class TeacherJudgeRubricItem(BaseModel):
    """單一檢查項目。"""

    id: str = Field(..., description="檢查項目唯一 ID")
    title: str = Field(..., description="檢查項目名稱")
    checked: bool = Field(default=False, description="是否已確認")
    detectable: Literal["auto", "partial", "manual"] = Field(
        default="manual",
        description="腳本取證支援：auto=可執行取證、partial=缺少資訊、manual=不支援",
    )
    judgement_mode: Literal["ai", "teacher"] = Field(
        default="ai",
        description="結果核對方式：ai=系統自動核對、teacher=導師依腳本證據核查",
    )
    detection_method: str | None = Field(
        default=None,
        description="腳本取證方式說明（detectable=auto/partial 時填寫）",
    )
    fallback: str | None = Field(
        default=None,
        description="無法自動偵測時的替代建議",
    )
    missing_information: list[str] = Field(
        default_factory=list,
        description="目前尚缺、補齊後才可能產生並執行取證腳本的資訊。",
    )
    target_node_key: str | None = Field(
        default=None,
        max_length=80,
        description=(
            "班級內的邏輯機器身份；P1/P2/P3 僅為顯示標籤，不能取代 node_key。"
        ),
    )
    peer_node_key: str | None = Field(
        default=None,
        max_length=80,
        description=(
            "選填；由 target_node_key 執行節點觀察的同班級邏輯機器身份。"
            "P1/P2/P3 僅為輸入與顯示別名。"
        ),
    )
    check_steps: list[TeacherJudgeRubricCheckStep] = Field(
        default_factory=list,
        description="本階段只產生計劃書；新 Save/Create 使用 typed collector/assertion，不代表已執行。",
    )

    @field_validator("missing_information", mode="before")
    @classmethod
    def _drop_retired_gaps(cls, value: Any) -> Any:
        return sanitize_rubric_missing_information(value)


class TeacherJudgeRubricAnalysis(BaseModel):
    """AI 核對檢查表後的結構化結果。"""

    items: list[TeacherJudgeRubricItem] = Field(default_factory=list)
    total_items: int = Field(default=0)
    checked_count: int = Field(default=0)
    auto_count: int = Field(default=0)
    partial_count: int = Field(default=0)
    manual_count: int = Field(default=0)
    detectability_needs_review: bool = Field(
        default=False,
        description="檢查項目異動後，既有證據收集支援是否需要重新核查。",
    )
    pending_review_item_ids: list[str] = Field(
        default_factory=list,
        description="尚未重新確認證據收集支援的檢查項目 ID。",
    )
    summary: str = Field(default="", description="AI 整體說明（繁體中文）")


class TeacherJudgeRubricChatMessage(BaseModel):
    """對話訊息。"""

    role: Literal["user", "assistant"] = Field(..., description="'user' 或 'assistant'")
    content: str = Field(..., description="訊息內容")


class TeacherJudgeRubricExportRequest(BaseModel):
    """匯出 Excel 請求。"""

    items: list[dict[str, Any]] = Field(..., min_length=1)
    summary: str = Field(default="")


TeacherJudgeFileStatusLiteral = Literal["active", "replaced"]
TeacherJudgeScriptLanguageLiteral = Literal["python", "shell", "bat"]
TeacherJudgeScriptSourceLiteral = Literal["ai_generated", "regenerated"]
TeacherJudgeScriptStatusLiteral = Literal[
    "draft", "review_failed", "reviewed", "approved", "archived"
]
TeacherJudgeScriptRunTargetScopeLiteral = Literal[
    "all_students_on_node", "all_with_vm", "running_only", "manual"
]
TeacherJudgeScriptRunStatusLiteral = Literal[
    "pending", "running", "completed", "failed", "cancelled"
]
TeacherJudgeSessionStatusLiteral = Literal["active", "archived"]
TeacherJudgeAttachmentStatusLiteral = Literal["ready", "failed"]
TeacherJudgeMessageRoleLiteral = Literal["user", "assistant"]
TeacherJudgeMessageTypeLiteral = Literal["chat", "rubric_proposal", "system_notice"]
TeacherJudgeSessionCreationModeLiteral = Literal["blank", "existing"]
TeacherJudgeFileSourceTypeLiteral = Literal["uploaded", "created"]


class TeacherJudgeSessionCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    # 一週一個對話：建立時一定要掛到週次
    teaching_class_week_id: uuid.UUID
    selected_file_id: uuid.UUID | None = None
    creation_mode: TeacherJudgeSessionCreationModeLiteral | None = None
    rubric_name: str | None = Field(default=None, max_length=255)
    environment_keys: list[str] | None = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        if "\x00" in value:
            # PostgreSQL text 欄位不接受 NUL，寫入時會變成 500；先在這裡擋下。
            raise ValueError(t("schemas.title_contains_null_character"))
        title = value.strip()
        if not title:
            raise ValueError(t("schemas.title_blank"))
        return title

    @field_validator("rubric_name")
    @classmethod
    def validate_rubric_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "\x00" in value:
            # PostgreSQL text 欄位不接受 NUL，寫入時會變成 500；先在這裡擋下。
            raise ValueError(t("schemas.rubric_name_contains_null_character"))
        name = value.strip()
        if not name:
            raise ValueError(t("schemas.rubric_name_blank"))
        return name

    @field_validator("environment_keys")
    @classmethod
    def normalize_environment_keys(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        normalized = list(
            dict.fromkeys(str(key).strip().lower() for key in value if str(key).strip())
        )
        if any(key not in SUPPORTED_TEMPLATE_KEYS for key in normalized):
            raise ValueError(t("schemas.environment_keys_unsupported"))
        return normalized

    def model_post_init(self, __context: Any) -> None:
        # ``creation_mode=None`` intentionally preserves the legacy contract:
        # callers may create a session with only title/selected_file_id.
        if self.creation_mode == "blank":
            if self.selected_file_id is not None:
                raise ValueError(t("schemas.blank_creation_no_file"))
            if not self.rubric_name:
                raise ValueError(t("schemas.blank_creation_requires_rubric_name"))
        elif self.creation_mode == "existing":
            if self.selected_file_id is None:
                raise ValueError(t("schemas.existing_creation_requires_file"))
            if self.rubric_name is not None or self.environment_keys is not None:
                raise ValueError(t("schemas.existing_creation_no_blank_fields"))


class TeacherJudgeSessionUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    teaching_class_week_id: uuid.UUID | None = None
    selected_file_id: uuid.UUID | None = None
    status: TeacherJudgeSessionStatusLiteral | None = None
    is_pinned: bool | None = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "\x00" in value:
            raise ValueError(t("schemas.title_contains_null_character"))
        title = value.strip()
        if not title:
            raise ValueError(t("schemas.title_blank"))
        return title


class TeacherJudgeSessionPublic(BaseModel):
    id: str
    active_artifact_set_id: str | None = None
    teaching_class_id: str
    teaching_class_week_id: str | None = None
    title: str
    status: TeacherJudgeSessionStatusLiteral
    selected_file_id: str | None
    selected_file_name: str | None = None
    selected_file_item_count: int | None = None
    template_key: str | None = None
    summary: str
    message_count: int = 0
    script_count: int = 0
    run_count: int = 0
    created_by: str | None
    created_at: str
    updated_at: str
    last_activity_at: str
    pinned_at: str | None = None


class TeacherJudgeSessionMessageCreateRequest(BaseModel):
    content: str = Field(default="", max_length=20000)
    analysis_revision: int | None = Field(default=None, ge=1)
    attachment_ids: list[uuid.UUID] = Field(default_factory=list, max_length=5)
    is_refine: bool = Field(
        default=False,
        description="True = 以目前檢查表執行整表潤飾",
    )


class TeacherJudgeSessionMessagePublic(BaseModel):
    id: str
    session_id: str
    role: TeacherJudgeMessageRoleLiteral
    content: str
    message_type: TeacherJudgeMessageTypeLiteral
    metadata_json: dict[str, Any]
    attachments: list[TeacherJudgeSessionAttachmentPublic] = Field(default_factory=list)
    created_by: str | None
    created_at: str


class TeacherJudgeSessionChatResponse(BaseModel):
    user_message: TeacherJudgeSessionMessagePublic
    assistant_message: TeacherJudgeSessionMessagePublic
    rubric_proposal: list[dict[str, Any]] | None = None
    base_revision: int | None = None


class TeacherJudgeSessionAttachmentPublic(BaseModel):
    id: str
    session_id: str
    message_id: str | None = None
    original_filename: str
    media_type: str | None = None
    size_bytes: int
    file_hash: str
    status: TeacherJudgeAttachmentStatusLiteral
    error_message: str | None = None
    created_at: str


class TeacherJudgeSessionAttachmentUploadResponse(BaseModel):
    attachment: TeacherJudgeSessionAttachmentPublic


class TeacherJudgeSessionScriptCreateRequest(BaseModel):
    """Create a session script only from the currently confirmed rubric revision."""

    analysis_revision: int | None = Field(default=None, ge=1)


class TeacherJudgeScriptUpdateRequest(BaseModel):
    """Rename a managed script artifact."""

    name: str = Field(..., min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError(t("schemas.name_blank"))
        return name


class TeacherJudgeScriptArtifactPublic(BaseModel):
    id: str
    artifact_set_id: str | None = None
    target_node_key: str | None = None
    source_analysis_revision: int | None = None
    teaching_class_id: str
    session_id: str | None = None
    name: str
    template_key: str
    rubric_snapshot_json: dict[str, Any]
    source_file_id: str | None
    source_file_snapshot_json: dict[str, Any]
    script_language: TeacherJudgeScriptLanguageLiteral
    script_content: str
    source: TeacherJudgeScriptSourceLiteral
    version: int
    status: TeacherJudgeScriptStatusLiteral
    policy_check_result_json: dict[str, Any]
    ai_review_result_json: dict[str, Any]
    created_by: str | None
    approved_by: str | None
    created_at: str
    updated_at: str
    approved_at: str | None


class TeacherJudgeFilePublic(BaseModel):
    id: str
    teaching_class_id: str
    uploaded_by: str | None
    original_filename: str | None
    file_hash: str | None
    template_key: str
    source_type: TeacherJudgeFileSourceTypeLiteral = "uploaded"
    display_name: str
    environment_keys: list[str] = Field(default_factory=list)
    analysis_revision: int = 1
    analysis_json: dict[str, Any]
    status: TeacherJudgeFileStatusLiteral
    created_at: str
    updated_at: str


class TeacherJudgeFileAnalysisUpdateRequest(BaseModel):
    analysis: TeacherJudgeRubricAnalysis = Field(
        description="新增或異動步驟使用 typed Collector／Assertion；既有 legacy 執行計畫僅可原樣保留，由儲存服務比較目前版本後驗證。",
    )
    expected_revision: int | None = Field(default=None, ge=1)


class TeacherJudgeSessionForkRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    # 一週只能有一個對話：複製一定要放到另一個還沒有對話的週次
    teaching_class_week_id: uuid.UUID

    @field_validator("title")
    @classmethod
    def normalize_fork_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "\x00" in value:
            raise ValueError(t("schemas.title_contains_null_character"))
        title = value.strip()
        if not title:
            raise ValueError(t("schemas.title_blank"))
        return title


class TeacherJudgeScriptRunCreateRequest(BaseModel):
    """Create an execution run for an approved managed script."""

    target_scope: TeacherJudgeScriptRunTargetScopeLiteral = "manual"
    target_node_key: str | None = Field(default=None, max_length=80)
    target_vmids: list[int] = Field(default_factory=list)

    @field_validator("target_node_key")
    @classmethod
    def normalize_target_node_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    @field_validator("target_vmids")
    @classmethod
    def validate_target_vmids(cls, value: list[int]) -> list[int]:
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def validate_target_selector(self) -> TeacherJudgeScriptRunCreateRequest:
        if self.target_scope == "manual":
            if not self.target_vmids:
                raise ValueError(t("schemas.target_vmids_empty"))
            return self
        if self.target_scope == "all_students_on_node":
            if not self.target_node_key:
                raise ValueError(t("schemas.target_node_key_required"))
            if self.target_vmids:
                raise ValueError(t("schemas.target_vmids_not_allowed"))
            return self
        # Keep the pre-node-selector API usable while old callers migrate. The
        # service still resolves these scopes from the explicitly supplied VMIDs.
        if not self.target_node_key and not self.target_vmids:
            raise ValueError(t("schemas.target_node_key_required"))
        if self.target_node_key and self.target_vmids:
            raise ValueError(t("schemas.target_vmids_not_allowed"))
        return self


class TeacherJudgeScriptRunPublic(BaseModel):
    id: str
    run_batch_id: str | None = None
    teaching_class_id: str
    artifact_id: str
    target_scope: TeacherJudgeScriptRunTargetScopeLiteral
    target_snapshot_json: dict[str, Any]
    status: TeacherJudgeScriptRunStatusLiteral
    progress_json: dict[str, Any]
    result_summary_json: dict[str, Any]
    target_results_json: dict[str, Any]
    started_by: str | None
    started_at: str | None
    finished_at: str | None
    created_at: str
    updated_at: str
    prepared_at: str | None = None
    request_id: str | None = None


class TeacherJudgeScriptRunSummary(BaseModel):
    id: str
    run_batch_id: str | None = None
    teaching_class_id: str
    artifact_id: str
    status: TeacherJudgeScriptRunStatusLiteral
    progress_json: dict[str, Any]
    result_summary_json: dict[str, Any]
    started_at: str | None
    finished_at: str | None
    created_at: str
    updated_at: str
    prepared_at: str | None = None
    request_id: str | None = None


class TeacherJudgeScriptSetPublic(BaseModel):
    artifact_set_id: str
    is_active: bool = False
    source_is_current: bool = False
    teaching_class_id: str
    session_id: str | None = None
    source_file_id: str | None = None
    source_analysis_revision: int | None = None
    status: Literal["approved", "review_failed", "mixed"]
    children: list[TeacherJudgeScriptArtifactPublic]


class TeacherJudgeScriptSetRunRequest(BaseModel):
    """整組腳本執行範圍：全班，或只檢查指定學生（例如已回報完成的人）。"""

    target_scope: Literal["all_students_in_set", "students"] = "all_students_in_set"
    # A client keeps this ID when retrying an acknowledgement that was lost.
    run_batch_id: uuid.UUID | None = None
    # target_scope="students" 時要檢查的學生（使用者 id）
    user_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def validate_students(self) -> TeacherJudgeScriptSetRunRequest:
        if self.target_scope == "students" and not self.user_ids:
            raise ValueError(t("schemas.run_students_required"))
        if self.target_scope != "students" and self.user_ids:
            raise ValueError(t("schemas.run_students_only_for_students_scope"))
        self.user_ids = list(dict.fromkeys(self.user_ids))
        return self


class TeacherJudgeProgressItem(BaseModel):
    id: str
    title: str
    machine_node_key: str | None = None


class TeacherJudgeStudentProgress(BaseModel):
    """一位學生在這週檢查的自評回報（不含執行結果）。"""

    user_id: str
    # 名單列 id（TeachingClassStudent.id）：批次結果的 student_id 是這個值，
    # 前端要靠它把成員清單讀不到時的有結果列與這份回報合併成同一位學生。
    student_id: str | None = None
    full_name: str | None = None
    email: str
    completed_item_ids: list[str] = Field(default_factory=list)
    ready_at: str | None = None
    updated_at: str | None = None
    # 老師給這位學生這週的回覆（沒回覆是空字串）；再回覆會覆蓋
    teacher_reply: str = ""
    teacher_reply_at: str | None = None


class TeacherJudgeStudentReplyRequest(BaseModel):
    """老師給一位學生這週的回覆；空白＝不回覆（清掉之前的回覆）。"""

    feedback: str = Field(default="", max_length=4000)


class TeacherJudgeStudentReplyPublic(BaseModel):
    user_id: str
    teacher_reply: str = ""
    teacher_reply_at: str | None = None


class TeacherJudgeSessionProgressPublic(BaseModel):
    """導師核查用：這週檢查的項目，以及全班每位學生回報完成到哪裡。"""

    items: list[TeacherJudgeProgressItem]
    students: list[TeacherJudgeStudentProgress]


class TeacherJudgeRunBatchNodePublic(BaseModel):
    target_node_key: str
    display_label: str | None = None
    artifact_id: str
    run_id: str
    status: TeacherJudgeScriptRunStatusLiteral
    progress_json: dict[str, Any]
    result_summary_json: dict[str, Any]


class TeacherJudgeRunBatchSummary(BaseModel):
    run_batch_id: str
    artifact_set_id: str | None = None
    teaching_class_id: str
    session_id: str | None = None
    status: Literal["pending", "running", "completed", "completed_with_failures", "failed", "cancelled"]
    summary: dict[str, int]
    request_id: str | None = None
    started_by: str | None = None
    created_at: str | None = None
    prepared_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    error_message: str | None = None
    timing: dict[str, float | None] = Field(default_factory=dict)


class TeacherJudgeRunBatchPublic(TeacherJudgeRunBatchSummary):
    nodes: list[TeacherJudgeRunBatchNodePublic]
    students: list[dict[str, Any]] = Field(default_factory=list)


class TeacherJudgeRunTargetPublic(BaseModel):
    id: str
    run_id: str
    student_id: str | None
    vmid: int | None
    node_key: str | None
    status: Literal["queued", "running", "completed", "failed", "cancelled"]
    stage: str
    reason_code: str | None
    exit_code: int | None
    created_at: str
    updated_at: str
    queued_at: str | None
    started_at: str | None
    script_finished_at: str | None
    received_at: str | None
    finished_at: str | None
    timing: dict[str, Any]
    result: dict[str, Any]


class TeacherJudgeRunTargetPage(BaseModel):
    data: list[TeacherJudgeRunTargetPublic]
    total: int


class TeacherJudgeTargetReviewUpdate(BaseModel):
    """Teacher-owned decisions and optional feedback for one run target."""

    feedback: str = Field(default="", max_length=4000)
    decisions: dict[str, Literal["pass", "fail"]] = Field(default_factory=dict)

    @field_validator("feedback")
    @classmethod
    def normalize_feedback(cls, value: str) -> str:
        return value.strip()

    @field_validator("decisions")
    @classmethod
    def validate_decisions(
        cls, value: dict[str, Literal["pass", "fail"]]
    ) -> dict[str, Literal["pass", "fail"]]:
        if len(value) > 100:
            raise ValueError("A target review cannot contain more than 100 decisions")
        normalized: dict[str, Literal["pass", "fail"]] = {}
        for raw_check_id, decision in value.items():
            check_id = raw_check_id.strip()
            if not check_id or len(check_id) > 255:
                raise ValueError("Review check ids must contain 1 to 255 characters")
            normalized[check_id] = decision
        return normalized
