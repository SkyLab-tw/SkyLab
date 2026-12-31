/**
 * specChangeRequests.test.js
 * 驗證規格調整申請 service 的 URL／method，以及前端共用的狀態判斷 helper。
 */

import { beforeAll, beforeEach, describe, expect, test, vi } from "vitest";
import i18n from "../i18n";
import {
  SpecChangeRequestsService,
  canApplySpecRequest,
  canCancelSpecRequest,
  gpuApplyConfirmMessage,
  gpuListLabel,
  gpuMoveTargetNode,
  isDirectSpecRequest,
  isOpenSpecRequest,
  specRequestChangeLabel,
  specRequestDisplayStatus,
} from "./specChangeRequests";

// en／ja 語系檔改為用到才載入；顯卡文字三語都要有譯文
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

/* 真正的 personal 命名空間翻譯（顯卡申請的斷言用實際文字） */
const personalT = (lng = "zh-TW") => i18n.getFixedT(lng, "personal");

function fakeStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
  };
}

const jsonRes = (status, body = {}) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

/* 假的 t()：把 key 與參數攤成可比對的字串 */
const fakeT = (key, params) =>
  params ? `${key}(${Object.entries(params).map(([k, v]) => `${k}=${v}`).join(",")})` : key;

let fetchMock;

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

describe("SpecChangeRequestsService", () => {
  test("listMy 總數在一頁內時只打一次，limit 用後端上限 200", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonRes(200, { data: [{ id: "s0" }, { id: "s1" }], count: 2 }),
    );

    const res = await SpecChangeRequestsService.listMy();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/spec-change-requests/my");
    const params = new URL(url, "http://x").searchParams;
    expect(params.get("limit")).toBe("200");
    expect(params.get("skip")).toBeNull();
    expect(init.method ?? "GET").toBe("GET");
    expect(res.data.map((row) => row.id)).toEqual(["s0", "s1"]);
    expect(res.count).toBe(2);
  });

  test("listMy 預設抓全部：超過一頁時用 skip 分頁補齊，較舊的申請不會漏掉", async () => {
    const rows = (from, n) => Array.from({ length: n }, (_, i) => ({ id: `s${from + i}` }));
    fetchMock
      .mockResolvedValueOnce(jsonRes(200, { data: rows(0, 200), count: 230 }))
      .mockResolvedValueOnce(jsonRes(200, { data: rows(200, 30), count: 230 }));

    const res = await SpecChangeRequestsService.listMy();

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const firstParams = new URL(fetchMock.mock.calls[0][0], "http://x").searchParams;
    expect(fetchMock.mock.calls[0][0]).toContain("/api/v1/spec-change-requests/my");
    expect(firstParams.get("limit")).toBe("200");
    expect(firstParams.get("skip")).toBeNull();
    const secondParams = new URL(fetchMock.mock.calls[1][0], "http://x").searchParams;
    expect(secondParams.get("limit")).toBe("200");
    expect(secondParams.get("skip")).toBe("200");
    expect(res.data).toHaveLength(230);
    expect(res.data[229].id).toBe("s229");
    expect(res.count).toBe(230);
  });

  test("listMy 的取消會傳到每一頁的請求", async () => {
    const rows = (from, n) => Array.from({ length: n }, (_, i) => ({ id: `s${from + i}` }));
    const controller = new AbortController();
    controller.abort();
    /* fetchWithTimeout 會把上游 signal 橋接到自己的 controller：呼叫當下若已取消，送進 fetch 的 signal 就已是 aborted */
    fetchMock
      .mockImplementationOnce(async () => jsonRes(200, { data: rows(0, 200), count: 230 }))
      .mockImplementationOnce(async () => jsonRes(200, { data: rows(200, 30), count: 230 }));

    await SpecChangeRequestsService.listMy({ signal: controller.signal });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[0][1].signal.aborted).toBe(true);
    expect(fetchMock.mock.calls[1][1].signal.aborted).toBe(true);
  });

  test("listMy 呼叫端帶較小 limit 時只打一次且照送", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { data: [], count: 0 }));

    await SpecChangeRequestsService.listMy({ limit: 5 });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const params = new URL(fetchMock.mock.calls[0][0], "http://x").searchParams;
    expect(params.get("limit")).toBe("5");
    expect(params.get("skip")).toBeNull();
  });

  test("apply 以 POST 打 /{id}/apply（202 背景任務）", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonRes(202, { message: "ok", task_id: "spec-apply-abc", request: {} }),
    );

    const res = await SpecChangeRequestsService.apply("abc");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/spec-change-requests/abc/apply");
    expect(init.method).toBe("POST");
    expect(res.task_id).toBe("spec-apply-abc");
  });

  test("review 以 POST 打 /{id}/review，核准者的時區照送", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { status: "approved" }));

    await SpecChangeRequestsService.review("abc", {
      status: "approved", review_comment: null, timezone: "Asia/Taipei",
    });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/spec-change-requests/abc/review");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ status: "approved", review_comment: null, timezone: "Asia/Taipei" });
  });

  test("create 延期申請沒帶時區時補上瀏覽器的時區", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(201, { id: "s1" }));

    await SpecChangeRequestsService.create({
      vmid: 105, change_type: "expiry",
      requested_expiry_date: "2099-01-02", reason: "課程還在進行中，需要延長",
    });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/spec-change-requests/");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({
      vmid: 105, change_type: "expiry",
      requested_expiry_date: "2099-01-02", reason: "課程還在進行中，需要延長",
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    });
  });

  test("create 延期申請已帶時區時照送，不覆蓋呼叫端的值", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(201, { id: "s1" }));

    await SpecChangeRequestsService.create({
      vmid: 105, change_type: "expiry", requested_no_expiry: true,
      reason: "研究室長期服務，不再設到期日", timezone: "Asia/Tokyo",
    });

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body).timezone).toBe("Asia/Tokyo");
  });

  test("create 非延期申請不補時區", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(201, { id: "s1" }));

    await SpecChangeRequestsService.create({
      vmid: 105, change_type: "combined", reason: "需要更多資源來跑實驗", requested_cpu: 4,
    });

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body)).not.toHaveProperty("timezone");
  });

  test("cancel 以 POST 打 /{id}/cancel", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { status: "cancelled" }));

    await SpecChangeRequestsService.cancel("abc");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/spec-change-requests/abc/cancel");
    expect(init.method).toBe("POST");
  });

  test("listAll 只帶有值的篩選", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { data: [], count: 0 }));

    await SpecChangeRequestsService.listAll({ status: "pending" });

    const [url] = fetchMock.mock.calls[0];
    expect(url).toContain("status=pending");
    expect(url).not.toContain("vmid=");
  });

  test("listAll 的 limit 超過後端上限 200 時用 skip 分頁補齊", async () => {
    const rows = (from, n) => Array.from({ length: n }, (_, i) => ({ id: `s${from + i}` }));
    fetchMock
      .mockResolvedValueOnce(jsonRes(200, { data: rows(0, 200), count: 230 }))
      .mockResolvedValueOnce(jsonRes(200, { data: rows(200, 30), count: 230 }));

    const res = await SpecChangeRequestsService.listAll({ status: "pending", limit: 1000 });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][0]).toContain("skip=200");
    expect(res.data).toHaveLength(230);
  });
});

describe("spec request display helpers", () => {
  const approved = (apply_status) => ({ status: "approved", apply_status });

  test("open = 待審核或已核准未套用完成", () => {
    expect(isOpenSpecRequest({ status: "pending" })).toBe(true);
    expect(isOpenSpecRequest(approved("ready"))).toBe(true);
    expect(isOpenSpecRequest(approved("applying"))).toBe(true);
    expect(isOpenSpecRequest(approved("applied"))).toBe(false);
    expect(isOpenSpecRequest({ status: "rejected" })).toBe(false);
    expect(isOpenSpecRequest({ status: "cancelled" })).toBe(false);
  });

  test("ready / failed 可套用；interrupted 缺少 API flag 時 fail closed", () => {
    expect(canApplySpecRequest(approved("ready"))).toBe(true);
    expect(canApplySpecRequest(approved("failed"))).toBe(true);
    expect(canApplySpecRequest(approved("interrupted"))).toBe(false);
    expect(canApplySpecRequest({ ...approved("interrupted"), can_apply: true })).toBe(true);
    expect(canApplySpecRequest({ ...approved("interrupted"), can_apply: false })).toBe(false);
    expect(canApplySpecRequest(approved("applying"))).toBe(false);
    expect(canApplySpecRequest(approved("applied"))).toBe(false);
    expect(canApplySpecRequest({ status: "pending" })).toBe(false);
  });

  test("撤銷：待審核或還沒開始套用；interrupted 缺 flag 時也 fail closed", () => {
    expect(canCancelSpecRequest({ status: "pending" })).toBe(true);
    expect(canCancelSpecRequest(approved("ready"))).toBe(true);
    expect(canCancelSpecRequest(approved("interrupted"))).toBe(false);
    expect(canCancelSpecRequest({ ...approved("interrupted"), can_cancel: true })).toBe(true);
    expect(canCancelSpecRequest(approved("applying"))).toBe(false);
    expect(canCancelSpecRequest(approved("applied"))).toBe(false);
  });

  test("撤銷：管理員直接調整的申請只有管理員能撤（擁有者只能重新套用）", () => {
    const direct = (apply_status) => ({ ...approved(apply_status), direct: true });
    /* 不是管理員（沒傳第二個參數也當成不是） */
    for (const req of [direct("ready"), direct("failed")]) {
      expect(canCancelSpecRequest(req)).toBe(false);
      expect(canCancelSpecRequest(req, { isAdmin: false })).toBe(false);
      expect(canApplySpecRequest(req)).toBe(true);
    }
    expect(canCancelSpecRequest(direct("interrupted"), { isAdmin: true })).toBe(false);
    const interruptedDirect = { ...direct("interrupted"), can_apply: true, can_cancel: true };
    expect(canApplySpecRequest(interruptedDirect)).toBe(true);
    expect(canCancelSpecRequest(interruptedDirect)).toBe(false);
    expect(canCancelSpecRequest(interruptedDirect, { isAdmin: true })).toBe(true);
    /* 管理員：照原本的狀態判斷 */
    expect(canCancelSpecRequest(direct("ready"), { isAdmin: true })).toBe(true);
    expect(canCancelSpecRequest(direct("failed"), { isAdmin: true })).toBe(true);
    expect(canCancelSpecRequest(direct("applying"), { isAdmin: true })).toBe(false);
    expect(canCancelSpecRequest(direct("applied"), { isAdmin: true })).toBe(false);
  });

  test("撤銷：一般申請不分是不是管理員", () => {
    for (const isAdmin of [false, true]) {
      expect(canCancelSpecRequest({ status: "pending", direct: false }, { isAdmin })).toBe(true);
      expect(canCancelSpecRequest({ ...approved("failed"), direct: false }, { isAdmin })).toBe(true);
      expect(canCancelSpecRequest({ ...approved("applying"), direct: false }, { isAdmin })).toBe(false);
    }
    expect(canCancelSpecRequest(null, { isAdmin: true })).toBe(false);
  });

  test("狀態徽章依 apply_status 細分，文案交給 labelKey", () => {
    expect(specRequestDisplayStatus(approved("ready"))).toEqual({
      key: "ready", color: "warning", labelKey: "SpecRequest.statusReady",
    });
    expect(specRequestDisplayStatus(approved("applying")).key).toBe("applying");
    expect(specRequestDisplayStatus(approved("applied")).color).toBe("success");
    expect(specRequestDisplayStatus(approved("failed")).labelKey).toBe("SpecRequest.statusApplyFailed");
    expect(specRequestDisplayStatus({ status: "cancelled" }).color).toBe("muted");
  });

  test("變更摘要只列有申請的項目，記憶體換算成 GB", () => {
    expect(
      specRequestChangeLabel(
        { current_cpu: 2, requested_cpu: 4, current_memory: 2048, requested_memory: 3072 },
        fakeT,
      ),
    ).toBe(
      "SpecRequest.changeCpu(from=2,to=4) / SpecRequest.changeMemory(from=SpecRequest.memUnit(value=2),to=SpecRequest.memUnit(value=3))",
    );
    expect(specRequestChangeLabel({ current_disk: 20, requested_disk: 40 }, fakeT)).toBe(
      "SpecRequest.changeDisk(from=20,to=40)",
    );
    expect(specRequestChangeLabel({}, fakeT)).toBe("—");
  });

  test("延期申請的摘要：延到某一天，或改成無期限", () => {
    expect(
      specRequestChangeLabel(
        { current_expiry_date: "2026-11-01", requested_expiry_date: "2026-12-01" },
        fakeT,
      ),
    ).toBe("SpecRequest.changeExpiry(from=2026-11-01,to=2026-12-01)");
    expect(
      specRequestChangeLabel(
        { current_expiry_date: "2026-11-01", requested_expiry_date: null, requested_no_expiry: true },
        fakeT,
      ),
    ).toBe("SpecRequest.changeExpiry(from=2026-11-01,to=SpecRequest.expiryUnlimited)");
  });
});

describe("顯卡申請的文字", () => {
  /* 形狀照後端 SpecChangeRequestPublic：每張 { mapping_id, mdev_profile, label }，label 已是「型號 · 規格名稱」 */
  const gpuRequest = (overrides = {}) => ({
    change_type: "gpu",
    current_cpu: null,
    requested_cpu: null,
    current_memory: null,
    requested_memory: null,
    current_disk: null,
    requested_disk: null,
    current_expiry_date: null,
    requested_expiry_date: null,
    requested_no_expiry: false,
    current_gpus: [],
    requested_gpus: [{ mapping_id: "gpu0", mdev_profile: null, label: "RTX 4090" }],
    current_node: null,
    target_node: null,
    direct: false,
    reviewer_name: null,
    ...overrides,
  });

  test("specRequestChangeLabel 寫出顯卡變化", () => {
    expect(specRequestChangeLabel(gpuRequest(), personalT())).toBe("顯卡：無 → RTX 4090");
  });

  test("specRequestChangeLabel 需要搬移時接上節點", () => {
    const req = gpuRequest({ current_node: "pve-a", target_node: "pve-b" });
    expect(specRequestChangeLabel(req, personalT())).toBe("顯卡：無 → RTX 4090；搬移到 pve-b");
  });

  test("specRequestChangeLabel 目標就是目前的節點時不寫搬移", () => {
    const req = gpuRequest({ current_node: "pve-a", target_node: "pve-a" });
    expect(specRequestChangeLabel(req, personalT())).toBe("顯卡：無 → RTX 4090");
  });

  test("specRequestChangeLabel 不知道目前節點（駁回、撤銷的回應）但有目標時照樣寫搬移，不寫 null", () => {
    const req = gpuRequest({ current_node: null, target_node: "pve-b" });
    const text = specRequestChangeLabel(req, personalT());
    expect(text).toBe("顯卡：無 → RTX 4090；搬移到 pve-b");
    expect(text).not.toContain("null");
  });

  test("specRequestChangeLabel 拔掉全部顯卡時寫「無」", () => {
    const req = gpuRequest({
      current_gpus: [{ mapping_id: "gpu0", mdev_profile: null, label: "RTX 4090" }],
      requested_gpus: [],
    });
    expect(specRequestChangeLabel(req, personalT())).toBe("顯卡：RTX 4090 → 無");
  });

  test("gpuListLabel 多張以加號相連", () => {
    const gpus = [
      { mapping_id: "gpu0", mdev_profile: null, label: "RTX 4090" },
      { mapping_id: "h200", mdev_profile: "nvidia-4", label: "H200 vGPU · NVIDIA H200-4C" },
    ];
    expect(gpuListLabel(gpus, personalT())).toBe("RTX 4090 + H200 vGPU · NVIDIA H200-4C");
    expect(gpuListLabel([], personalT())).toBe("無");
    expect(gpuListLabel(null, personalT())).toBe("無");
  });

  test("gpuListLabel 某一張沒有 label 時用 mapping id，不留空白", () => {
    const gpus = [
      { mapping_id: "gpu1", mdev_profile: "nvidia-4" },
      { mapping_id: "gpu0", mdev_profile: null, label: "RTX 4090" },
    ];
    expect(gpuListLabel(gpus, personalT())).toBe("gpu1 + RTX 4090");
    const req = { change_type: "gpu", current_gpus: [{ mapping_id: "gpu1" }], requested_gpus: gpus.slice(1) };
    expect(specRequestChangeLabel(req, personalT())).toBe("顯卡：gpu1 → RTX 4090");
  });

  test("gpuMoveTargetNode 只在目標節點和目前不同時回傳目標", () => {
    expect(gpuMoveTargetNode(gpuRequest({ current_node: "pve-a", target_node: "pve-b" }))).toBe("pve-b");
    expect(gpuMoveTargetNode(gpuRequest({ current_node: null, target_node: "pve-b" }))).toBe("pve-b");
    expect(gpuMoveTargetNode(gpuRequest({ current_node: "pve-a", target_node: "pve-a" }))).toBeNull();
    expect(gpuMoveTargetNode(gpuRequest({ current_node: "pve-a", target_node: null }))).toBeNull();
    expect(gpuMoveTargetNode(undefined)).toBeNull();
  });

  test("gpuApplyConfirmMessage：顯卡申請不寫時間，要搬移時說搬到哪；其他類型回 null", () => {
    const t = personalT();
    expect(gpuApplyConfirmMessage(gpuRequest({ current_node: "pve-a", target_node: null }), t))
      .toBe(t("SpecificationsTab.confirmApplyGpuMessage"));
    expect(gpuApplyConfirmMessage(gpuRequest({ current_node: "pve-a", target_node: "pve-a" }), t))
      .toBe(t("SpecificationsTab.confirmApplyGpuMessage"));
    const moving = gpuApplyConfirmMessage(gpuRequest({ current_node: "pve-a", target_node: "pve-b" }), t);
    expect(moving).toBe(t("SpecificationsTab.confirmApplyGpuMoveMessage", { node: "pve-b" }));
    expect(moving).toContain("pve-b");
    /* 不提「約 1～3 分鐘」 */
    expect(moving).not.toContain("1～3");
    expect(gpuApplyConfirmMessage({ change_type: "combined", requested_cpu: 4 }, t)).toBeNull();
    expect(gpuApplyConfirmMessage({ change_type: "expiry" }, t)).toBeNull();
  });

  test("isDirectSpecRequest 只認 direct === true", () => {
    expect(isDirectSpecRequest(gpuRequest({ direct: true }))).toBe(true);
    expect(isDirectSpecRequest(gpuRequest({ direct: false }))).toBe(false);
    expect(isDirectSpecRequest({ status: "pending" })).toBe(false);
    expect(isDirectSpecRequest(null)).toBe(false);
  });

  test("顯卡的文字三語都有譯文", () => {
    /* 缺譯文時 i18next 退回 zh-TW，所以除了不是 key，也要和中文不同 */
    const req = gpuRequest({ current_node: "pve-a", target_node: "pve-b" });
    const zhText = specRequestChangeLabel(req, personalT());
    const zhDirect = personalT()("SpecRequest.directByAdmin");
    for (const lng of ["en", "ja"]) {
      const text = specRequestChangeLabel(req, personalT(lng));
      expect(text, lng).not.toContain("SpecRequest.");
      expect(text, lng).not.toBe(zhText);
      expect(text, lng).toContain("RTX 4090");
      expect(text, lng).toContain("pve-b");
      expect(gpuListLabel([], personalT(lng)), lng).not.toBe("無");
      const direct = personalT(lng)("SpecRequest.directByAdmin");
      expect(direct, lng).not.toContain("SpecRequest.");
      expect(direct, lng).not.toBe(zhDirect);
    }
  });
});
