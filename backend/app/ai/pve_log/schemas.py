from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.i18n import t


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str | None = Field(
        default=None, description="使用者輸入的自然語言問題", max_length=2000
    )
    # 單一 user turn 內伺服器最多 6 輪工具呼叫、每輪最多 6 個呼叫
    # （每輪一筆 assistant 加上每個呼叫一筆 tool），一輪對話可能產生
    # 數十筆訊息；前端只剩一輪時不會裁切。上限要容得下伺服器自己
    # 產生的一輪，必須與 history._MAX_HISTORY_MESSAGES 同步，
    # 字元上限另由 history 裁切舊段。
    messages: list[dict[str, Any]] | None = Field(
        default=None,
        description="完整的對話歷史（用於中斷與接續對話）",
        max_length=120,
    )

    @model_validator(mode="after")
    def require_one_input_mode(self) -> ChatRequest:
        has_message = bool(self.message and self.message.strip())
        has_history = bool(self.messages)
        if has_message and has_history:
            raise ValueError(t("pveLog.messageAndMessagesExclusive"))
        if not has_message and not has_history:
            raise ValueError(t("pveLog.messageOrMessagesRequired"))
        return self


class ToolCallRecord(BaseModel):
    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = Field(default=None)
    tool_call_id: str | None = Field(default=None)


class ChatResponse(BaseModel):
    reply: str
    tools_called: list[ToolCallRecord] = Field(default_factory=list)
    needs_confirmation: bool = Field(default=False)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None


class NodeInfo(BaseModel):
    node: str
    status: str
    cpu_usage: float
    cpu_cores: int
    mem_used_bytes: int
    mem_total_bytes: int
    mem_used_pct: float
    disk_used_bytes: int
    disk_total_bytes: int
    disk_used_pct: float
    uptime_seconds: int | None = None


class StorageInfo(BaseModel):
    node: str
    storage: str
    storage_type: str
    content: str
    avail_bytes: int
    used_bytes: int
    total_bytes: int
    used_pct: float
    active: bool
    enabled: bool
    shared: bool


class ResourceSummary(BaseModel):
    vmid: int
    name: str
    resource_type: str
    node: str
    status: str
    pool: str | None = None
    cpu_usage: float
    cpu_cores: int
    mem_used_bytes: int
    mem_total_bytes: int
    mem_used_pct: float
    # PVE 的 cluster/resources 對 qemu 不提供磁碟已用量（disk 固定回 0），
    # 未知時為 None，不可讀成真的 0。
    disk_used_bytes: int | None
    disk_total_bytes: int
    disk_used_pct: float | None
    net_in_bytes: int
    net_out_bytes: int
    uptime_seconds: int | None = None
    is_template: bool


class ResourceStatus(BaseModel):
    vmid: int
    node: str
    resource_type: str
    status: str
    cpu_usage: float
    cpu_cores: int
    mem_used_bytes: int
    mem_total_bytes: int
    mem_used_pct: float
    disk_read_bytes: int
    disk_write_bytes: int
    disk_total_bytes: int
    net_in_bytes: int
    net_out_bytes: int
    uptime_seconds: int | None = None
    pid: int | None = None
    # 暫停中的 QEMU VM 在 PVE 仍回 status=running，真正的狀態在
    # qmpstatus；設定鎖（backup／migrate／snapshot 等）在 lock。
    qmp_status: str | None = None
    lock: str | None = None


class ResourceConfig(BaseModel):
    vmid: int
    node: str
    resource_type: str
    name: str | None = None
    cpu_cores: int | None = None
    cpu_type: str | None = None
    memory_mb: int | None = None
    disk_info: str | None = None
    disk_size_gb: int | None = None
    os_type: str | None = None
    net0: str | None = None
    description: str | None = None
    tags: str | None = None
    onboot: bool = False
    protection: bool = False
    raw: dict[str, Any] = Field(default_factory=dict)


class NetworkInterface(BaseModel):
    vmid: int
    name: str
    inet: str | None = None
    inet6: str | None = None
    hwaddr: str | None = None


class ClusterInfo(BaseModel):
    cluster_name: str | None = None
    is_cluster: bool
    node_count: int
    quorate: bool
    cluster_version: int | None = None


class SSHExecRequest(BaseModel):
    vmid: int = Field(description="目標 VM 或 LXC 的 ID")
    command: str = Field(description="要執行的指令內容", min_length=1)
    ssh_user: str = Field(
        default="root",
        description="SSH 登入帳號；不填或為伺服器預設帳號時，依機器類型自動決定（LXC 用 root、VM 用 cloud-init 的 ciuser）",
    )
    ssh_port: int = Field(default=22, ge=1, le=65535, description="SSH 埠號（預設 22）")
    require_confirm: bool = Field(
        default=False, description="是否需要等待使用者確認（回傳 pending 狀態）"
    )


class SSHExecResult(BaseModel):
    vmid: int = Field(default=0)
    host: str = Field(default="")
    ssh_user: str = Field(default="")
    command: str = Field(default="")
    stdout: str = Field(default="")
    stderr: str = Field(default="")
    stdout_truncated: bool = Field(
        default=False, description="stdout 是否因輸出上限而截斷"
    )
    stderr_truncated: bool = Field(
        default=False, description="stderr 是否因輸出上限而截斷"
    )
    # 只有真的取得遠端結束碼時才填值；黑名單攔截、待確認、使用者拒絕、
    # token 無效等「指令未執行」的回傳一律是 None，不可沿用 0 讓模型
    # 誤判成已執行成功。
    exit_code: int | None = Field(
        default=None, description="遠端指令的結束碼；指令未執行時為 null"
    )
    error: str | None = Field(default=None)
    blocked: bool = Field(default=False, description="是否因安全黑名單被攔截")
    block_reason: str | None = Field(default=None)
    pending: bool = Field(default=False, description="是否在等待使用者確認")
    confirm_token: str | None = Field(
        default=None, description="等待確認時的 Token（TTL 5 分鐘）"
    )


class SSHConfirmRequest(BaseModel):
    token: str | None = Field(default=None, description="執行時取得的 confirm_token")
    confirm_token: str | None = Field(
        default=None, description="相容欄位：可改以 confirm_token 傳入"
    )
    approved: bool = Field(description="是否允許執行")
    command: str | None = Field(
        default=None, description="可選：允許前覆寫要執行的指令內容"
    )
