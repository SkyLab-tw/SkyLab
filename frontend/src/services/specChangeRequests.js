import { apiGet, apiPost } from "./api";
import { fetchAllPages } from "./pagedList";
import { browserTimeZone } from "../utils/timeZone";

/** GET /spec-change-requests/ 的 limit 上限（後端 le=200） */
const SPEC_REQUEST_PAGE_SIZE = 200;

/** 自己的規格調整申請預設一次抓完；fetchAllPages 預設最多 50 頁，故上限為 50 × 200 筆 */
const MY_SPEC_REQUESTS_LIMIT = SPEC_REQUEST_PAGE_SIZE * 50;

/**
 * 規格調整申請流程：
 *   學生送出 → 管理員審核（核准不套用） → 學生按「套用」（202 背景任務：
 *   執行中的 VM 會關機 → 改規格 → 開機；容器線上生效） → applied_at 寫入。
 *
 * 回應中的 apply_status（僅 status=approved 時有值）：
 *   ready | applying | applied | failed | interrupted
 */
export const SpecChangeRequestsService = {
  /**
   * 送出規格變更申請（body: { vmid, change_type, reason, requested_cpu?, requested_memory?,
   * requested_disk?, requested_expiry_date?, requested_no_expiry?, requested_gpus?, timezone? }）。
   * change_type=expiry 時二選一：requested_expiry_date 延到那天，requested_no_expiry 改成無期限。
   * 延期選的日期是申請人當地的那一天：沒帶 timezone 時補上瀏覽器的時區，
   * 後端才不會以 UTC 計（呼叫端已帶時照送，不覆蓋）。
   * change_type=gpu 時只帶 requested_gpus（[{ mapping_id, mdev_profile }]，一般使用者只能一張）。
   */
  create(body) {
    const payload = body?.change_type === "expiry" && !body.timezone
      ? { ...body, timezone: browserTimeZone() }
      : body;
    return apiPost("/api/v1/spec-change-requests/", payload);
  },

  /**
   * 自己的申請（含已核准待套用、已套用、已取消）。後端單次上限 200 筆，預設抓全部：
   * 超過上限時用 skip 分頁補齊，否則比最新 200 筆舊的申請（例如較早送出的待審件）
   * 會被之後累積的申請單擠出列表，看不到也無法套用或撤銷。呼叫端可帶較小的
   * limit／skip 只取部分；signal 與 timeoutMs 會往下傳給每一頁的請求。
   */
  listMy({ signal, timeoutMs, limit = MY_SPEC_REQUESTS_LIMIT, skip = 0 } = {}) {
    return fetchAllPages(
      (page) => {
        const query = new URLSearchParams();
        query.set("limit", String(page.limit));
        if (page.skip) query.set("skip", String(page.skip));
        return apiGet(`/api/v1/spec-change-requests/my?${query.toString()}`, { signal, timeoutMs });
      },
      { limit, skip, pageSize: SPEC_REQUEST_PAGE_SIZE },
    );
  },

  /** 管理員看全部申請（新到舊）；limit 超過後端上限 200 時自動用 skip 分頁補齊。 */
  listAll(params = {}) {
    return fetchAllPages(
      (page) => {
        const query = new URLSearchParams();
        if (params.status) query.set("status", params.status);
        if (params.vmid) query.set("vmid", String(params.vmid));
        query.set("limit", String(page.limit));
        if (page.skip) query.set("skip", String(page.skip));
        return apiGet(`/api/v1/spec-change-requests/?${query.toString()}`);
      },
      { limit: params.limit ?? 100, skip: params.skip ?? 0, pageSize: SPEC_REQUEST_PAGE_SIZE },
    );
  },

  /**
   * 審核（body: { status, review_comment, timezone }）；timezone 是核准者瀏覽器的 IANA 時區，
   * 核准延期時申請的日期以他當地的那一天計，不帶時後端以 UTC 計
   */
  review(requestId, body) {
    return apiPost(`/api/v1/spec-change-requests/${requestId}/review`, body);
  },

  /** 套用已核准的規格（202；回 { message, task_id, request }） */
  apply(requestId) {
    return apiPost(`/api/v1/spec-change-requests/${requestId}/apply`, {});
  },

  /** 撤銷待審核、或已核准但尚未套用的申請 */
  cancel(requestId) {
    return apiPost(`/api/v1/spec-change-requests/${requestId}/cancel`, {});
  },
};

/* ── 顯示用 helper（RequestsPage / SpecificationsTab 共用；文案 key 在 personal 命名空間） ── */

/** 申請是否還在流程中（送出後到套用完成或結案前） */
export function isOpenSpecRequest(req) {
  if (!req) return false;
  if (req.status === "pending") return true;
  return req.status === "approved" && req.apply_status !== "applied";
}

/** 可以按「套用」：有 API flag 時依 flag；舊 ready／failed 可相容，interrupted 缺 flag 時 fail closed */
export function canApplySpecRequest(req) {
  /* interrupted 缺少後端 flag 時狀態不明，不能沿用舊的可重試規則。 */
  if (req?.apply_status === "interrupted" && typeof req?.can_apply !== "boolean") {
    return false;
  }
  if (typeof req?.can_apply === "boolean") return req.can_apply;
  return (
    req?.status === "approved" &&
    ["ready", "failed"].includes(req.apply_status)
  );
}

/**
 * 可以撤銷：待審核，或已核准但還沒開始套用／套用失敗。
 * 管理員直接調整的申請（direct）掛在機器擁有者名下：擁有者可以重新套用，但撤銷只留給管理員
 * （後端對非管理員回 403）。isAdmin 是正在操作的人是不是管理員；沒傳當成不是。
 * 誰可以撤銷只寫在這裡，規格分頁與「我的申請」都呼叫它；interrupted 缺 flag 也 fail closed
 */
export function canCancelSpecRequest(req, { isAdmin = false } = {}) {
  if (!req) return false;
  if (isDirectSpecRequest(req) && !isAdmin) return false;
  if (req.apply_status === "interrupted" && typeof req?.can_cancel !== "boolean") {
    return false;
  }
  /* can_cancel 已含背景任務與 DB 鎖的狀態；direct 的管理員權限仍在前端保留。 */
  if (typeof req?.can_cancel === "boolean") return req.can_cancel;
  if (req.status === "pending") return true;
  return canApplySpecRequest(req);
}

/**
 * 狀態徽章：key + color（success / danger / info / warning / muted）+ labelKey。
 * 呼叫端用 personal 命名空間的 t(labelKey) 取得文字。
 */
export function specRequestDisplayStatus(req) {
  switch (req?.status) {
    case "pending":
      return { key: "pending", color: "info", labelKey: "SpecRequest.statusPending" };
    case "rejected":
      return { key: "rejected", color: "danger", labelKey: "SpecRequest.statusRejected" };
    case "cancelled":
      return { key: "cancelled", color: "muted", labelKey: "SpecRequest.statusCancelled" };
    case "approved":
      switch (req.apply_status) {
        case "applied":
          return { key: "applied", color: "success", labelKey: "SpecRequest.statusApplied" };
        case "applying":
          return { key: "applying", color: "info", labelKey: "SpecRequest.statusApplying" };
        case "failed":
          return { key: "apply_failed", color: "danger", labelKey: "SpecRequest.statusApplyFailed" };
        case "interrupted":
          return { key: "apply_interrupted", color: "danger", labelKey: "SpecRequest.statusApplyInterrupted" };
        default:
          return { key: "ready", color: "warning", labelKey: "SpecRequest.statusReady" };
      }
    default:
      return { key: req?.status ?? "unknown", color: "muted", labelKey: null };
  }
}

function memLabel(mb, t) {
  if (mb == null) return "—";
  const value = mb % 1024 === 0 ? mb / 1024 : (mb / 1024).toFixed(1);
  return t("SpecRequest.memUnit", { value });
}

/** 管理員直接調整產生的申請（理由固定、不經審核） */
export function isDirectSpecRequest(req) {
  return req?.direct === true;
}

/**
 * 一組顯卡寫成一行：沒有顯卡寫「無」，多張以「 + 」相連。
 * 每張的 label 是後端組好的「型號 · 規格名稱」；沒有 label 的那張寫 mapping id
 * （後端查不到型號時也是用 mapping id），不會留下空白。t 為 personal 命名空間的翻譯函式
 */
export function gpuListLabel(gpus, t) {
  if (!gpus?.length) return t("SpecRequest.gpuNone");
  return gpus.map((gpu) => gpu.label || gpu.mapping_id).join(" + ");
}

/**
 * 顯卡申請要把機器搬去的節點；不用搬回 null。
 * current_node 在駁回與撤銷的回應是 null，這時有 target_node 也算要搬
 */
export function gpuMoveTargetNode(req) {
  const target = req?.target_node;
  if (!target || target === req.current_node) return null;
  return target;
}

/**
 * 顯卡申請按「套用」時確認框的內文：可能要搬移、時間差很多，不寫「約 1～3 分鐘」；
 * 要搬移時說搬到哪個節點、磁碟越大搬越久。不是顯卡申請回 null（呼叫端用自己原本的句子）。
 * 規格分頁與「我的申請」共用，兩頁的說法與要不要提搬移（gpuMoveTargetNode）一致；
 * t 為 personal 命名空間的翻譯函式
 */
export function gpuApplyConfirmMessage(req, t) {
  if (req?.change_type !== "gpu") return null;
  const node = gpuMoveTargetNode(req);
  return node
    ? t("SpecificationsTab.confirmApplyGpuMoveMessage", { node })
    : t("SpecificationsTab.confirmApplyGpuMessage");
}

/** 「CPU 2 → 4 核 / 記憶體 2 GB → 4 GB」「顯卡：無 → RTX 4090；搬移到 pve-b」；t 為 personal 命名空間的翻譯函式 */
export function specRequestChangeLabel(req, t) {
  const parts = [];
  if (req?.requested_cpu != null) {
    parts.push(t("SpecRequest.changeCpu", { from: req.current_cpu ?? "—", to: req.requested_cpu }));
  }
  if (req?.requested_memory != null) {
    parts.push(
      t("SpecRequest.changeMemory", {
        from: memLabel(req.current_memory, t),
        to: memLabel(req.requested_memory, t),
      }),
    );
  }
  if (req?.requested_disk != null) {
    parts.push(t("SpecRequest.changeDisk", { from: req.current_disk ?? "—", to: req.requested_disk }));
  }
  if (req?.requested_expiry_date != null || req?.requested_no_expiry) {
    parts.push(
      t("SpecRequest.changeExpiry", {
        from: req.current_expiry_date ?? t("SpecRequest.expiryUnlimited"),
        to: req.requested_no_expiry ? t("SpecRequest.expiryUnlimited") : req.requested_expiry_date,
      }),
    );
  }
  if (req?.change_type === "gpu") {
    const change = t("SpecRequest.changeGpu", {
      from: gpuListLabel(req.current_gpus, t),
      to: gpuListLabel(req.requested_gpus, t),
    });
    const moveTo = gpuMoveTargetNode(req);
    parts.push(moveTo ? change + t("SpecRequest.changeGpuMove", { node: moveTo }) : change);
  }
  return parts.join(" / ") || "—";
}
