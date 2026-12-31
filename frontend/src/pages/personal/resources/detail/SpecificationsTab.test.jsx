// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { resources, specRequests, quotas, toastApi, auth, i18n, confirmFn } = vi.hoisted(() => ({
  /* 帶 value 或 error 的文字把值接在 key 後面，斷言看得到插進去的內容 */
  i18n: {
    t: (key, opts) => {
      if (opts?.value != null) return `${key}:${opts.value}`;
      if (opts?.error != null) return `${key}:${opts.error}`;
      return key;
    },
    i18n: { language: "zh-TW" },
  },
  resources: {
    getSpecs: vi.fn(), get: vi.fn(), updateSpecDirect: vi.fn(),
    getGpus: vi.fn(), getGpuOptions: vi.fn(), setGpus: vi.fn(),
  },
  specRequests: { listMy: vi.fn(), listAll: vi.fn(), create: vi.fn(), apply: vi.fn(), cancel: vi.fn() },
  quotas: { getMyUsage: vi.fn() },
  toastApi: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  auth: { user: { id: "u1", role: "student" } },
  confirmFn: vi.fn(async () => true),
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => i18n }));
vi.mock("../../../../services/resources", () => ({ ResourcesService: resources }));
vi.mock("../../../../services/quotas", () => ({ QuotasService: quotas }));
vi.mock("../../../../services/specChangeRequests", async (original) => ({
  ...await original(),
  SpecChangeRequestsService: specRequests,
}));
vi.mock("../../../../hooks/useToast", () => ({ useToast: () => toastApi }));
vi.mock("../../../../contexts/AuthContext", () => ({ useAuth: () => auth }));
vi.mock("../../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => confirmFn }));

import SpecificationsTab from "./SpecificationsTab";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";
import { SPEC_APPLY_POLL_INTERVAL, specChangeRequestKeys } from "../../../../queries/specChangeRequests";

let host, root;

/* TanStack Query 的通知排在 setTimeout(0)：先等一個 timer tick，再把 microtask 清掉 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function render(client = createTestQueryClient()) {
  await act(async () => root.render(withQueryClient(<SpecificationsTab vmid={300} />, client)));
  await flush();
  await flush();
}

const valueSetter = (el) => Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value").set;

async function slide(id, value) {
  const input = host.querySelector(`#${id}`);
  await act(async () => {
    valueSetter(input).call(input, String(value));
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function typeReason(text) {
  const textarea = host.querySelector("#spec-reason");
  await act(async () => {
    valueSetter(textarea).call(textarea, text);
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function submit() {
  const button = [...host.querySelectorAll("button")].find((b) =>
    /SpecificationsTab\.(submitRequest|applyChanges)/.test(b.textContent));
  await act(async () => button.click());
  await flush();
  await flush();
}

const coresNumberInput = () => host.querySelector('input[type="number"][aria-label="SpecificationsTab.cpuCoresLabel"]');

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  auth.user = { id: "u1", role: "student" };
  resources.get.mockResolvedValue({ vmid: 300, can_request_spec_change: true });
  resources.updateSpecDirect.mockResolvedValue({});
  specRequests.listMy.mockResolvedValue({ data: [] });
  specRequests.listAll.mockResolvedValue({ data: [], count: 0 });
  specRequests.create.mockResolvedValue({ id: "r1", vmid: 300, status: "pending" });
  quotas.getMyUsage.mockResolvedValue(null);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

describe("LXC 沒設核心上限", () => {
  beforeEach(() => {
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: null, memory_mb: 512, disk_gb: 8,
    });
  });

  it("CPU 顯示「不限」，不是 1 核", async () => {
    await render();
    expect(host.textContent).toContain("SpecificationsTab.currentCoresUnlimited");
    expect(host.textContent).not.toContain("SpecificationsTab.currentLabel");
    expect(coresNumberInput().value).toBe("");
    expect(coresNumberInput().getAttribute("placeholder")).toBe("SpecificationsTab.coresUnlimited");
  });

  it("只改記憶體時不送 requested_cpu", async () => {
    await render();
    await slide("spec-memory", 1024);
    await typeReason("需要更多記憶體跑課程作業");
    await submit();
    expect(specRequests.create).toHaveBeenCalledTimes(1);
    const body = specRequests.create.mock.calls[0][0];
    expect(body.requested_cpu).toBeUndefined();
    expect(body.requested_memory).toBe(1024);
  });

  it("什麼都沒動時擋下「規格沒有變更」", async () => {
    await render();
    await typeReason("需要更多記憶體跑課程作業");
    await submit();
    expect(specRequests.create).not.toHaveBeenCalled();
    expect(toastApi.error).toHaveBeenCalledWith("SpecificationsTab.noChanges");
  });

  it("動了 CPU 拉桿就送出核心上限", async () => {
    await render();
    await slide("spec-cores", 2);
    expect(host.textContent).toContain("SpecificationsTab.newCoresCap:2");
    await typeReason("限制核心數避免影響其他人");
    await submit();
    expect(specRequests.create.mock.calls[0][0].requested_cpu).toBe(2);
  });

  it("數字框輸入核心數也會設定上限", async () => {
    await render();
    const input = coresNumberInput();
    await act(async () => {
      valueSetter(input).call(input, "4");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => input.dispatchEvent(new FocusEvent("focusout", { bubbles: true })));
    await typeReason("限制核心數避免影響其他人");
    await submit();
    expect(specRequests.create.mock.calls[0][0].requested_cpu).toBe(4);
  });

  it("管理員只改記憶體時直接套用也不帶 cores", async () => {
    auth.user = { id: "a1", role: "admin" };
    await render();
    await slide("spec-memory", 2048);
    await submit();
    expect(resources.updateSpecDirect).toHaveBeenCalledWith(300, {
      cores: undefined, memory: 2048, requested_disk: undefined,
    });
  });
});

describe("已設核心上限", () => {
  beforeEach(() => {
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: 2, memory_mb: 1024, disk_gb: 8,
    });
  });

  it("沒動 CPU 時不送 requested_cpu", async () => {
    await render();
    expect(host.textContent).toContain("SpecificationsTab.currentLabel:2");
    await slide("spec-memory", 2048);
    await typeReason("需要更多記憶體跑課程作業");
    await submit();
    expect(specRequests.create.mock.calls[0][0].requested_cpu).toBeUndefined();
  });

  it("已有核心上限時動了 CPU 才送出新的 requested_cpu", async () => {
    await render();
    await slide("spec-cores", 4);
    await typeReason("需要更多核心跑課程作業");
    await submit();
    expect(specRequests.create).toHaveBeenCalledTimes(1);
    expect(specRequests.create.mock.calls[0][0].requested_cpu).toBe(4);
  });

  it("CPU 拉回原值等於沒變更", async () => {
    auth.user = { id: "a1", role: "admin" };
    await render();
    await slide("spec-cores", 4);
    await slide("spec-cores", 2);
    await submit();
    expect(resources.updateSpecDirect).not.toHaveBeenCalled();
    expect(toastApi.error).toHaveBeenCalledWith("SpecificationsTab.noChanges");
  });

  it("管理員直接套用後重抓規格，表單回到新的目前值", async () => {
    auth.user = { id: "a1", role: "admin" };
    await render();
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: 2, memory_mb: 2048, disk_gb: 8,
    });
    await slide("spec-memory", 2048);
    await submit();
    expect(resources.updateSpecDirect).toHaveBeenCalledTimes(1);
    expect(resources.getSpecs).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("SpecificationsTab.currentMemoryLabel:2");
  });

  it("管理員直接調整失敗時重抓目前規格", async () => {
    auth.user = { id: "a1", role: "admin" };
    resources.updateSpecDirect.mockRejectedValueOnce(new Error("stale disk"));
    await render();
    await slide("spec-memory", 2048);
    await submit();

    expect(resources.getSpecs).toHaveBeenCalledTimes(2);
  });

  it("管理員磁碟送絕對目標，讓後端用最新磁碟計算增量", async () => {
    auth.user = { id: "a1", role: "admin" };
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: 2, memory_mb: 1024, disk_gb: 100,
    });
    await render();
    await slide("spec-disk", 110);
    await submit();

    expect(resources.updateSpecDirect).toHaveBeenCalledWith(300, {
      cores: undefined, memory: undefined, requested_disk: 110,
    });
  });

  it("申請原因以 code point 計數，astral 字元不能靠 UTF-16 長度通過", async () => {
    await render();
    await slide("spec-memory", 2048);
    await typeReason("😀".repeat(9));
    await submit();
    expect(specRequests.create).not.toHaveBeenCalled();

    await typeReason(`${"😀".repeat(9)}a`);
    await submit();
    expect(specRequests.create).toHaveBeenCalledTimes(1);
  });
});

describe("規格調整申請的進度", () => {
  const applying = {
    id: "r1", vmid: 300, status: "approved", apply_status: "applying",
    change_type: "combined", requested_memory: 2048, created_at: "2026-10-20T00:00:00Z",
  };

  beforeEach(() => {
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: 2, memory_mb: 1024, disk_gb: 8,
    });
  });

  it("送出後重抓我的申請：通知列出現、表單鎖住", async () => {
    await render();
    specRequests.listMy.mockResolvedValue({
      data: [{ id: "r1", vmid: 300, status: "pending", change_type: "combined", created_at: "2026-10-20T00:00:00Z" }],
    });
    await slide("spec-memory", 2048);
    await typeReason("需要更多記憶體跑課程作業");
    await submit();

    expect(specRequests.create).toHaveBeenCalledTimes(1);
    expect(specRequests.listMy).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("SpecificationsTab.noticePending");
    expect(host.querySelector("#spec-reason").disabled).toBe(true);
    /* 送出後剩餘配額會變：重抓一次 */
    expect(quotas.getMyUsage).toHaveBeenCalledTimes(2);
  });

  it("套用中結束後重抓規格，「目前」數字更新、通知列消失", async () => {
    specRequests.listMy.mockResolvedValue({ data: [applying] });
    const client = createTestQueryClient();
    await render(client);
    expect(host.textContent).toContain("SpecificationsTab.noticeApplying");
    expect(host.textContent).toContain("SpecificationsTab.currentMemoryLabel:1");

    specRequests.listMy.mockResolvedValue({ data: [{ ...applying, apply_status: "applied" }] });
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: 2, memory_mb: 2048, disk_gb: 8,
    });
    /* 模擬 5 秒一輪的進度輪詢 */
    await act(async () => { await client.refetchQueries({ queryKey: specChangeRequestKeys.mine }); });
    await flush();
    await flush();

    expect(resources.getSpecs).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain("SpecificationsTab.noticeApplying");
    expect(host.textContent).toContain("SpecificationsTab.currentMemoryLabel:2");
  });

  it("撤銷後就地換成已結案的申請，不必重抓清單", async () => {
    const pending = { id: "r2", vmid: 300, status: "pending", change_type: "combined", created_at: "2026-10-20T00:00:00Z" };
    specRequests.listMy.mockResolvedValue({ data: [pending] });
    specRequests.cancel.mockResolvedValue({ ...pending, status: "cancelled" });
    await render();
    expect(host.textContent).toContain("SpecificationsTab.noticePending");

    const cancelButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("SpecificationsTab.cancelRequest"));
    await act(async () => cancelButton.click());
    await flush();

    /* 一般使用者撤銷自己的申請：確認框的說明照舊 */
    expect(confirmFn.mock.calls[0][0].message).toBe("SpecificationsTab.confirmCancelMessage");
    expect(specRequests.cancel).toHaveBeenCalledWith("r2");
    expect(specRequests.listMy).toHaveBeenCalledTimes(1);
    expect(host.textContent).not.toContain("SpecificationsTab.noticePending");
  });
});

describe("顯卡", () => {
  const vmSpecs = { vmid: 300, resource_type: "qemu", cpu_cores: 2, memory_mb: 2048, disk_gb: 32 };
  /** 一張顯卡調整（預設是管理員直接調整、套用中），欄位照後端的 SpecChangeRequestPublic */
  const gpuRequest = (over) => ({
    id: "g1", vmid: 300, change_type: "gpu", status: "approved", apply_status: "applying",
    reason: "Direct GPU change by admin", direct: true, reviewer_name: "Admin A",
    current_gpus: [], requested_gpus: [{ mapping_id: "rtx4090", mdev_profile: null, label: "RTX 4090" }],
    current_node: "pve-a", target_node: null, apply_error: null,
    created_at: "2026-12-17T00:00:00Z",
    ...over,
  });
  const gpuCard = () => host.querySelector('[data-guide="resource-spec-gpu"]');
  const buttonByText = (text) => [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));

  beforeEach(() => {
    resources.getSpecs.mockResolvedValue(vmSpecs);
    resources.getGpus.mockResolvedValue({ data: [], node: "pve-a", adjustable: true, locked_reason: null });
    resources.getGpuOptions.mockResolvedValue({ data: [], current_node: "pve-a" });
  });

  it("LXC 不顯示顯卡卡片", async () => {
    resources.getSpecs.mockResolvedValue({ vmid: 300, resource_type: "lxc", cpu_cores: 2, memory_mb: 1024, disk_gb: 8 });
    await render();
    expect(host.querySelector("#spec-cores")).not.toBeNull();
    expect(gpuCard()).toBeNull();
    expect(resources.getGpus).not.toHaveBeenCalled();
  });

  it("VM 的顯卡卡片放在 CPU／記憶體／磁碟卡片下面；一般使用者不查全部申請", async () => {
    await render();
    const card = gpuCard();
    expect(card).not.toBeNull();
    const cores = host.querySelector("#spec-cores");
    expect(cores.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(resources.getGpus).toHaveBeenCalledWith(300);
    expect(specRequests.listAll).not.toHaveBeenCalled();
  });

  it("管理員有套用中的顯卡調整時 CPU 表單鎖住", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({ data: [gpuRequest()], count: 1 });
    await render();
    expect(specRequests.listAll).toHaveBeenCalledWith({ vmid: 300 });
    expect(specRequests.listMy).not.toHaveBeenCalled();
    expect(host.querySelector("#spec-cores").disabled).toBe(true);
    expect(host.querySelector("#spec-memory").disabled).toBe(true);
    expect(buttonByText("SpecificationsTab.applyChanges").disabled).toBe(true);
    expect(host.textContent).toContain("SpecificationsTab.noticeApplying");
    expect(host.textContent).toContain("SpecRequest.directByAdmin");
  });

  it("管理員沒有進行中的申請時 CPU 表單照常可用", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({ data: [gpuRequest({ apply_status: "applied" })], count: 1 });
    await render();
    expect(host.querySelector("#spec-cores").disabled).toBe(false);
    expect(buttonByText("SpecificationsTab.applyChanges").disabled).toBe(false);
    expect(host.textContent).not.toContain("SpecificationsTab.noticeTitle");
    expect(host.textContent).toContain("SpecificationsTab.descAdmin");
    expect(host.textContent).not.toContain("SpecificationsTab.adminLockedDesc");
  });

  it("管理員的表單被進行中的申請鎖住時，說明改成暫時不能直接調整", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({ data: [gpuRequest()], count: 1 });
    await render();
    expect(host.textContent).toContain("SpecificationsTab.adminLockedDesc");
    expect(host.textContent).not.toContain("SpecificationsTab.descAdmin");
    expect(host.textContent).not.toContain("SpecificationsTab.descLocked");
  });

  it("管理員看到待審核的申請時提示到申請審核頁處理", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({
      data: [gpuRequest({ direct: false, status: "pending", apply_status: null, reason: "深度學習課程要用顯卡" })],
      count: 1,
    });
    await render();
    expect(host.textContent).toContain("SpecificationsTab.adminNoticePending");
    expect(host.textContent).not.toContain("SpecificationsTab.noticePending");
  });

  it("管理員撤銷別人的申請時，確認框說明撤銷的是申請人的申請", async () => {
    auth.user = { id: "a1", role: "admin" };
    const pending = gpuRequest({ direct: false, status: "pending", apply_status: null, reason: "深度學習課程要用顯卡" });
    specRequests.listAll.mockResolvedValue({ data: [pending], count: 1 });
    confirmFn.mockResolvedValueOnce(false);
    await render();
    await act(async () => buttonByText("SpecificationsTab.cancelRequest").click());
    await flush();
    expect(confirmFn.mock.calls[0][0].message).toBe("SpecificationsTab.adminConfirmCancelMessage");
    expect(specRequests.cancel).not.toHaveBeenCalled();
  });

  it("管理員撤銷直接調整時，確認框說明撤銷的是直接調整", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({ data: [gpuRequest({ apply_status: "failed", apply_error: "boom" })], count: 1 });
    confirmFn.mockResolvedValueOnce(false);
    await render();
    await act(async () => buttonByText("SpecificationsTab.cancelRequest").click());
    await flush();
    expect(confirmFn.mock.calls[0][0].message).toBe("SpecificationsTab.adminConfirmCancelDirectMessage");
  });

  it("擁有者看不到直接調整的撤銷鈕，重新套用照舊", async () => {
    specRequests.listMy.mockResolvedValue({ data: [gpuRequest({ apply_status: "failed", apply_error: "boom" })] });
    await render();
    expect(host.textContent).toContain("SpecRequest.directByAdmin");
    expect(buttonByText("SpecificationsTab.reapply")).toBeTruthy();
    expect(buttonByText("SpecificationsTab.cancelRequest")).toBeUndefined();
  });

  it("擁有者自己的顯卡申請照舊可以撤銷", async () => {
    specRequests.listMy.mockResolvedValue({
      data: [gpuRequest({ direct: false, status: "pending", apply_status: null, reason: "深度學習課程要用顯卡" })],
    });
    await render();
    expect(buttonByText("SpecificationsTab.cancelRequest")).toBeTruthy();
  });

  it("interrupted 但後端 DB 鎖仍有效時不顯示會被 409 拒絕的動作", async () => {
    specRequests.listMy.mockResolvedValue({
      data: [gpuRequest({
        direct: false,
        apply_status: "interrupted",
        can_apply: false,
        can_cancel: false,
        reason: "深度學習課程要用顯卡",
      })],
    });
    await render();

    /* 鎖定期內沒有可按的按鈕：說明要說在等保護期結束，不要寫「請重新套用」 */
    expect(host.textContent).toContain("SpecificationsTab.noticeInterruptedWaiting");
    expect(buttonByText("SpecificationsTab.reapply")).toBeUndefined();
    expect(buttonByText("SpecificationsTab.cancelRequest")).toBeUndefined();
  });

  it("快取中有申請但重抓失敗時停用 apply／cancel", async () => {
    auth.user = { id: "a1", role: "admin" };
    const ready = gpuRequest({
      direct: false,
      apply_status: "ready",
      can_apply: true,
      can_cancel: true,
      reason: "深度學習課程要用顯卡",
    });
    specRequests.listAll.mockResolvedValue({ data: [ready], count: 1 });
    const client = createTestQueryClient();
    await render(client);
    expect(buttonByText("SpecificationsTab.applyNewSpec")).toBeTruthy();
    expect(buttonByText("SpecificationsTab.cancelRequest")).toBeTruthy();

    specRequests.listAll.mockRejectedValueOnce(new Error("refresh failed"));
    await act(async () => {
      await client.refetchQueries({ queryKey: specChangeRequestKeys.all });
    });
    await flush();
    await flush();

    const reapply = buttonByText("SpecificationsTab.applyNewSpec");
    const cancel = buttonByText("SpecificationsTab.cancelRequest");
    expect(reapply.disabled).toBe(true);
    expect(cancel.disabled).toBe(true);
    await act(async () => {
      reapply.click();
      cancel.click();
    });
    expect(specRequests.apply).not.toHaveBeenCalled();
    expect(specRequests.cancel).not.toHaveBeenCalled();
  });

  it("擁有者看得到管理員的直接調整", async () => {
    specRequests.listMy.mockResolvedValue({ data: [gpuRequest()] });
    await render();
    expect(host.textContent).toContain("SpecRequest.directByAdmin");
    expect(host.textContent).toContain("SpecificationsTab.noticeApplying");
    /* 直接調整的 reason 是後端固定的英文句子，不是人寫的原因 */
    expect(host.textContent).not.toContain("Direct GPU change by admin");
    expect(host.querySelector("#spec-cores").disabled).toBe(true);
  });

  it("一般申請不標「管理員直接調整」", async () => {
    specRequests.listMy.mockResolvedValue({
      data: [gpuRequest({ direct: false, status: "pending", apply_status: null, reason: "深度學習課程要用顯卡" })],
    });
    await render();
    expect(host.textContent).toContain("SpecificationsTab.noticePending");
    expect(host.textContent).not.toContain("SpecRequest.directByAdmin");
  });

  it("管理員的直接調整失敗後可以重試", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({ data: [gpuRequest({ apply_status: "failed", apply_error: "boom" })], count: 1 });
    specRequests.apply.mockResolvedValue({ request: gpuRequest() });
    await render();
    expect(host.textContent).toContain("boom");
    const retry = buttonByText("SpecificationsTab.reapply");
    expect(retry).toBeTruthy();
    expect(buttonByText("SpecificationsTab.cancelRequest")).toBeTruthy();

    specRequests.listAll.mockResolvedValue({ data: [gpuRequest()], count: 1 });
    await act(async () => retry.click());
    await flush();
    await flush();
    expect(specRequests.apply).toHaveBeenCalledWith("g1");
    /* 管理員看的是這台的全部申請：重抓那份，通知列換成套用中 */
    expect(specRequests.listAll).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("SpecificationsTab.noticeApplying");
    expect(host.textContent).not.toContain("boom");
  });

  it("管理員撤銷後重抓這台的申請", async () => {
    auth.user = { id: "a1", role: "admin" };
    const ready = gpuRequest({ direct: false, apply_status: "ready", reason: "深度學習課程要用顯卡" });
    specRequests.listAll.mockResolvedValue({ data: [ready], count: 1 });
    specRequests.cancel.mockResolvedValue({ ...ready, status: "cancelled" });
    await render();
    specRequests.listAll.mockResolvedValue({ data: [{ ...ready, status: "cancelled" }], count: 1 });
    await act(async () => buttonByText("SpecificationsTab.cancelRequest").click());
    await flush();
    await flush();
    expect(specRequests.cancel).toHaveBeenCalledWith("g1");
    expect(specRequests.listAll).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain("SpecificationsTab.noticeTitle");
  });

  it("套用完成後重新讀取顯卡清單", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({ data: [gpuRequest()], count: 1 });
    resources.get.mockResolvedValue({ vmid: 300, node: "pve-a", can_request_spec_change: true });
    const client = createTestQueryClient();
    await render(client);
    await flush();
    expect(resources.getGpus).toHaveBeenCalledTimes(1);
    const detailCalls = resources.get.mock.calls.length;

    /* 模擬 5 秒一輪的進度輪詢：套用完成，機器搬到 pve-b */
    specRequests.listAll.mockResolvedValue({ data: [gpuRequest({ apply_status: "applied" })], count: 1 });
    resources.get.mockResolvedValue({ vmid: 300, node: "pve-b", can_request_spec_change: true });
    await act(async () => { await client.refetchQueries({ queryKey: specChangeRequestKeys.all }); });
    await flush();
    await flush();

    expect(resources.getGpus).toHaveBeenCalledTimes(2);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(2);
    /* 詳情（節點、狀態）也重抓 */
    expect(resources.get.mock.calls.length).toBeGreaterThan(detailCalls);
    expect(host.querySelector("#spec-cores").disabled).toBe(false);
  });

  it("套用完成只重抓一次，之後幾輪輪詢不再重抓", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({ data: [gpuRequest()], count: 1 });
    const client = createTestQueryClient();
    await render(client);
    await flush();

    specRequests.listAll.mockResolvedValue({ data: [gpuRequest({ apply_status: "applied" })], count: 1 });
    await act(async () => { await client.refetchQueries({ queryKey: specChangeRequestKeys.all }); });
    await flush();
    await flush();
    expect(resources.getGpus).toHaveBeenCalledTimes(2);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(2);
    expect(resources.getSpecs).toHaveBeenCalledTimes(2);
    const invalidate = vi.spyOn(client, "invalidateQueries");

    /* 之後清單再被讀幾次（切回視窗、別處寫入後重抓）：每輪內容都有點不同（畫面會重繪），
       但狀態沒有再從套用中離開 */
    for (let round = 0; round < 3; round += 1) {
      specRequests.listAll.mockResolvedValue({
        data: [gpuRequest({ apply_status: "applied", reviewed_at: `2026-12-17T00:0${round}:00Z` })],
        count: 1,
      });
      await act(async () => { await client.refetchQueries({ queryKey: specChangeRequestKeys.all }); });
      await flush();
    }
    expect(specRequests.listAll.mock.calls.length).toBeGreaterThanOrEqual(5);
    expect(invalidate).not.toHaveBeenCalled();
    expect(resources.getGpus).toHaveBeenCalledTimes(2);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(2);
    expect(resources.getSpecs).toHaveBeenCalledTimes(2);
  });

  it("一般使用者的顯卡申請套用完成時也重抓顯卡清單與選項", async () => {
    const applyingRequest = gpuRequest({ direct: false, reason: "深度學習課程要用顯卡" });
    specRequests.listMy.mockResolvedValue({ data: [applyingRequest] });
    const client = createTestQueryClient();
    await render(client);
    await flush();
    expect(specRequests.listAll).not.toHaveBeenCalled();
    expect(resources.getGpus).toHaveBeenCalledTimes(1);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(1);

    /* 模擬「我的申請」5 秒一輪的進度輪詢 */
    specRequests.listMy.mockResolvedValue({ data: [{ ...applyingRequest, apply_status: "applied" }] });
    await act(async () => { await client.refetchQueries({ queryKey: specChangeRequestKeys.mine }); });
    await flush();
    await flush();
    expect(resources.getGpus).toHaveBeenCalledTimes(2);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(2);
    expect(resources.getSpecs).toHaveBeenCalledTimes(2);
  });

  it("管理員直接調整在兩次讀取之間就套用完（沒看到套用中）也重抓顯卡清單與詳情", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({ data: [], count: 0 });
    const client = createTestQueryClient();
    await render(client);
    await flush();
    expect(resources.getGpus).toHaveBeenCalledTimes(1);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(1);
    const detailCalls = resources.get.mock.calls.length;

    /* 別的分頁（或別的管理員）直接調整，下一次讀到時已經套用完 */
    specRequests.listAll.mockResolvedValue({ data: [gpuRequest({ apply_status: "applied" })], count: 1 });
    await act(async () => { await client.refetchQueries({ queryKey: specChangeRequestKeys.all }); });
    await flush();
    await flush();

    expect(resources.getGpus).toHaveBeenCalledTimes(2);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(2);
    expect(resources.get.mock.calls.length).toBeGreaterThan(detailCalls);
  });

  it("第一次載入就有顯卡申請時不多抓一次", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({ data: [gpuRequest({ apply_status: "applied" })], count: 1 });
    await render();
    await flush();
    expect(resources.getGpus).toHaveBeenCalledTimes(1);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(1);
  });

  it("一般使用者的顯卡申請簽章一變也重抓（例如送出後被核准）", async () => {
    const pending = gpuRequest({ direct: false, status: "pending", apply_status: null, reason: "深度學習課程要用顯卡" });
    specRequests.listMy.mockResolvedValue({ data: [pending] });
    const client = createTestQueryClient();
    await render(client);
    await flush();
    expect(resources.getGpus).toHaveBeenCalledTimes(1);

    specRequests.listMy.mockResolvedValue({ data: [{ ...pending, status: "approved", apply_status: "ready" }] });
    await act(async () => { await client.refetchQueries({ queryKey: specChangeRequestKeys.mine }); });
    await flush();
    await flush();
    expect(resources.getGpus).toHaveBeenCalledTimes(2);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(2);
  });

  it("管理員看到別人已核准的申請時，說明在等申請人套用、也可以代為套用", async () => {
    auth.user = { id: "a1", role: "admin" };
    const ready = gpuRequest({ direct: false, apply_status: "ready", user_id: "u9", reason: "深度學習課程要用顯卡" });
    specRequests.listAll.mockResolvedValue({ data: [ready], count: 1 });
    await render();
    expect(host.textContent).toContain("SpecificationsTab.adminNoticeReady");
    expect(host.textContent).not.toContain("SpecificationsTab.noticeReady");
    expect(buttonByText("SpecificationsTab.applyNewSpec")).toBeTruthy();
  });

  it("擁有者看到自己已核准的申請時照舊", async () => {
    const ready = gpuRequest({ direct: false, apply_status: "ready", user_id: "u1", reason: "深度學習課程要用顯卡" });
    specRequests.listMy.mockResolvedValue({ data: [ready] });
    await render();
    expect(host.textContent).toContain("SpecificationsTab.noticeReady");
    expect(host.textContent).not.toContain("SpecificationsTab.adminNoticeReady");
  });

  it("一般規格調整套用完成時不重抓顯卡", async () => {
    auth.user = { id: "a1", role: "admin" };
    const combined = { ...gpuRequest(), change_type: "combined", requested_memory: 4096, direct: false };
    specRequests.listAll.mockResolvedValue({ data: [combined], count: 1 });
    const client = createTestQueryClient();
    await render(client);
    await flush();
    expect(resources.getGpus).toHaveBeenCalledTimes(1);

    specRequests.listAll.mockResolvedValue({ data: [{ ...combined, apply_status: "applied" }], count: 1 });
    await act(async () => { await client.refetchQueries({ queryKey: specChangeRequestKeys.all }); });
    await flush();
    await flush();
    expect(resources.getSpecs).toHaveBeenCalledTimes(2);
    expect(resources.getGpus).toHaveBeenCalledTimes(1);
  });

  it("管理員申請狀態讀不到時表單 fail closed 並持續重試", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockRejectedValue(new Error("request list unavailable"));
    const client = createTestQueryClient();
    await render(client);

    expect(host.querySelector("#spec-cores").disabled).toBe(true);
    expect(buttonByText("SpecificationsTab.applyChanges").disabled).toBe(true);
    const query = client.getQueryCache().find({ queryKey: specChangeRequestKeys.everyone({ vmid: 300 }) });
    const interval = query.observers[0].options.refetchInterval;
    expect(typeof interval === "function" ? interval(query) : interval).toBe(SPEC_APPLY_POLL_INTERVAL);
  });

  it("管理員的申請清單只在套用中才 5 秒輪詢", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({ data: [gpuRequest()], count: 1 });
    const client = createTestQueryClient();
    await render(client);
    const query = client.getQueryCache().find({ queryKey: specChangeRequestKeys.everyone({ vmid: 300 }) });
    const interval = () => {
      const value = query.observers[0].options.refetchInterval;
      return typeof value === "function" ? value(query) : value;
    };
    expect(interval()).toBe(SPEC_APPLY_POLL_INTERVAL);

    specRequests.listAll.mockResolvedValue({ data: [gpuRequest({ apply_status: "applied" })], count: 1 });
    await act(async () => { await client.refetchQueries({ queryKey: specChangeRequestKeys.all }); });
    await flush();
    expect(interval()).toBe(false);
  });

  it("顯卡申請的套用確認不寫時間；要搬移時才提搬移", async () => {
    const ready = gpuRequest({ direct: false, apply_status: "ready", reason: "深度學習課程要用顯卡" });
    specRequests.listMy.mockResolvedValue({ data: [ready] });
    specRequests.apply.mockResolvedValue({ request: { ...ready, apply_status: "applying" } });
    confirmFn.mockResolvedValueOnce(false);
    await render();
    await act(async () => buttonByText("SpecificationsTab.applyNewSpec").click());
    await flush();
    expect(confirmFn.mock.calls[0][0].message).toBe("SpecificationsTab.confirmApplyGpuMessage");
    expect(specRequests.apply).not.toHaveBeenCalled();
  });

  it("要搬移的顯卡申請，套用確認寫要搬到哪個節點", async () => {
    const ready = gpuRequest({ direct: false, apply_status: "ready", target_node: "pve-b", reason: "深度學習課程要用顯卡" });
    specRequests.listMy.mockResolvedValue({ data: [ready] });
    confirmFn.mockResolvedValueOnce(false);
    await render();
    await act(async () => buttonByText("SpecificationsTab.applyNewSpec").click());
    await flush();
    expect(confirmFn.mock.calls[0][0].message).toBe("SpecificationsTab.confirmApplyGpuMoveMessage");
  });

  it("一般規格調整的套用確認照舊", async () => {
    const ready = { id: "r5", vmid: 300, status: "approved", apply_status: "ready", change_type: "combined", requested_memory: 4096, created_at: "2026-12-01T00:00:00Z" };
    specRequests.listMy.mockResolvedValue({ data: [ready] });
    confirmFn.mockResolvedValueOnce(false);
    await render();
    await act(async () => buttonByText("SpecificationsTab.applyNewSpec").click());
    await flush();
    expect(confirmFn.mock.calls[0][0].message).toBe("SpecificationsTab.confirmApplyMessage");
  });

  it("最新已套用的申請成功後不再顯示舊警告", async () => {
    auth.user = { id: "a1", role: "admin" };
    const oldWarning = gpuRequest({
      id: "old-warning",
      apply_status: "applied",
      apply_error: "舊的開機警告",
      created_at: "2026-12-01T00:00:00Z",
      applied_at: "2026-12-01T00:10:00Z",
    });
    const newerSuccess = gpuRequest({
      id: "newer-success",
      apply_status: "applied",
      apply_error: null,
      created_at: "2026-12-02T00:00:00Z",
      applied_at: "2026-12-02T00:10:00Z",
    });
    specRequests.listAll.mockResolvedValue({ data: [oldWarning, newerSuccess], count: 2 });

    await render();

    expect(host.textContent).not.toContain("SpecificationsTab.appliedWarningTitle");
    expect(host.textContent).not.toContain("舊的開機警告");
  });

  it("管理員也看得到直接調整完成時的警告", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockResolvedValue({
      data: [gpuRequest({ apply_status: "applied", apply_error: "顯卡已調整，但機器在資源回收桶裡，所以沒有自動開機" })],
      count: 1,
    });
    await render();
    expect(host.textContent).toContain("SpecificationsTab.appliedWarningTitle");
    expect(host.textContent).toContain("顯卡已調整，但機器在資源回收桶裡，所以沒有自動開機");
  });
});

describe("已套用的開機警告", () => {
  const appliedWarning = {
    id: "w1", vmid: 300, status: "approved", apply_status: "applied",
    change_type: "combined", requested_memory: 2048,
    apply_error: "規格已套用，但自動開機失敗：boom。請到「我的資源」手動開機。",
    created_at: "2026-12-01T00:00:00Z", applied_at: "2026-12-01T00:10:00Z",
  };
  const buttonByText = (text) => [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));

  beforeEach(() => {
    auth.user = { id: "a1", role: "admin" };
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "qemu", cpu_cores: 2, memory_mb: 2048, disk_gb: 8,
    });
    specRequests.listAll.mockResolvedValue({ data: [appliedWarning], count: 1 });
  });

  it("機器已經在跑時不再顯示要手動開機的警告", async () => {
    resources.get.mockResolvedValue({ vmid: 300, status: "running", can_request_spec_change: true });
    await render();
    expect(host.textContent).not.toContain("SpecificationsTab.appliedWarningTitle");
    expect(host.textContent).not.toContain("請到「我的資源」手動開機");
  });

  it("機器還關著時顯示警告，按關閉提醒後就消失", async () => {
    resources.get.mockResolvedValue({ vmid: 300, status: "stopped", can_request_spec_change: true });
    await render();
    expect(host.textContent).toContain("SpecificationsTab.appliedWarningTitle");
    await act(async () => buttonByText("SpecificationsTab.appliedWarningDismiss").click());
    await flush();
    expect(host.textContent).not.toContain("SpecificationsTab.appliedWarningTitle");
  });
});

describe("interrupted 的說明", () => {
  const interrupted = {
    id: "r-int", vmid: 300, status: "approved", apply_status: "interrupted",
    change_type: "combined", requested_memory: 2048, created_at: "2026-12-01T00:00:00Z",
  };

  beforeEach(() => {
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: 2, memory_mb: 1024, disk_gb: 8,
    });
  });

  it("鎖定期內沒有套用鈕時，說明在等保護期結束而不是叫重新套用", async () => {
    specRequests.listMy.mockResolvedValue({ data: [{ ...interrupted, can_apply: false, can_cancel: false }] });
    await render();
    expect(host.textContent).toContain("SpecificationsTab.noticeInterruptedWaiting");
    expect([...host.querySelectorAll("button")].some((b) => b.textContent.includes("SpecificationsTab.reapply"))).toBe(false);
  });

  it("可以套用時維持原本的重新套用說明", async () => {
    specRequests.listMy.mockResolvedValue({ data: [{ ...interrupted, can_apply: true, can_cancel: true }] });
    await render();
    expect(host.textContent).not.toContain("SpecificationsTab.noticeInterruptedWaiting");
    expect(host.textContent).toContain("SpecificationsTab.noticeInterrupted");
  });
});

describe("目前規格超過後端上限", () => {
  beforeEach(() => {
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: 48, memory_mb: 131072, disk_gb: 8,
    });
  });

  it("記憶體填 96 GB 時夾到 64 GB 並說明調整上限", async () => {
    await render();
    expect(host.textContent).toContain("SpecificationsTab.backendCapMemory");
    expect(host.querySelector("#spec-memory").max).toBe("65536");
    const input = host.querySelector('input[type="number"][aria-label="SpecificationsTab.memoryLabel"]');
    await act(async () => {
      valueSetter(input).call(input, "96");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => input.dispatchEvent(new FocusEvent("focusout", { bubbles: true })));
    await flush();
    expect(host.querySelector("#spec-memory").value).toBe("65536");
    await typeReason("需要更多記憶體跑課程作業");
    await submit();
    expect(specRequests.create.mock.calls[0][0].requested_memory).toBe(65536);
  });

  it("核心填 40 時夾到 32 並說明調整上限", async () => {
    await render();
    expect(host.textContent).toContain("SpecificationsTab.backendCapCores");
    expect(host.querySelector("#spec-cores").max).toBe("32");
    const input = coresNumberInput();
    await act(async () => {
      valueSetter(input).call(input, "40");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => input.dispatchEvent(new FocusEvent("focusout", { bubbles: true })));
    await flush();
    expect(coresNumberInput().value).toBe("32");
    await typeReason("需要更多核心跑課程作業");
    await submit();
    expect(specRequests.create.mock.calls[0][0].requested_cpu).toBe(32);
  });
});

describe("拉桿還原為目前值", () => {
  it("不限核心動過拉桿後按還原，送單不帶 requested_cpu", async () => {
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: null, memory_mb: 512, disk_gb: 8,
    });
    await render();
    await slide("spec-cores", 2);
    const reset = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("SpecificationsTab.resetToCurrent"));
    expect(reset).toBeTruthy();
    await act(async () => reset.click());
    await flush();
    expect(coresNumberInput().value).toBe("");
    await slide("spec-memory", 1024);
    await typeReason("需要更多記憶體跑課程作業");
    await submit();
    expect(specRequests.create.mock.calls[0][0].requested_cpu).toBeUndefined();
    expect(specRequests.create.mock.calls[0][0].requested_memory).toBe(1024);
  });

  it("清空核心數字框等於回到不限", async () => {
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: null, memory_mb: 512, disk_gb: 8,
    });
    await render();
    await slide("spec-cores", 4);
    expect(coresNumberInput().value).toBe("4");
    const input = coresNumberInput();
    await act(async () => {
      valueSetter(input).call(input, "");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(coresNumberInput().value).toBe("");
    await slide("spec-memory", 1024);
    await typeReason("需要更多記憶體跑課程作業");
    await submit();
    expect(specRequests.create.mock.calls[0][0].requested_cpu).toBeUndefined();
  });

  it("目前記憶體不是 512 倍數時，動過拉桿後按還原就能送回原值", async () => {
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: 2, memory_mb: 1000, disk_gb: 8,
    });
    await render();
    await slide("spec-memory", 1024);
    const resets = [...host.querySelectorAll("button")].filter((b) => b.textContent.includes("SpecificationsTab.resetToCurrent"));
    expect(resets).toHaveLength(1);
    await act(async () => resets[0].click());
    await flush();
    await slide("spec-disk", 16);
    await typeReason("需要更多磁碟放課程作業");
    await submit();
    expect(specRequests.create.mock.calls[0][0].requested_memory).toBeUndefined();
    expect(specRequests.create.mock.calls[0][0].requested_disk).toBe(16);
  });
});

describe("管理員直接改執行中 VM", () => {
  beforeEach(() => {
    auth.user = { id: "a1", role: "admin" };
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "qemu", cpu_cores: 2, memory_mb: 1024, disk_gb: 8,
    });
    resources.get.mockResolvedValue({ vmid: 300, status: "running", can_request_spec_change: true });
  });

  it("套用成功後草稿清掉並提示需重開機，/specs 仍回舊值也不會留著變更標籤", async () => {
    await render();
    await slide("spec-memory", 2048);
    expect(host.querySelector("#spec-memory").value).toBe("2048");
    await submit();
    expect(resources.updateSpecDirect).toHaveBeenCalledTimes(1);
    /* 重抓仍是舊的生效值（1024），但拉桿回到目前值、不再顯示差異 */
    expect(host.querySelector("#spec-memory").value).toBe("1024");
    expect(host.textContent).not.toContain("SpecificationsTab.deltaGb");
    expect(host.textContent).toContain("SpecificationsTab.pendingRebootNotice");
    await submit();
    expect(resources.updateSpecDirect).toHaveBeenCalledTimes(1);
    expect(toastApi.error).toHaveBeenCalledWith("SpecificationsTab.noChanges");
  });
});

describe("申請清單狀態不明", () => {
  beforeEach(() => {
    resources.getSpecs.mockResolvedValue({
      vmid: 300, resource_type: "lxc", cpu_cores: 2, memory_mb: 1024, disk_gb: 8,
    });
  });

  it("讀取失敗時鎖住表單但說明寫無法確認，並提供重試", async () => {
    specRequests.listMy.mockRejectedValue(new Error("list unavailable"));
    await render();
    expect(host.textContent).toContain("SpecificationsTab.descRequestsUnknown");
    expect(host.textContent).not.toContain("SpecificationsTab.descLocked");
    expect(host.querySelector("#spec-cores").disabled).toBe(true);
    const retry = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("SpecificationsTab.retryRequests"));
    expect(retry).toBeTruthy();

    specRequests.listMy.mockResolvedValue({ data: [] });
    await act(async () => retry.click());
    await flush();
    await flush();
    expect(host.textContent).toContain("SpecificationsTab.descUser");
    expect(host.querySelector("#spec-cores").disabled).toBe(false);
  });

  it("還沒載好時維持一般說明，不寫成已有處理中的申請", async () => {
    specRequests.listMy.mockReturnValue(new Promise(() => {}));
    await render();
    expect(host.textContent).toContain("SpecificationsTab.descUser");
    expect(host.textContent).not.toContain("SpecificationsTab.descLocked");
    expect(host.querySelector("#spec-cores").disabled).toBe(true);
  });

  it("管理員清單讀取失敗時也不寫成已有處理中的申請", async () => {
    auth.user = { id: "a1", role: "admin" };
    specRequests.listAll.mockRejectedValue(new Error("list unavailable"));
    await render();
    expect(host.textContent).toContain("SpecificationsTab.descRequestsUnknown");
    expect(host.textContent).not.toContain("SpecificationsTab.adminLockedDesc");
    expect(host.querySelector("#spec-cores").disabled).toBe(true);
  });
});
