#!/usr/bin/env python3
"""一次課程活動的建班流程：課程環境 → 班級 → 建機 → 審核 → 確認整組開機。

帳號由 seed-accounts.py 先在容器內建好；這支只走 API，所以權限檢查、容量
預留、建機佇列與排程都和老師在網頁上操作完全相同。只用標準庫，可以直接在
runner 上執行。每一步都先看現況再決定要不要做，失敗後直接重跑就會從中斷的
地方接著走。

時段設計（見 class_provision_service.recurrence_rule）：班級每週一個
00:00–23:59 的時段，建機完成後排程器在一分鐘內把目前時段的機器開起來；
時段外機器保留、學生可自行開機；班級到期時系統自動封存並回收機器。

設定全部走環境變數（密碼只從 GitHub Secret 帶入）：

- SKYLAB_API_URL              預設 http://127.0.0.1:8000/api/v1
- SKYLAB_ADMIN_EMAIL / SKYLAB_ADMIN_PASSWORD / SKYLAB_ADMIN_TOTP_SECRET（選填）
  或 SKYLAB_ADMIN_TOKEN（預先簽發的存取 token；啟用 Turnstile 時用這個登入，
  由 backend 容器內的 scripts/class-event/issue-tokens.py 簽發）
- TEACHER_EMAIL / TEACHER_PASSWORD，或 TEACHER_TOKEN（預先簽發的存取 token，
  由 backend 容器內的 scripts/class-event/issue-tokens.py 簽發）
- STUDENT_COUNT / STUDENT_EMAIL_PATTERN
- CLASS_NAME / CLASS_TERM
- START_DATE（非 dry-run 必填；dry-run 留白時用今天，Asia/Taipei）/ END_DATE（預設開始日加兩個月）
- LXC_IMAGE（PVE 上的 LXC 映像：完整 volid 如 local:vztmpl/debian-12-...，或檔名關鍵字
  如 ubuntu-24.04；空白自動挑，優先 Ubuntu、其次 Debian 的最新版）
- LXC_CPU / LXC_MEMORY_MB / LXC_DISK_GB
- PROVISION_TIMEOUT_MINUTES（預設 90）/ BOOT_TIMEOUT_MINUTES（預設 10）
- DRY_RUN                     ``true`` 時只登入管理員、挑範本、印出計畫
"""

from __future__ import annotations

import base64
import calendar
import hmac
import http.client
import json
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import sha1
from zoneinfo import ZoneInfo

TIMEZONE = "Asia/Taipei"
NODE_KEYS = ("lxc1", "lxc2")
# LXC_IMAGE 空白時依序找這些系列，同系列取自然排序最後（版本最新）的一份
PREFERRED_IMAGE_PREFIXES = ("ubuntu-", "debian-")
# 後端批次 API 在同一個請求裡逐台開機，小批送才不會撞到代理逾時
POWER_CHUNK_SIZE = 10
POLL_SECONDS = 30


class ScriptError(Exception):
    """可預期的失敗：訊息直接印給操作者看，不印 traceback。"""


class ApiError(ScriptError):
    def __init__(self, method: str, path: str, status: int, detail: str):
        super().__init__(f"{method} {path} → HTTP {status}：{detail}")
        self.status = status
        self.detail = detail


# ─── 設定 ─────────────────────────────────────────────────────────────────────


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, "").strip() or default
    if value is None:
        raise ScriptError(f"缺少環境變數 {name}")
    return value


def add_months(value: date, months: int) -> date:
    """加月份；目標月份沒有那一天時落在月底（1/31 + 1 個月 → 2/28）。"""
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


@dataclass(frozen=True)
class Config:
    api_url: str
    admin_email: str
    admin_password: str | None
    admin_token: str | None
    admin_totp_secret: str | None
    teacher_email: str
    teacher_password: str | None
    teacher_token: str | None
    student_emails: list[str]
    class_name: str
    class_term: str
    start_date: date
    end_date: date
    lxc_image: str | None
    lxc_cpu: int
    lxc_memory_mb: int
    lxc_disk_gb: int
    provision_timeout: timedelta
    boot_timeout: timedelta
    dry_run: bool

    @property
    def weekday(self) -> int:
        return self.start_date.weekday()

    @property
    def environment_name(self) -> str:
        return f"{self.class_name} 環境"


def load_config() -> Config:
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() == "true"
    start_date_raw = os.environ.get("START_DATE", "").strip()
    if not dry_run and not start_date_raw:
        raise ScriptError(
            "非 dry-run 時必須明確填 START_DATE（YYYY-MM-DD）；重跑時請填回第一次"
            "執行的開始日，不要留白。留白會用執行當天的日期，隔天或跨午夜重跑"
            "就會找不到原班級、再建出第二個班級與另一整套機器。"
        )
    today = datetime.now(ZoneInfo(TIMEZONE)).date()
    start_date = date.fromisoformat(
        start_date_raw or today.isoformat()
    )
    end_date = date.fromisoformat(_env("END_DATE", add_months(start_date, 2).isoformat()))
    if end_date < start_date:
        raise ScriptError(f"END_DATE {end_date} 早於 START_DATE {start_date}")
    count = int(_env("STUDENT_COUNT", "50"))
    pattern = _env("STUDENT_EMAIL_PATTERN")
    admin_token = os.environ.get("SKYLAB_ADMIN_TOKEN", "").strip() or None
    teacher_token = os.environ.get("TEACHER_TOKEN", "").strip() or None
    return Config(
        api_url=_env("SKYLAB_API_URL", "http://127.0.0.1:8000/api/v1").rstrip("/"),
        admin_email=_env("SKYLAB_ADMIN_EMAIL"),
        # 有預先簽發的 token 時不需要密碼（啟用 Turnstile 時帳密登入會被擋）
        admin_password=_env("SKYLAB_ADMIN_PASSWORD", "" if admin_token else None) or None,
        admin_token=admin_token,
        admin_totp_secret=os.environ.get("SKYLAB_ADMIN_TOTP_SECRET", "").strip() or None,
        teacher_email=_env("TEACHER_EMAIL").lower(),
        # dry-run 不以導師登入，允許先不設密碼；有預先簽發的 token 也不需要密碼
        teacher_password=_env(
            "TEACHER_PASSWORD", "" if dry_run or teacher_token else None
        )
        or None,
        teacher_token=teacher_token,
        student_emails=[pattern.format(n=n).lower() for n in range(1, count + 1)],
        class_name=_env("CLASS_NAME"),
        class_term=_env("CLASS_TERM", "課程活動"),
        start_date=start_date,
        end_date=end_date,
        lxc_image=os.environ.get("LXC_IMAGE", "").strip() or None,
        lxc_cpu=int(_env("LXC_CPU", "1")),
        lxc_memory_mb=int(_env("LXC_MEMORY_MB", "512")),
        lxc_disk_gb=int(_env("LXC_DISK_GB", "8")),
        provision_timeout=timedelta(minutes=int(_env("PROVISION_TIMEOUT_MINUTES", "90"))),
        boot_timeout=timedelta(minutes=int(_env("BOOT_TIMEOUT_MINUTES", "10"))),
        dry_run=dry_run,
    )


# ─── HTTP 與登入 ──────────────────────────────────────────────────────────────


class Api:
    def __init__(self, base_url: str):
        self.base_url = base_url

    def call(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: dict | list | None = None,
        form: dict | None = None,
    ):
        headers = {"Accept": "application/json"}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            try:
                error_raw = exc.read()
            except (OSError, http.client.HTTPException):
                # 錯誤回應的內文讀取也可能逾時或斷線（TimeoutError、
                # ConnectionResetError、IncompleteRead 等）；仍要以原本的
                # 狀態碼拋 ApiError，讓輪詢對 5xx 重試、4xx 立即放棄。
                raise ApiError(
                    method, path, exc.code, "錯誤內文讀取中斷"
                ) from None
            raise ApiError(method, path, exc.code, _error_detail(error_raw)) from None
        except urllib.error.URLError as exc:
            raise ScriptError(f"連不到 {self.base_url}：{exc.reason}") from None
        except (OSError, http.client.HTTPException) as exc:
            # 送出請求之後的逾時與斷線（TimeoutError、ConnectionResetError、
            # RemoteDisconnected 等）urllib 不會包成 URLError，原樣拋出會讓
            # main() 印 traceback；一律轉成可預期的 ScriptError。
            raise ScriptError(f"{method} {path} 連線中斷：{exc}") from None
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            # 代理回 200 但內文不是 JSON（例如 HTML 錯誤頁）時，不可讓
            # JSONDecodeError 的 traceback 漏到操作者面前；轉成可預期的
            # ScriptError，輪詢路徑會當成暫時性錯誤重試。
            raise ScriptError(
                f"{method} {path} 回應不是有效的 JSON："
                f"{raw.decode(errors='replace')[:200]}"
            ) from None


def _error_detail(raw: bytes) -> str:
    try:
        detail = json.loads(raw).get("detail")
    except (ValueError, AttributeError):
        return raw.decode(errors="replace")[:300]
    if isinstance(detail, list):
        return "; ".join(str(item.get("msg", item)) for item in detail)
    return str(detail)


def _is_transient_error(exc: BaseException) -> bool:
    """輪詢時值得再試一次的錯誤：5xx 與連線中斷；4xx 是明確拒絕，不重試。"""
    if isinstance(exc, ApiError):
        return 500 <= exc.status < 600
    return isinstance(exc, ScriptError)


def totp_code(secret: str, now: float | None = None) -> str:
    """RFC 6238（SHA1、6 位數、30 秒），與 app/utils/totp.py 相同參數。"""
    normalized = secret.strip().replace(" ", "").upper()
    key = base64.b32decode(normalized + "=" * (-len(normalized) % 8), casefold=True)
    counter = int((time.time() if now is None else now) // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(binary % 10**6).zfill(6)


def _is_turnstile_error(detail: str) -> bool:
    lowered = detail.lower()
    return any(
        marker in lowered or marker in detail
        for marker in ("turnstile", "機器人", "我不是機器人", "i am human", "human verification", "ロボット")
    )


def login(api: Api, email: str, password: str, totp_secret: str | None = None) -> str:
    try:
        result = api.call(
            "POST", "/login/access-token", form={"username": email, "password": password}
        )
    except ApiError as exc:
        if exc.status == 400 and _is_turnstile_error(exc.detail):
            raise ScriptError(
                f"{email} 無法以帳密登入：此部署已啟用 Cloudflare Turnstile，"
                "密碼登入需要 X-Turnstile-Token，CI 腳本無法產生。"
                "請改用預先簽發的存取 token（SKYLAB_ADMIN_TOKEN / TEACHER_TOKEN），"
                "或停用 Turnstile 後再執行。原始訊息："
                f"{exc.detail}"
            ) from None
        raise
    if result.get("totp_required"):
        if not totp_secret:
            raise ScriptError(f"{email} 已啟用兩步驟驗證，請設定 SKYLAB_ADMIN_TOTP_SECRET")
        result = api.call(
            "POST",
            "/login/totp",
            body={"totp_token": result["totp_token"], "code": totp_code(totp_secret)},
        )
    return result["access_token"]


def resolve_token(
    api: Api,
    *,
    email: str,
    password: str | None,
    totp_secret: str | None = None,
    preset: str | None = None,
    preset_env_name: str = "",
) -> str:
    """有預先簽發的 token 就直接用；否則先查 Turnstile 是否啟用再走帳密登入。

    啟用 Turnstile 的部署上，/login/access-token 沒有 X-Turnstile-Token 一律
    回 400，腳本無法自產 token，所以在登入前先用公開的 /login/methods 偵測，
    啟用時直接說明要改用預簽發 token，不要讓操作者看到莫名的 400。
    """
    if preset:
        return preset
    if not password:
        raise ScriptError(
            f"{email} 缺少登入密碼或預先簽發的存取 token"
            + (f"（{preset_env_name}）" if preset_env_name else "")
        )
    methods = api.call("GET", "/login/methods")
    if isinstance(methods, dict) and methods.get("turnstile_site_key"):
        raise ScriptError(
            f"{email} 無法以帳密登入：此部署已啟用 Cloudflare Turnstile，"
            "密碼登入需要 X-Turnstile-Token，CI 腳本無法產生。"
            "請在 backend 容器內執行 scripts/class-event/issue-tokens.py"
            " 用平台的簽發函式產生短效存取 token，經"
            f" {preset_env_name or '環境變數'} 傳入；"
            "或停用 Turnstile 後再執行。"
        )
    return login(api, email, password, totp_secret)


# ─── 課程環境 ─────────────────────────────────────────────────────────────────


def _image_file(volid: str) -> str:
    return volid.rsplit("/", 1)[-1]


def _natural_key(text: str) -> tuple:
    """自然排序鍵：數字片段以整數比較，12.12 要排在 12.7 之後。"""
    return tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in re.split(r"(\d+)", text)
    )


def resolve_lxc_image(api: Api, admin_token: str, wanted: str | None) -> str:
    """挑課程環境要用的 LXC 映像，回傳 PVE volid（local:vztmpl/...）。

    和網頁上課程環境編輯器「來源方式：VM／LXC → LXC → 選映像」同一份清單
    （GET /lxc/templates，跨連線彙總 PVE 上的 vztmpl）。
    """
    images = sorted(
        {item["volid"] for item in api.call("GET", "/lxc/templates", token=admin_token)},
        key=lambda volid: (_natural_key(_image_file(volid)), _natural_key(volid)),
    )
    listing = "、".join(_image_file(volid) for volid in images) or "（沒有）"
    print(f"可用的 LXC 映像：{listing}")
    if not images:
        raise ScriptError("PVE 上沒有任何 LXC 映像（vztmpl），請先在 PVE storage 下載 CT 範本")
    if wanted:
        matches = [
            volid
            for volid in images
            if volid == wanted or wanted.lower() in _image_file(volid).lower()
        ]
        if not matches:
            raise ScriptError(f"找不到 LXC 映像「{wanted}」；可用映像：{listing}")
        return matches[-1]
    for prefix in PREFERRED_IMAGE_PREFIXES:
        family = [volid for volid in images if _image_file(volid).lower().startswith(prefix)]
        if family:
            return family[-1]
    return images[-1]


def environment_body(cfg: Config, image: str) -> dict:
    nodes = [
        {
            "node_key": key,
            "source_type": "custom",
            "custom_image_ref": image,
            "custom_unprivileged": True,
            "name": f"LXC {index + 1}",
            "role": "lab",
            "resource_type": "lxc",
            "cpu": cfg.lxc_cpu,
            "memory_mb": cfg.lxc_memory_mb,
            "disk_gb": cfg.lxc_disk_gb,
            "network": "lab-net",
            "position_x": 80.0 + index * 280,
            "position_y": 120.0,
        }
        for index, key in enumerate(NODE_KEYS)
    ]
    return {
        "name": cfg.environment_name,
        "description": "每位學生兩台互通的 LXC（由 class-event CI 建立）",
        "usage_scope": "course",
        "nodes": nodes,
        # 兩台之間雙向全通；peer_policy=explicit 只開這條線，其餘隔離
        "edges": [
            {
                "source_node_key": NODE_KEYS[0],
                "target_node_key": NODE_KEYS[1],
                "direction": "bidirectional",
                "protocol": "any",
                "port": None,
            }
        ],
        "publications": [],
        "peer_policy": "explicit",
    }


def _environment_differences(existing: dict, body: dict) -> list[str]:
    """既有環境與本次輸入的節點規格差異（映像、CPU、記憶體、磁碟）。"""
    existing_nodes = {
        node.get("node_key"): node
        for node in existing.get("nodes") or []
        if isinstance(node, dict)
    }
    differences = []
    wanted_keys = set()
    for wanted in body.get("nodes") or []:
        key = wanted.get("node_key")
        wanted_keys.add(key)
        current = existing_nodes.get(key)
        if current is None:
            differences.append(f"節點 {key} 在既有環境中不存在")
            continue
        for field in ("custom_image_ref", "cpu", "memory_mb", "disk_gb"):
            if current.get(field) != wanted.get(field):
                differences.append(
                    f"節點 {key} 的 {field}：既有 {current.get(field)}、本次 {wanted.get(field)}"
                )
    for key in sorted(set(existing_nodes) - wanted_keys, key=str):
        differences.append(f"節點 {key} 在本次輸入中不存在")
    return differences


def ensure_environment(api: Api, token: str, cfg: Config, body: dict) -> str:
    """回傳已發布的課程環境版本 id。"""
    existing = [
        item
        for item in api.call("GET", "/course-environments", token=token)
        if item["name"] == cfg.environment_name
    ]
    if existing:
        if len(existing) > 1:
            raise ScriptError(
                f"找到 {len(existing)} 個同名課程環境「{cfg.environment_name}」，"
                "無法判斷要沿用哪一個，請先在網頁把多餘的同名課程環境改名"
                "（PATCH /course-environments/{id}/basics 允許已發布的環境改名；"
                "沒有班級引用時也可以刪除），改名到只剩一個同名環境後再重跑。"
            )
        environment = existing[0]
        differences = _environment_differences(environment, body)
        if differences:
            if environment["status"] == "published":
                # 已發布版本不可修改（PUT 會被後端拒絕）；默默沿用舊規格
                # 會讓計畫印出新規格、實際卻按舊規格建機，所以直接停下來。
                raise ScriptError(
                    f"同名課程環境「{cfg.environment_name}」已發布，規格與本次"
                    "輸入不一致，無法默默沿用：" + "；".join(differences)
                    + f"。請先在網頁把舊的課程環境「{cfg.environment_name}」改名"
                    "（PATCH /course-environments/{id}/basics 允許已發布的環境"
                    "改名；沒有班級引用時也可以刪除），再重跑；腳本找不到同名"
                    "環境就會用新規格建立並發布，planning 班級的"
                    "prepare_and_submit 會自動改綁新版本。"
                )
            environment = api.call(
                "PUT", f"/course-environments/{environment['id']}", token=token, body=body
            )
            print(f"課程環境「{environment['name']}」規格已依本次輸入更新")
        else:
            print(f"沿用課程環境「{environment['name']}」v{environment['version']}")
    else:
        environment = api.call("POST", "/course-environments", token=token, body=body)
        print(f"已建立課程環境「{environment['name']}」")
    if environment["status"] != "published":
        environment = api.call(
            "POST", f"/course-environments/{environment['id']}/publish", token=token
        )
        print("課程環境已發布")
    return environment["version_id"]


# ─── 班級 ─────────────────────────────────────────────────────────────────────


def _roster_emails(item: dict) -> set[str]:
    """班級詳情裡學生列的信箱（老師自己的列在 instructor_machine，不算學生）。"""
    return {
        str(student.get("email")).lower()
        for student in item.get("students") or []
        if isinstance(student, dict) and student.get("email")
    }


def _reconcile_existing_class(api: Api, token: str, cfg: Config, item: dict) -> dict:
    """沿用既有班級前，先確認結束日、學期與名單和本次輸入一致。

    planning 時日期與學期還能 PATCH，缺的學生留給 prepare_and_submit 補加；
    但多出的學生這支腳本不會移除。planning 之後這些都改不回來了（結束日
    只能在班級頁往後延長、補加只能在可上課後），若直接沿用，計畫印出新值、
    實際卻按舊值建機，所以不一致就停下來指出差異，不要假裝成功。
    """
    existing_emails = _roster_emails(item)
    wanted = set(cfg.student_emails)
    missing = sorted(wanted - existing_emails)
    extra = sorted(existing_emails - wanted)
    if item["status"] == "planning":
        if extra:
            raise ScriptError(
                f"班級「{item['name']}」名單裡有多出本次輸入以外的學生"
                f"（{extra[:5]}…），這支腳本不會移除他們，請在班級頁移除後再重跑。"
            )
        patch: dict[str, str] = {}
        if item.get("end_date") != cfg.end_date.isoformat():
            patch["end_date"] = cfg.end_date.isoformat()
        if item.get("term") != cfg.class_term:
            patch["term"] = cfg.class_term
        if patch:
            item = api.call(
                "PATCH", f"/teaching-classes/{item['id']}", token=token, body=patch
            )
            print(f"班級「{item['name']}」的結束日／學期已依本次輸入更新")
        return item
    differences: list[str] = []
    if item.get("end_date") != cfg.end_date.isoformat():
        differences.append(
            f"結束日：既有 {item.get('end_date')}、本次 {cfg.end_date.isoformat()}"
        )
    if item.get("term") != cfg.class_term:
        differences.append(f"學期：既有 {item.get('term')}、本次 {cfg.class_term}")
    if missing:
        differences.append(f"名單缺少 {len(missing)} 位學生：{missing[:5]}…")
    if extra:
        differences.append(f"名單多出 {len(extra)} 位學生：{extra[:5]}…")
    if differences:
        raise ScriptError(
            f"沿用的班級「{item['name']}」（{item['status']}）和本次輸入不一致："
            + "；".join(differences)
            + "。已建好的班級不能用這支腳本直接修改：結束日請到班級頁往後"
            "延長、名單請到班級頁補加或移除，修正後再重跑。"
        )
    return item


def ensure_class(api: Api, token: str, cfg: Config) -> dict:
    classes = api.call("GET", "/teaching-classes", token=token)
    for item in classes:
        if (
            item["name"] == cfg.class_name
            and item["start_date"] == cfg.start_date.isoformat()
            and item["status"] != "archived"
        ):
            item = api.call("GET", f"/teaching-classes/{item['id']}", token=token)
            item = _reconcile_existing_class(api, token, cfg, item)
            print(f"沿用班級「{item['name']}」（{item['status']}）")
            return item
    same_name = [
        item
        for item in classes
        if item["name"] == cfg.class_name and item["status"] != "archived"
    ]
    if same_name:
        # 同名但開始日不同：多半是重跑時日期填錯（或跨午夜）。直接新建會
        # 建出第二個班級與另一整套機器，所以停下來請操作者填回既有日期。
        dates = sorted({item["start_date"] for item in same_name})
        raise ScriptError(
            f"已有未封存的同名班級「{cfg.class_name}」（開始日：{', '.join(dates)}），"
            f"但與本次 START_DATE {cfg.start_date.isoformat()} 不同。"
            "重跑請填回既有班級的開始日；若要另開同名班級，請先封存舊班級"
            "或改用不同名稱。"
        )
    created = api.call(
        "POST",
        "/teaching-classes",
        token=token,
        body={
            "name": cfg.class_name,
            "term": cfg.class_term,
            "start_date": cfg.start_date.isoformat(),
            "end_date": cfg.end_date.isoformat(),
            # 後端 ClassCreate 的每週時段是必填的 slots，頂層的
            # weekday/start_time/end_time 已不再被讀取
            "slots": [
                {
                    "weekday": cfg.weekday,
                    "start_time": "00:00:00",
                    "end_time": "23:59:00",
                }
            ],
            "timezone": TIMEZONE,
            "boot_lead_minutes": 0,
            "shutdown_grace_minutes": 0,
        },
    )
    print(f"已建立班級「{created['name']}」")
    return created


def prepare_and_submit(api: Api, token: str, cfg: Config, item: dict, version_id: str) -> dict:
    """planning 狀態：綁環境、加學生、開老師機器、預檢容量、送出建機。"""
    class_path = f"/teaching-classes/{item['id']}"
    if item.get("course_version_id") != version_id:
        api.call("PUT", f"{class_path}/course", token=token, body={"course_version_id": version_id})
        print("班級已綁定課程環境")

    result = api.call(
        "POST", f"{class_path}/students", token=token, body={"emails": cfg.student_emails}
    )
    # 後端以 HTTP 200 把無法加入的學生分桶回來：只看 not_found／invalid_role
    # 會把停用、刪除、待審等 unavailable 的學生無聲漏掉就送出建機。
    refusals: list[str] = []
    # 只有帳號不存在時重跑 seed-accounts.py 才找得到人；停用、刪除、待審、
    # 被退回或角色不符的帳號重跑 seed 解決不了，要到使用者管理處理。
    # 信箱格式錯誤的值來自 STUDENT_EMAIL_PATTERN，不是既有帳號，
    # 使用者管理裡沒有帳號可處理，要改的是環境變數的格式。
    need_seed = False
    need_user_management = False
    need_email_pattern = False
    if result.get("not_found"):
        refusals.append(f"找不到 {result['not_found'][:5]}…")
        need_seed = True
    if result.get("invalid_role"):
        refusals.append(f"角色不符 {result['invalid_role'][:5]}…")
        need_user_management = True
    if result.get("invalid_email"):
        refusals.append(f"信箱格式錯誤 {result['invalid_email'][:5]}…")
        need_email_pattern = True
    if result.get("unavailable"):
        refusals.append(
            "無法加入 "
            + "、".join(
                f"{entry.get('email')}（{entry.get('reason')}）"
                for entry in result["unavailable"][:5]
            )
            + "…"
        )
        need_user_management = True
    if refusals:
        hints = []
        if need_seed:
            hints.append("找不到的帳號請先執行 seed-accounts.py")
        if need_user_management:
            hints.append("停用、待審或角色不符的帳號請到使用者管理處理")
        if need_email_pattern:
            hints.append("信箱格式錯誤請檢查 STUDENT_EMAIL_PATTERN")
        raise ScriptError(
            "有學生無法加入班級：" + "；".join(refusals) + "（" + "；".join(hints) + "）"
        )
    member_count = (result.get("class") or {}).get("member_count")
    if member_count != len(cfg.student_emails):
        raise ScriptError(
            f"學生人數對不上：本次輸入 {len(cfg.student_emails)} 位，"
            f"班上共 {member_count} 位，請檢查名單後再重跑。"
        )
    print(f"學生：本次加入 {result['added']} 位，班上共 {member_count} 位")

    try:
        api.call(
            "PUT", f"{class_path}/instructor-machine", token=token, body={"enabled": True}
        )
    except ApiError as exc:
        if exc.status in (404, 405) and exc.detail in ("Not Found", "Method Not Allowed"):
            raise ScriptError(
                "後端還沒有 instructor-machine 端點，請先部署班級擁有者機器的後端修改"
            ) from None
        raise
    print("已開啟導師機器")

    capacity = api.call("GET", f"{class_path}/capacity-preview", token=token)
    if not capacity.get("ready"):
        raise ScriptError("容量預檢未通過：" + "；".join(capacity.get("issues") or ["原因不明"]))
    print(
        f"容量預檢通過：{capacity.get('machine_count')} 台、"
        f"{capacity.get('cpu_cores')} 核、{capacity.get('memory_mb')} MB、"
        f"{capacity.get('disk_gb')} GB、IP 剩 {capacity.get('available_ips')} 個"
    )
    item = api.call("POST", f"{class_path}/provision", token=token)
    print(f"已送出建機，班級狀態：{item['status']}")
    return item


def _provision_jobs_in_flight(item: dict) -> bool:
    """還有建機工作在進行：單台失敗會先讓 failed_count 增加、班級先變成
    partial_failed，但其餘機器還在建，不能把這種狀態當成終點。"""
    return any(
        isinstance(job, dict) and job.get("status") in ("approved", "pending", "running")
        for job in item.get("provision_jobs") or []
    )


def wait_until_provisioned(api: Api, token: str, cfg: Config, class_id: str) -> dict:
    deadline = datetime.now() + cfg.provision_timeout
    last = None
    while True:
        try:
            item = api.call("POST", f"/teaching-classes/{class_id}/reconcile", token=token)
        except (ApiError, ScriptError) as exc:
            # reconcile 同步套用拓撲、backend 重啟等暫時性錯誤不能一次就
            # 中斷 90 分鐘的等待：5xx 與連線中斷在 deadline 前持續重試。
            if not _is_transient_error(exc):
                raise
            if datetime.now() >= deadline:
                raise ScriptError(
                    f"等待建機逾時（{cfg.provision_timeout}），請到班級頁查看進度後重跑"
                ) from None
            print(f"建機狀態暫時無法取得（{exc}），{POLL_SECONDS} 秒後重試")
            time.sleep(POLL_SECONDS)
            continue
        progress = (item["status"], item["ready_machines"], item["total_machines"])
        if progress != last:
            print(f"建機進度：{item['ready_machines']}/{item['total_machines']}（{item['status']}）")
            last = progress
        if item["status"] == "active":
            return item
        if item["status"] == "partial_failed" and not _provision_jobs_in_flight(item):
            return item
        if datetime.now() >= deadline:
            raise ScriptError(f"等待建機逾時（{cfg.provision_timeout}），請到班級頁查看進度後重跑")
        time.sleep(POLL_SECONDS)


# ─── 整組開機檢查 ─────────────────────────────────────────────────────────────


def class_vmids(item: dict) -> list[int]:
    members = list(item.get("students") or [])
    if item.get("instructor_machine"):
        members.append(item["instructor_machine"])
    return [
        machine["vmid"]
        for member in members
        for machine in member.get("machines") or []
        if machine.get("vmid")
    ]


def in_class_window(cfg: Config, now: datetime) -> bool:
    today = now.date()
    return cfg.start_date <= today <= cfg.end_date and today.weekday() == cfg.weekday


def running_vmids(api: Api, token: str, class_id: str) -> set[int]:
    usage = api.call("GET", f"/teaching-classes/{class_id}/resource-usage", token=token)
    return {row["vmid"] for row in usage["items"] if row["status"] == "running"}


def verify_power(api: Api, token: str, cfg: Config, item: dict) -> bool:
    """以導師身分確認整組開機；排程器逾時沒開的，每 10 台一批補開。"""
    vmids = class_vmids(item)
    if not in_class_window(cfg, datetime.now(ZoneInfo(TIMEZONE))):
        print("目前不在上課時段，略過開機檢查（下一個上課日排程器會自動開機）")
        return True

    def wait_for_boot(limit: timedelta) -> set[int]:
        deadline = datetime.now() + limit
        running: set[int] = set()
        while True:
            try:
                running = running_vmids(api, token, item["id"]) & set(vmids)
            except (ApiError, ScriptError) as exc:
                if not _is_transient_error(exc):
                    raise
                if datetime.now() >= deadline:
                    return running
                print(f"開機狀態暫時無法取得（{exc}），{POLL_SECONDS} 秒後重試")
                time.sleep(POLL_SECONDS)
                continue
            print(f"開機進度：{len(running)}/{len(vmids)}")
            if len(running) == len(vmids) or datetime.now() >= deadline:
                return running
            time.sleep(POLL_SECONDS)

    running = wait_for_boot(cfg.boot_timeout)
    stopped = [vmid for vmid in vmids if vmid not in running]
    if stopped:
        print(f"排程器逾時仍有 {len(stopped)} 台未開機，以導師身分分批補開")
        for index in range(0, len(stopped), POWER_CHUNK_SIZE):
            chunk = stopped[index : index + POWER_CHUNK_SIZE]
            result = api.call(
                "POST", "/resources/batch", token=token, body={"vmids": chunk, "action": "start"}
            )
            for row in result["results"]:
                if not row["success"]:
                    print(f"  vmid {row['vmid']} 開機失敗：{row['message']}")
        running = wait_for_boot(timedelta(minutes=5))
    missing = sorted(set(vmids) - running)
    if missing:
        print(f"仍未開機：{missing}")
    return not missing


# ─── 主流程 ───────────────────────────────────────────────────────────────────


def print_plan(cfg: Config, image: str) -> None:
    disk_gb = cfg.lxc_disk_gb
    sessions = []
    current = cfg.start_date
    while current <= cfg.end_date:
        sessions.append(current.isoformat())
        current += timedelta(days=7)
    machines = (len(cfg.student_emails) + 1) * len(NODE_KEYS)
    print("─" * 60)
    print(f"班級：{cfg.class_name}（{cfg.class_term}）")
    print(f"期間：{cfg.start_date} → {cfg.end_date}，每週{'一二三四五六日'[cfg.weekday]} 00:00–23:59 自動開機")
    print(f"自動開機日（{len(sessions)} 次）：{', '.join(sessions)}")
    print(f"到期：{cfg.end_date} 23:59 自動封存並刪除機器")
    print(f"導師：{cfg.teacher_email}")
    print(f"學生：{cfg.student_emails[0]} ～ {cfg.student_emails[-1]}（{len(cfg.student_emails)} 位）")
    print(f"機器：每人 2 台互通 LXC（映像 {image}，{cfg.lxc_cpu} 核 / {cfg.lxc_memory_mb} MB / {disk_gb} GB）")
    print(f"合計：{machines} 台、{machines * cfg.lxc_cpu} 核、{machines * cfg.lxc_memory_mb} MB、{machines * disk_gb} GB")
    print("─" * 60)


def run(cfg: Config) -> int:
    api = Api(cfg.api_url)
    admin_token = resolve_token(
        api,
        email=cfg.admin_email,
        password=cfg.admin_password,
        totp_secret=cfg.admin_totp_secret,
        preset=cfg.admin_token,
        preset_env_name="SKYLAB_ADMIN_TOKEN",
    )
    image = resolve_lxc_image(api, admin_token, cfg.lxc_image)
    print_plan(cfg, image)
    if cfg.dry_run:
        print("dry-run：不建立任何東西")
        return 0

    teacher_token = resolve_token(
        api,
        email=cfg.teacher_email,
        password=cfg.teacher_password,
        preset=cfg.teacher_token,
        preset_env_name="TEACHER_TOKEN",
    )
    version_id = ensure_environment(api, teacher_token, cfg, environment_body(cfg, image))
    item = ensure_class(api, teacher_token, cfg)

    if item["status"] == "planning":
        item = prepare_and_submit(api, teacher_token, cfg, item, version_id)
    if item["status"] == "partial_failed":
        # 重跑要真的重試失敗的機器：不呼叫 retry-failed 的話，後面只會
        # reconcile 一次就回到 partial_failed，永遠卡在同一批失敗。重試成功
        # 後班級會回到 pending_review，下面的核准流程接著走。
        try:
            item = api.call(
                "POST",
                f"/teaching-classes/{item['id']}/retry-failed",
                token=teacher_token,
            )
        except ApiError as exc:
            if exc.status != 400:
                raise
            # 工作還在建等暫時性拒絕：先繼續等待，結束後仍是 partial_failed
            # 時最後會回報失敗，不會假裝成功。
            print(f"重試失敗的機器暫時無法執行（{exc.detail}），改為繼續等待建機狀態")
        else:
            print(f"已重試失敗的機器，班級狀態：{item['status']}")
    if item["status"] == "pending_review":
        api.call(
            "POST",
            f"/batch-provision/class/{item['id']}/review",
            token=admin_token,
            body={"decision": "approved", "review_comment": "class-event CI"},
        )
        print("管理員已核准建機")

    item = wait_until_provisioned(api, teacher_token, cfg, item["id"])
    item = api.call("GET", f"/teaching-classes/{item['id']}", token=teacher_token)
    powered = verify_power(api, teacher_token, cfg, item)

    print("─" * 60)
    print(f"班級 id：{item['id']}（狀態 {item['status']}）")
    print(f"機器：{item['ready_machines']}/{item['total_machines']} 台建好")
    if item["status"] == "partial_failed":
        print("部分機器建立失敗：到班級頁按「重試失敗」，或修正後重跑這個 workflow")
        return 1
    return 0 if powered else 1


def main() -> int:
    try:
        return run(load_config())
    except ScriptError as exc:
        print(f"失敗：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
