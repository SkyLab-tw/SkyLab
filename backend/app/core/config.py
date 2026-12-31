import logging
import secrets
import warnings
from typing import Annotated, Any, Literal
from urllib.parse import quote

from pydantic import (
    AnyUrl,
    BeforeValidator,
    EmailStr,
    HttpUrl,
    PostgresDsn,
    computed_field,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing_extensions import Self

logger = logging.getLogger(__name__)


def parse_cors(v: Any) -> list[str] | str:
    if isinstance(v, str) and not v.startswith("["):
        return [i.strip() for i in v.split(",") if i.strip()]
    elif isinstance(v, list | str):
        return v
    raise ValueError(v)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # Use top level .env file (one level above ./backend/)
        env_file="../.env",
        env_ignore_empty=True,
        extra="ignore",
    )
    API_V1_STR: str = "/api/v1"
    SECRET_KEY: str = secrets.token_urlsafe(32)
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440  # 1 day
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7  # 7 days
    # 登入節流（每分鐘）。暴力破解的主要防線是依帳號計次；依 IP 的上限要容得下
    # 整班共用一個 NAT 出口（rootless Docker 的 builtin port driver 甚至會讓
    # 所有人看起來都是同一個 IP），只用來擋單一來源大量撞不同帳號。
    LOGIN_RATE_LIMIT_PER_IP: int = 300
    LOGIN_RATE_LIMIT_PER_ACCOUNT: int = 10
    # 公開註冊會執行 Argon2 並永久寫入 User；AI API 控制面每次操作也會寫 DB。
    # 兩者使用短窗 Redis 節流，另外各自保留 Turnstile／DB quota 第二道防線。
    SIGNUP_RATE_LIMIT_PER_IP: int = 20
    SIGNUP_RATE_LIMIT_PER_SUBNET: int = 60
    SIGNUP_RATE_LIMIT_GLOBAL: int = 120
    AI_API_CONTROL_RATE_LIMIT_PER_USER: int = 10
    FRONTEND_HOST: str = "http://127.0.0.1:5173"
    # External URL for the desktop client installer (e.g. GitHub Releases asset).
    # When set, /desktop-client/download redirects here instead of serving a local file.
    # Set either value to "local" to serve a matching file from static/downloads/
    # instead: an empty value is ignored (env_ignore_empty), so it cannot be
    # used to switch to a local file.
    DESKTOP_CLIENT_DOWNLOAD_URL: str = (
        "https://github.com/SkyLab-tw/SkyLab-Connect/"
        "releases/latest/download/SkyLab-Connect-Setup.exe"
    )
    DESKTOP_CLIENT_MAC_DOWNLOAD_URL: str = (
        "https://github.com/SkyLab-tw/SkyLab-Connect/"
        "releases/latest/download/SkyLab-Connect-mac-universal.dmg"
    )

    @field_validator(
        "DESKTOP_CLIENT_DOWNLOAD_URL", "DESKTOP_CLIENT_MAC_DOWNLOAD_URL"
    )
    @classmethod
    def _desktop_download_url_local(cls, value: str) -> str:
        if isinstance(value, str) and value.strip().lower() == "local":
            return ""
        return value
    # Desktop VPN control plane. The public endpoint host falls back to the
    # configured Gateway VM host when left empty.
    WIREGUARD_ENDPOINT_HOST: str = ""
    WIREGUARD_ENDPOINT_PORT: int = 51821
    WIREGUARD_INTERFACE: str = "wg0"
    WIREGUARD_CLIENT_SUBNET: str = "10.250.0.0/16"
    WIREGUARD_VM_SUBNET: str = "10.10.0.0/16"
    WIREGUARD_KEEPALIVE_SECONDS: int = 25
    WIREGUARD_SESSION_TTL_SECONDS: int = 28800
    WIREGUARD_RECONCILE_ENABLED: bool = True
    WIREGUARD_RECONCILE_INTERVAL_SECONDS: int = 60
    WIREGUARD_REVOKED_RETENTION_DAYS: int = 30
    # Local/test convenience for switching accounts on one physical device.
    # Production should keep this disabled so public keys remain account-bound.
    WIREGUARD_ALLOW_INACTIVE_PEER_TRANSFER: bool = False
    # Required on purpose: silently defaulting to "local" would relax
    # the default-secret checks (warn instead of failing startup), let
    # Redis failures fail open, and expose /docs in a deployment that
    # merely forgot to set this variable.
    ENVIRONMENT: Literal["local", "staging", "production"]
    ENABLE_SIGNUP: bool = True

    # Logging
    LOG_LEVEL: str = "INFO"
    # False = ANSI color console (local dev); True = JSON console (production/Docker)
    LOG_JSON: bool = False
    LOG_DIR: str = "logs"
    LOG_FILE_ENABLED: bool = True

    # Redis：HTTP 限流、JWT 撤銷名單與 arq 任務佇列共用同一台。
    # 這裡是開關與連線字串的唯一來源，`features/ai/config.py` 只是代理過來；
    # 兩份設定各自讀 .env 時，一邊 true 一邊 false 會讓限流靜默失效。
    # 非 local 環境啟用後連不上 Redis，lifespan 會直接讓啟動失敗（fail-closed）。
    REDIS_ENABLED: bool = False
    REDIS_URL: str = "redis://localhost:6379/0"

    # When false, the lifespan skips starting the VM request scheduler.
    # Set to false in CI/test environments that cannot reach Proxmox,
    # so scheduler ticks don't block test startup on connection timeouts.
    SCHEDULER_ENABLED: bool = True

    # 虛擬教室：單一 VNC session 的下游訂閱者上限
    CLASSROOM_MAX_SUBSCRIBERS: int = 250
    # 虛擬教室：每個訂閱者的訊息佇列深度（滿了直接斷開該訂閱者）
    CLASSROOM_SUBSCRIBER_QUEUE_SIZE: int = 256
    # 虛擬教室：下游 RFB 握手逾時（秒）。握手不完成就一直佔著名額，
    # 惡意或壞掉的 client 可以靠這點把整個 session 的訂閱名額耗光。
    CLASSROOM_HANDSHAKE_TIMEOUT_SECONDS: float = 10.0
    # 虛擬教室：上游 PVE vncwebsocket 連線與握手的逾時（秒）
    CLASSROOM_UPSTREAM_TIMEOUT_SECONDS: float = 10.0

    # LXC 終端機：最後一個瀏覽器離開後，後端替那台機器保留終端連線的秒數；
    # 期間重新打開會接回原畫面。0 表示不保留，關掉視窗就斷線
    TERMINAL_SESSION_IDLE_SECONDS: float = 900.0
    # LXC 終端機：每台機器保留多少位元組的輸出，重新接上時重播
    TERMINAL_REPLAY_BUFFER_BYTES: int = 262144
    # LXC 終端機：沒有瀏覽器接著的保留連線上限，超過就先收最久沒人接的那個
    TERMINAL_MAX_DETACHED_SESSIONS: int = 100

    # 顯卡調整需要換節點時，離線搬移（含複製本機磁碟）最多等幾秒；逾時當成失敗，
    # PVE 端的搬移任務不會被取消
    GPU_MIGRATE_TIMEOUT_SECONDS: float = 7200.0
    # 時間隨磁碟大小而定的 PVE 任務（複製、建立 LXC、快照回滾、擴充磁碟）最多等幾秒。
    # 逾時不會取消 PVE 端的任務；半途而廢的新機器等任務結束後由平台自動刪除。
    # 刪除機器最多等 20 分鐘、建立與刪除快照 5 分鐘，不受這個值放寬
    PVE_LONG_TASK_TIMEOUT_SECONDS: float = 14400.0

    # 每台機器只能用平台配發的 IP 送封包（PVE 的 ipfilter-net0 ipset），防止改 IP 冒用
    # Gateway 或別人的機器。只套在 IP 由平台寫進去的機器；關掉不會移除已經建好的限制
    FIREWALL_IPFILTER_ENABLED: bool = False

    BACKEND_CORS_ORIGINS: Annotated[
        list[AnyUrl] | str, BeforeValidator(parse_cors)
    ] = []

    @computed_field  # type: ignore[prop-decorator]
    @property
    def all_cors_origins(self) -> list[str]:
        return [str(origin).rstrip("/") for origin in self.BACKEND_CORS_ORIGINS] + [
            self.FRONTEND_HOST
        ]

    PROJECT_NAME: str
    SENTRY_DSN: HttpUrl | None = None
    # Fraction of transactions sampled for Sentry performance tracing.
    # 1.0 (100%) is only sensible for low-traffic staging; keep low in prod.
    SENTRY_TRACES_SAMPLE_RATE: float = 0.1
    # 版本標記（例如 git commit），Sentry 用來區分哪一版開始出錯；留空不送。
    SENTRY_RELEASE: str | None = None
    # /metrics 的 Bearer token。留空＝不驗證（/metrics 只綁在內網與 127.0.0.1，
    # nginx 不轉發）；有設時 Prometheus 要帶同一個 token 才抓得到。
    METRICS_TOKEN: str | None = None
    # Gateway 上的 exporter port（install.sh 裝的 prometheus-node-exporter／
    # prometheus-nginx-exporter 預設值）；Prometheus 經 /metrics/gateway-targets 取得
    GATEWAY_NODE_EXPORTER_PORT: int = 9100
    GATEWAY_NGINX_EXPORTER_PORT: int = 9113
    # 監控 stack 的 Grafana：後端探測內網位址判斷有沒有啟用（沒開 monitoring
    # profile 時連不到），資源監控頁的「在 Grafana 查看詳細」按鈕連到 GRAFANA_ROOT_URL
    # （與 compose 帶給 Grafana 的同一個值），未設定時用同網域的 /grafana/。
    GRAFANA_INTERNAL_URL: str = "http://grafana:3000/grafana"
    GRAFANA_ROOT_URL: str | None = None
    # 管理員免密碼進 Grafana：資源監控頁發一個只在 /grafana/ 有效的 httponly cookie，
    # nginx auth_request 以它向後端換身分標頭交給 Grafana auth.proxy。這是它的效期。
    GRAFANA_SESSION_EXPIRE_MINUTES: int = 480
    POSTGRES_SERVER: str
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str
    POSTGRES_PASSWORD: str = ""
    POSTGRES_DB: str = ""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def SQLALCHEMY_DATABASE_URI(self) -> PostgresDsn:
        # Percent-encode the userinfo first: PostgresDsn.build leaves
        # "/", "#", "?" and "%" raw, so a password like "ab/cd#1" makes
        # the URL unparseable and "a%41b" decodes to "aAb". quote(safe="")
        # encodes every delimiter; build then keeps the %XX sequences.
        return PostgresDsn.build(
            scheme="postgresql+psycopg",
            username=quote(self.POSTGRES_USER, safe=""),
            password=quote(self.POSTGRES_PASSWORD, safe="")
            if self.POSTGRES_PASSWORD
            else None,
            host=self.POSTGRES_SERVER,
            port=self.POSTGRES_PORT,
            path=self.POSTGRES_DB,
        )

    SMTP_TLS: bool = True
    SMTP_SSL: bool = False
    SMTP_PORT: int = 587
    SMTP_HOST: str | None = None
    SMTP_USER: str | None = None
    SMTP_PASSWORD: str | None = None
    EMAILS_FROM_EMAIL: EmailStr | None = None
    EMAILS_FROM_NAME: str | None = None
    # SMTP over STARTTLS／SMTP_SSL 一律驗證伺服器憑證與主機名稱。郵件伺服器
    # 用校內私有 CA 簽發時，把該 CA 的 PEM 檔路徑設在這裡；留空＝系統信任庫。
    SMTP_CA_CERT_FILE: str | None = None

    @model_validator(mode="after")
    def _smtp_tls_and_ssl_are_exclusive(self) -> Self:
        if self.SMTP_TLS and self.SMTP_SSL:
            raise ValueError(
                "SMTP_TLS and SMTP_SSL are mutually exclusive; "
                "enable only one of them."
            )
        return self

    @model_validator(mode="after")
    def _set_default_emails_from(self) -> Self:
        if not self.EMAILS_FROM_NAME:
            self.EMAILS_FROM_NAME = self.PROJECT_NAME
        return self

    EMAIL_RESET_TOKEN_EXPIRE_HOURS: int = 48

    @computed_field  # type: ignore[prop-decorator]
    @property
    def emails_enabled(self) -> bool:
        # MailCatcher 只供本機開發：非 local 環境沿用範本的 mailcatcher
        # 視同未設定真正的郵件伺服器，不可誤判為已啟用寄信。
        if self.ENVIRONMENT != "local" and self.SMTP_HOST == "mailcatcher":
            return False
        return bool(self.SMTP_HOST and self.EMAILS_FROM_EMAIL)

    @model_validator(mode="after")
    def _warn_mailcatcher_outside_local(self) -> Self:
        if self.ENVIRONMENT != "local" and self.SMTP_HOST == "mailcatcher":
            logger.warning(
                "SMTP_HOST is set to mailcatcher outside the local environment; "
                "outgoing mail is disabled. Set a real SMTP server to send mail."
            )
        return self

    EMAIL_TEST_USER: EmailStr = "test@example.com"
    FIRST_SUPERUSER: EmailStr
    FIRST_SUPERUSER_PASSWORD: str

    # Google 登入只驗證 ID token 的 aud，不需要 client secret。
    GOOGLE_CLIENT_ID: str | None = None

    # Cloudflare Turnstile 機器人驗證（密碼／LDAP 登入與註冊）。兩把都填才啟用；
    # site key 經公開的 /login/methods 交給前端，secret key 只留在後端。
    TURNSTILE_SITE_KEY: str | None = None
    TURNSTILE_SECRET_KEY: str | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def turnstile_enabled(self) -> bool:
        return bool(self.TURNSTILE_SITE_KEY and self.TURNSTILE_SECRET_KEY)

    @model_validator(mode="after")
    def _require_turnstile_for_public_signup(self) -> Self:
        if (
            self.ENVIRONMENT != "local"
            and self.ENABLE_SIGNUP
            and not self.turnstile_enabled
        ):
            raise ValueError(
                "TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY are required when "
                "ENABLE_SIGNUP=true outside the local environment."
            )
        if (
            self.ENVIRONMENT != "local"
            and self.ENABLE_SIGNUP
            and (not self.emails_enabled or self.SMTP_HOST == "mailcatcher")
        ):
            raise ValueError(
                "A real SMTP_HOST and EMAILS_FROM_EMAIL are required when "
                "ENABLE_SIGNUP=true outside the local environment."
            )
        return self

    # LDAP over ldaps:// / StartTLS 一律驗證伺服器憑證與主機名稱。網域控制站
    # 用校內私有 CA 簽發時，把該 CA 的 PEM 檔路徑設在這裡；留空＝系統信任庫。
    LDAP_CA_CERT_FILE: str | None = None

    # PVE 連線（PROXMOX_*）與 vLLM（VLLM_*）都不在這裡：PVE 由初始化精靈／
    # 「PVE 連線」頁存進 DB，vLLM 由 app.ai 各功能的設定物件讀取。
    # .env 裡殘留的舊變數因 extra="ignore" 會被忽略。

    def _check_default_secret(self, var_name: str, value: str | None) -> None:
        if value == "changethis":
            message = (
                f'The value of {var_name} is "changethis", '
                "for security, please change it, at least for deployments."
            )
            if self.ENVIRONMENT == "local":
                warnings.warn(message, stacklevel=1)
            else:
                raise ValueError(message)

    @model_validator(mode="after")
    def _validate_cors_origins(self) -> Self:
        if self.ENVIRONMENT == "production" and self.BACKEND_CORS_ORIGINS:
            origins = (
                [self.BACKEND_CORS_ORIGINS]
                if isinstance(self.BACKEND_CORS_ORIGINS, str)
                else self.BACKEND_CORS_ORIGINS
            )
            if any(str(o).strip() == "*" for o in origins):
                raise ValueError(
                    "Wildcard '*' CORS origin is not allowed in production. "
                    "Please specify explicit origins."
                )
        return self

    def _check_secret_key_is_fixed(self) -> None:
        # SECRET_KEY 也衍生 Fernet 金鑰加密 DB 裡的憑證。沒設（或 .env 寫
        # `SECRET_KEY=`，env_ignore_empty 視同沒設）時會退回每個行程各自的
        # 隨機值：backend 與 worker 金鑰不同、重啟後所有加密值都解不開。
        if "SECRET_KEY" not in self.model_fields_set:
            message = (
                "SECRET_KEY is not set. It must be a fixed value shared by the "
                "backend and the worker: it signs JWTs and derives the key that "
                "encrypts stored credentials, so a random per-process key makes "
                "them unrecoverable after a restart."
            )
            if self.ENVIRONMENT == "local":
                warnings.warn(message, stacklevel=1)
            else:
                raise ValueError(message)
        elif len(self.SECRET_KEY) < 32 and self.ENVIRONMENT != "local":
            # 不直接拒絕：既有部署換鑰要跑 scripts/rotate_secret_key.py。
            warnings.warn(
                "SECRET_KEY is shorter than 32 characters; rotate it with "
                "scripts/rotate_secret_key.py.",
                stacklevel=1,
            )

    @model_validator(mode="after")
    def _enforce_non_default_secrets(self) -> Self:
        self._check_secret_key_is_fixed()
        self._check_default_secret("SECRET_KEY", self.SECRET_KEY)
        self._check_default_secret("POSTGRES_PASSWORD", self.POSTGRES_PASSWORD)
        self._check_default_secret(
            "FIRST_SUPERUSER_PASSWORD", self.FIRST_SUPERUSER_PASSWORD
        )

        return self


settings = Settings()  # type: ignore
