"""防火牆相關 API schemas"""

import uuid
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.i18n import t

# ─── 基礎型別 ──────────────────────────────────────────────────────────────────

# 協定名稱會被寫進 PVE 防火牆規則與 nginx 設定檔（server 區塊註解與 listen），
# 只允許小寫英數與連字號，避免換行等字元污染產生的設定
_PROTOCOL_PATTERN = r"^[a-z0-9-]{1,16}$"

# 對外 port 轉發能用的協定：Gateway 的 nginx stream 只有 TCP 與 UDP
PORT_FORWARD_PROTOCOLS = frozenset({"tcp", "udp"})


def _normalize_protocol_value(value: object) -> object:
    if isinstance(value, str):
        return value.strip().lower()
    return value


class PortSpec(BaseModel):
    """端口規格（port=0 表示無端口協定，如 icmp/esp 等）

    三種入站存取模式：
    - domain 有值 → 反向代理（nginx http）
    - external_port 有值 → Port 轉發（nginx stream）
    - 兩者皆無 → 僅開放防火牆
    """

    port: int = Field(ge=0, le=65535, description="端口號；0 表示無端口協定")
    protocol: str = Field(
        default="tcp",
        pattern=_PROTOCOL_PATTERN,
        description="協定 (tcp/udp/icmp/esp/ah/...)",
    )
    external_port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description="外網入站 port（Port 轉發用）",
    )
    domain: str | None = Field(
        default=None,
        max_length=255,
        description="對外網域名稱（反向代理用）",
    )
    enable_https: bool = Field(
        default=True,
        description="反向代理是否啟用 HTTPS（用管理員設定在 Gateway 上的憑證）",
    )
    allow_indexing: bool = Field(
        default=False,
        description="對外網址是否讓搜尋引擎收錄；預設不收錄（Gateway 回應帶 X-Robots-Tag: noindex）",
    )

    @field_validator("protocol", mode="before")
    @classmethod
    def _normalize_protocol(cls, value: object) -> object:
        return _normalize_protocol_value(value)


# ─── 連線管理 ──────────────────────────────────────────────────────────────────


class ConnectionCreate(BaseModel):
    """建立 VM 間連線（或 VM 到網關，或 Internet 入站）"""

    source_vmid: int | None = Field(description="來源 VM ID；None 代表網關（Internet 入站）")
    target_vmid: int | None = Field(
        default=None, description="目標 VM ID；None 代表網關（上網）"
    )
    ports: list[PortSpec] = Field(description="允許通過的端口列表")
    direction: Literal["one_way", "bidirectional"] = Field(
        default="one_way",
        description="連線方向：one_way（單向）或 bidirectional（雙向）",
    )

    @model_validator(mode="after")
    def _check_gateway_protocols(self) -> "ConnectionCreate":
        # 只在建立時擋：PortSpec 也用在拓撲回應與刪除連線，那裡要能帶出、刪掉
        # 以前留下的不合法紀錄
        for spec in self.ports:
            if spec.domain and spec.external_port is not None:
                # domain 走反向代理、external_port 走 port 轉發，兩者不能同時
                # 指定：建立時 domain 優先、external_port 會被靜默忽略
                raise ValueError(t("firewall.domain_and_external_port_exclusive"))
            if spec.domain and spec.protocol != "tcp":
                raise ValueError(t("firewall.domain_tcp_only"))
            if (
                spec.external_port is not None
                and spec.protocol not in PORT_FORWARD_PROTOCOLS
            ):
                raise ValueError(t("firewall.port_forward_protocols"))
        return self


class ConnectionDelete(BaseModel):
    """刪除 VM 間連線"""

    source_vmid: int | None = Field(description="來源 VM ID；None 代表網關")
    target_vmid: int | None = Field(
        default=None, description="目標 VM ID；None 代表網關"
    )
    ports: list[PortSpec] | None = Field(
        default=None, description="要刪除的端口；None 代表刪除全部連線"
    )


# ─── 對外服務（單台 VM 的 Internet 入站發布） ──────────────────────────────────

PublishMode = Literal["domain", "port_forward", "firewall_only"]


class PublishedServiceRef(BaseModel):
    """用內部 port + 協定指認一條已發布的服務"""

    port: int = Field(ge=0, le=65535, description="VM 內部 port；0 代表無端口協定")
    protocol: str = Field(default="tcp", pattern=_PROTOCOL_PATTERN)

    @field_validator("protocol", mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        return _normalize_protocol_value(value)


class PublishedServiceCreate(BaseModel):
    """發布一條對外服務：三種模式對應 PortSpec 的 domain / external_port / 皆無"""

    port: int = Field(ge=1, le=65535, description="VM 內部 port")
    protocol: str = Field(default="tcp", pattern=_PROTOCOL_PATTERN)
    mode: PublishMode = Field(default="firewall_only")
    domain: str | None = Field(default=None, max_length=255, description="完整網域（mode=domain）")
    enable_https: bool = Field(default=True)
    allow_indexing: bool = Field(
        default=False, description="讓搜尋引擎收錄這個網址（mode=domain；預設不收錄）"
    )
    external_port: int | None = Field(
        default=None, ge=1, le=65535, description="外部 port（mode=port_forward）"
    )

    @field_validator("protocol", mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        return _normalize_protocol_value(value)

    @field_validator("domain", mode="before")
    @classmethod
    def _normalize_domain(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip().lower().rstrip(".")
            return cleaned or None
        return value

    @model_validator(mode="after")
    def _check_mode_fields(self) -> "PublishedServiceCreate":
        if self.mode == "domain":
            if not self.domain:
                raise ValueError(t("firewall.domain_required"))
            if self.protocol != "tcp":
                raise ValueError(t("firewall.domain_tcp_only"))
            self.external_port = None
        elif self.mode == "port_forward":
            if self.external_port is None:
                raise ValueError(t("firewall.external_port_required"))
            if self.protocol not in PORT_FORWARD_PROTOCOLS:
                raise ValueError(t("firewall.port_forward_protocols"))
            self.domain = None
        else:
            self.domain = None
            self.external_port = None
        if self.mode != "domain":
            # 沒有網址就沒有網頁可收錄
            self.allow_indexing = False
        return self

    def to_port_spec(self) -> PortSpec:
        return PortSpec(
            port=self.port,
            protocol=self.protocol,
            external_port=self.external_port,
            domain=self.domain,
            enable_https=self.enable_https,
            allow_indexing=self.allow_indexing,
        )


class PublishedServiceUpdate(BaseModel):
    """把既有的一條服務換成新的設定（先刪後建）"""

    current: PublishedServiceRef
    replacement: PublishedServiceCreate


class PublishedServiceIndexingUpdate(BaseModel):
    """切換一條對外網址是否讓搜尋引擎收錄（網址只走 tcp，用內部 port 指認）"""

    port: int = Field(ge=1, le=65535, description="VM 內部 port")
    allow_indexing: bool


class PublishedService(BaseModel):
    """對外服務（回應）"""

    port: int
    protocol: str = "tcp"
    mode: PublishMode
    domain: str | None = None
    enable_https: bool = True
    allow_indexing: bool = False
    external_port: int | None = None
    url: str | None = Field(default=None, description="mode=domain 時的完整網址")
    firewall_rule_present: bool = Field(
        default=True,
        description="Proxmox 上是否有對應的 SkyLab 入站規則；False 代表只有 DB 紀錄",
    )


# ─── 佈局管理 ──────────────────────────────────────────────────────────────────


class LayoutNodeUpdate(BaseModel):
    """更新節點位置"""

    vmid: int | None = Field(default=None, description="VM ID；None 代表 gateway")
    node_type: Literal["vm", "gateway"] = Field(description="節點類型")
    position_x: float = Field(description="X 座標")
    position_y: float = Field(description="Y 座標")


class LayoutUpdate(BaseModel):
    """批次更新圖形佈局"""

    nodes: list[LayoutNodeUpdate]


# ─── 防火牆規則 ────────────────────────────────────────────────────────────────


class FirewallRuleCreate(BaseModel):
    """建立防火牆規則（原始 Proxmox 規則）"""

    type: Literal["in", "out"] = Field(description="規則方向")
    action: Literal["ACCEPT", "DROP", "REJECT"] = Field(description="動作")
    source: str | None = Field(default=None, description="來源 IP/CIDR")
    dest: str | None = Field(default=None, description="目標 IP/CIDR")
    proto: str | None = Field(default=None, description="協定 (tcp/udp/icmp)")
    dport: str | None = Field(default=None, description="目標端口或範圍")
    sport: str | None = Field(default=None, description="來源端口或範圍")
    enable: int = Field(default=1, description="是否啟用 (1=是, 0=否)")
    comment: str | None = Field(default=None, description="備註")


class FirewallRuleUpdate(BaseModel):
    """更新防火牆規則"""

    action: Literal["ACCEPT", "DROP", "REJECT"] | None = None
    source: str | None = None
    dest: str | None = None
    proto: str | None = None
    dport: str | None = None
    sport: str | None = None
    enable: int | None = None
    comment: str | None = None


# ─── 回應 schemas ──────────────────────────────────────────────────────────────


class FirewallRulePublic(BaseModel):
    """防火牆規則（回應）"""

    pos: int
    type: str
    action: str
    source: str | None = None
    dest: str | None = None
    proto: str | None = None
    dport: str | None = None
    sport: str | None = None
    macro: str | None = Field(
        default=None,
        description="PVE 預設服務名稱（如 SSH、HTTP）；用 macro 的規則沒有 proto／dport",
    )
    iface: str | None = Field(default=None, description="限定的網路介面")
    enable: int = 1
    comment: str | None = None
    is_managed: bool = Field(
        default=False,
        description="是否由 SkyLab 管理（comment 含 SkyLab: 前綴）",
    )


class FirewallOptionsPublic(BaseModel):
    """防火牆選項（回應）"""

    enable: bool
    policy_in: str
    policy_out: str


class TopologyNode(BaseModel):
    """拓撲圖中的節點"""

    vmid: int | None = None
    name: str
    node_type: Literal["vm", "gateway"]
    vm_type: Literal["qemu", "lxc"] | None = None
    status: str | None = None
    ip_address: str | None = None
    firewall_enabled: bool = False
    firewall_read_failed: bool = Field(
        default=False,
        description="讀不到這台的防火牆選項或規則；True 時 firewall_enabled 與邊都不可信，不是真的關閉或沒有規則",
    )
    position_x: float = 100.0
    position_y: float = 100.0
    # 師生關係：老師會看到班級底下學生的機器，學生看到自己的課堂機但不能管。
    # can_manage 與 require_resource_management 同一套規則，前端據此決定能否拉線／改規則。
    can_manage: bool = True
    owner_name: str | None = Field(
        default=None, description="機器不是自己的時才帶（老師／管理員視角）"
    )
    teaching_class_name: str | None = Field(
        default=None, description="課堂機所屬班級名稱"
    )
    teaching_class_id: uuid.UUID | None = Field(
        default=None, description="課堂機所屬班級 id；分組以 id 為準，名稱不可重複的限制不存在"
    )
    teaching_class_code: str | None = Field(
        default=None, description="班級代碼；同名班級消歧用"
    )
    teaching_class_term: str | None = Field(
        default=None, description="班級學期；同名班級消歧用"
    )
    machine_kind: Literal[
        "personal", "shared", "teaching_class", "quick_practice", "course"
    ] = Field(default="personal", description="機器來源，與 ResourcePublic 同一套")
    class_relation: Literal["student", "teacher"] | None = Field(
        default=None, description="班級機：我是這班的學生或老師"
    )


class TopologyEdge(BaseModel):
    """拓撲圖中的連線"""

    source_vmid: int | None = None
    target_vmid: int | None = None
    ports: list[PortSpec] = []
    direction: Literal["one_way", "bidirectional"] = "one_way"
    topology_managed: bool = Field(
        default=False,
        description="Whether the connection is managed by an environment topology",
    )


class TopologyResponse(BaseModel):
    """完整拓撲資料（節點 + 連線）"""

    nodes: list[TopologyNode]
    edges: list[TopologyEdge]


__all__ = [
    "PortSpec",
    "ConnectionCreate",
    "ConnectionDelete",
    "LayoutNodeUpdate",
    "LayoutUpdate",
    "FirewallRuleCreate",
    "FirewallRuleUpdate",
    "FirewallRulePublic",
    "FirewallOptionsPublic",
    "TopologyNode",
    "TopologyEdge",
    "TopologyResponse",
    "PublishMode",
    "PublishedService",
    "PublishedServiceCreate",
    "PublishedServiceIndexingUpdate",
    "PublishedServiceRef",
    "PublishedServiceUpdate",
]
