// @vitest-environment happy-dom
/**
 * 規格分頁的顯卡卡片（GpuCard）：一般使用者申請／更換／拿掉一張顯卡，管理員直接新增或移除。
 * 用真的 i18n（Vitest 固定 zh-TW）與真的確認框（ConfirmProvider），假資料照後端
 * backend/app/schemas/gpu.py 的 VmGpusPublic／VmGpuOption。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { resources, specRequests, toastApi } = vi.hoisted(() => ({
  resources: { getGpus: vi.fn(), getGpuOptions: vi.fn(), setGpus: vi.fn() },
  specRequests: { create: vi.fn(), listMy: vi.fn(), listAll: vi.fn() },
  toastApi: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock("../../../../services/resources", () => ({ ResourcesService: resources }));
vi.mock("../../../../services/specChangeRequests", async (original) => ({
  ...await original(),
  SpecChangeRequestsService: specRequests,
}));
vi.mock("../../../../hooks/useToast", () => ({ useToast: () => toastApi }));

import "../../../../i18n";
import GpuCard from "./GpuCard";
import { ConfirmProvider } from "../../../../components/ConfirmDialog/ConfirmProvider";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";
import { resourceDetailKeys } from "../../../../queries/resourceDetail";
import { specChangeRequestKeys } from "../../../../queries/specChangeRequests";

let host, root;

/* TanStack Query 的通知排在 setTimeout(0)：先等一個 timer tick，再把 microtask 清掉 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const onChanged = vi.fn();

/* 顯卡清單 → 選項是先後兩支讀取，要多等幾輪 */
async function render(props = {}, client = createTestQueryClient()) {
  await act(async () => root.render(withQueryClient(
    <ConfirmProvider>
      <GpuCard vmid={150} isAdmin={false} openRequest={null} onChanged={onChanged} {...props} />
    </ConfirmProvider>,
    client,
  )));
  for (let i = 0; i < 4; i += 1) await flush();
}

const valueSetter = (el) => Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value").set;

const gpuSelect = () => host.querySelector("#spec-gpu-gpu");
const reasonBox = () => host.querySelector("#spec-gpu-request-reason");
const buttonByText = (text, scope = host) => [...scope.querySelectorAll("button")].find((b) => b.textContent.includes(text));
const submitButton = () => buttonByText("送出申請");
const addButton = () => buttonByText("新增顯卡");
const removeButtons = () => [...host.querySelectorAll("button")].filter((b) => b.textContent.trim() === "移除");
const dialog = () => document.body.querySelector('[role="alertdialog"]');

/** 選下拉的某一項；選 vGPU 卡時 GpuPicker 會在同一個 act 裡把最小的可建規格補上 */
async function pickGpu(value) {
  const select = gpuSelect();
  await act(async () => {
    valueSetter(select).call(select, value);
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await flush();
}

async function pickGpuByText(text) {
  const option = [...gpuSelect().options].find((o) => o.textContent.includes(text));
  await pickGpu(option.value);
}

async function typeReason(text) {
  const textarea = reasonBox();
  await act(async () => {
    valueSetter(textarea).call(textarea, text);
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function click(button) {
  await act(async () => button.click());
  await flush();
  await flush();
}

/** 按下確認框的確認鈕（確認框是 portal 到 body 的 alertdialog，確認鈕在最後） */
async function confirmDialog() {
  const buttons = [...dialog().querySelectorAll("button")];
  await click(buttons[buttons.length - 1]);
}

/** 一筆 VmGpuOption（GPUSummary 的欄位＋顯卡調整多出來的欄位） */
const option = (over) => ({
  mapping_id: "gpu",
  description: "",
  model: "",
  vram: "",
  node: "pve-a",
  physical_gpu_count: 1,
  device_count: 2,
  capacity_count: 2,
  used_count: 0,
  available_count: 2,
  is_sriov: false,
  has_mdev: false,
  total_vram_mb: 0,
  used_vram_mb: 0,
  used_vram_known: true,
  per_instance_vram_mb: 0,
  mdev_profile: "",
  profiles: [],
  selectable: true,
  blocked_reason: null,
  needs_move: false,
  target_node: null,
  node_free: 2,
  ...over,
});

const profile = (over) => ({ mdev_type: "nvidia-1", name: "", vram_mb: 0, max_instances: 0, creatable: true, ...over });

const RTX = option({ mapping_id: "rtx4090", description: "RTX 4090", model: "RTX 4090", vram: "24 GB", node_free: 1 });
const A6000 = option({
  mapping_id: "a6000", description: "RTX A6000", model: "RTX A6000", vram: "48 GB", node: "pve-b",
  needs_move: true, target_node: "pve-b", node_free: 1,
});
const H200 = option({
  mapping_id: "h200", description: "NVIDIA H200", model: "NVIDIA H200", vram: "",
  is_sriov: true, has_mdev: true, device_count: 16, capacity_count: 8, node_free: 4,
  profiles: [
    profile({ mdev_type: "nvidia-8", name: "NVIDIA H200-8C", vram_mb: 8192, max_instances: 16 }),
    profile({ mdev_type: "nvidia-4", name: "NVIDIA H200-4C", vram_mb: 4096, max_instances: 32 }),
  ],
});
/* 有規格但一個都建不出來（卡本身可選）：GpuPicker 不會補規格 */
const L40 = option({
  mapping_id: "l40", description: "NVIDIA L40", model: "NVIDIA L40", vram: "",
  has_mdev: true, node_free: 1,
  profiles: [profile({ mdev_type: "nvidia-48", name: "L40-48Q", vram_mb: 49152, creatable: false })],
});

/** 一張目前掛著的顯卡（VmGpuPublic） */
const mounted = (over) => ({ slot: 0, mapping_id: "rtx4090", mdev_profile: null, model: "RTX 4090", profile_name: "", vram_mb: 0, ...over });
const gpus = (data, over) => ({ data, node: "pve-a", adjustable: true, locked_reason: null, ...over });
const H200_4C = { mapping_id: "h200", mdev_profile: "nvidia-4", model: "NVIDIA H200", profile_name: "NVIDIA H200-4C" };

const REASON = "深度學習課程要用顯卡訓練模型";
const NONE_AVAILABLE = "目前沒有可用的顯卡";
const DRIVER_NOTICE = "機器裡要有對應的顯卡驅動才用得到，沒有的話請自行安裝。";

/** 選項重抓後換成新的一份（例如規格被別人用掉，變成建不出來） */
async function replaceOptions(client, mode, data) {
  await act(async () => client.setQueryData(resourceDetailKeys.gpuOptions(150, mode), { data, current_node: "pve-a" }));
  await flush();
}

/** H200 的 nvidia-4 規格已經建不出來 */
const H200_4C_FULL = {
  ...H200,
  profiles: H200.profiles.map((p) => (p.mdev_type === "nvidia-4" ? { ...p, creatable: false } : p)),
};

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  resources.getGpus.mockResolvedValue(gpus([]));
  resources.getGpuOptions.mockResolvedValue({ data: [RTX, A6000, H200, L40], current_node: "pve-a" });
  resources.setGpus.mockResolvedValue({ message: "ok", task_id: "t1", request: { id: "d1", direct: true } });
  specRequests.create.mockResolvedValue({ id: "r1", vmid: 150, status: "pending", change_type: "gpu" });
  specRequests.listMy.mockResolvedValue({ data: [] });
  specRequests.listAll.mockResolvedValue({ data: [], count: 0 });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

describe("一般使用者", () => {
  it("使用者送出顯卡申請", async () => {
    await render();
    expect(host.textContent).toContain("目前沒有顯卡");
    await pickGpu("rtx4090");
    await typeReason(REASON);
    await click(submitButton());

    expect(specRequests.create).toHaveBeenCalledTimes(1);
    expect(specRequests.create).toHaveBeenCalledWith({
      vmid: 150,
      change_type: "gpu",
      reason: REASON,
      requested_gpus: [{ mapping_id: "rtx4090", mdev_profile: null }],
    });
    expect(toastApi.success).toHaveBeenCalledWith("顯卡調整申請已送出");
    expect(onChanged).toHaveBeenCalledTimes(1);
    /* 成功後清空原因與選單 */
    expect(reasonBox().value).toBe("");
    expect(gpuSelect().value).toBe("");
  });

  it("送出申請後重抓申請清單、顯卡清單與選項", async () => {
    const client = createTestQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    await render({}, client);
    await pickGpu("rtx4090");
    await typeReason(REASON);
    await click(submitButton());

    expect(specRequests.create).toHaveBeenCalledTimes(1);
    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(specChangeRequestKeys.mine);
    expect(keys).toContainEqual(resourceDetailKeys.gpus(150));
    expect(keys).toContainEqual(resourceDetailKeys.gpuOptions(150));
    expect(resources.getGpus).toHaveBeenCalledTimes(2);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(2);
  });

  it("選不使用顯卡送出空清單", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()]));
    await render();
    expect(host.textContent).toContain("目前：RTX 4090");
    await pickGpuByText("不使用顯卡");
    await typeReason(REASON);
    await click(submitButton());
    expect(specRequests.create.mock.calls[0][0].requested_gpus).toEqual([]);
  });

  it("目前沒有顯卡時沒有「不使用顯卡」這一項", async () => {
    await render();
    expect([...gpuSelect().options].some((o) => o.textContent.includes("不使用顯卡"))).toBe(false);
  });

  it("需要搬移時顯示提醒", async () => {
    await render();
    expect(host.textContent).not.toContain("這張顯卡在節點");
    await pickGpu("a6000");
    expect(host.textContent).toContain("這張顯卡在節點 pve-b");
    expect(host.textContent).toContain("搬移到 pve-b 再開機");
  });

  it("一律提醒要自己裝驅動", async () => {
    await render();
    expect(host.textContent).toContain(DRIVER_NOTICE);
  });

  it("沒有任何可用的顯卡、機器也沒掛顯卡時只說目前沒有可用的顯卡", async () => {
    resources.getGpuOptions.mockResolvedValue({ data: [], current_node: "pve-a" });
    await render();
    expect(host.textContent).toContain("目前沒有顯卡");
    expect(host.textContent).toContain(NONE_AVAILABLE);
    expect(gpuSelect()).toBeNull();
    expect(reasonBox()).toBeNull();
    expect(submitButton()).toBeUndefined();
    expect(host.textContent).not.toContain(DRIVER_NOTICE);
  });

  it("所有選項都不可選時仍顯示阻擋原因", async () => {
    resources.getGpuOptions.mockResolvedValue({
      data: [{ ...RTX, selectable: false, blocked_reason: null }],
      current_node: "pve-a",
    });
    await render();

    expect(host.textContent).toContain("此顯卡目前無法選擇");
    expect(gpuSelect()).not.toBeNull();
  });

  it("沒有可用的顯卡但機器掛著一張時照樣給表單（可以申請拿掉）", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()]));
    resources.getGpuOptions.mockResolvedValue({ data: [], current_node: "pve-a" });
    await render();
    expect(host.textContent).not.toContain(NONE_AVAILABLE);
    expect(gpuSelect()).not.toBeNull();
    expect(reasonBox()).not.toBeNull();
    expect(submitButton()).toBeTruthy();
    expect(host.textContent).toContain(DRIVER_NOTICE);
  });

  it("原因欄下面一直留著字數提示", async () => {
    await render();
    const hintId = reasonBox().getAttribute("aria-describedby");
    expect(hintId).toBeTruthy();
    expect(host.querySelector(`#${hintId}`).textContent).toBe("至少 10 個字");
    await typeReason(REASON);
    expect(host.querySelector(`#${hintId}`).textContent).toBe("至少 10 個字");
  });

  it("原因不足 10 個字不能送出", async () => {
    await render();
    await pickGpu("rtx4090");
    await typeReason("要用顯卡");
    expect(submitButton().disabled).toBe(true);
    /* 去掉頭尾空白後才算字數 */
    await typeReason("   123456789   ");
    expect(submitButton().disabled).toBe(true);
    await typeReason("1234567890");
    expect(submitButton().disabled).toBe(false);
  });

  it("申請原因依 Unicode code point 計數，astral 字元不能靠 UTF-16 長度通過", async () => {
    await render();
    await pickGpu("rtx4090");
    await typeReason("😀".repeat(9));
    expect(submitButton().disabled).toBe(true);

    await typeReason(`${"😀".repeat(9)}a`);
    expect(submitButton().disabled).toBe(false);
  });

  it("還沒選顯卡不能送出", async () => {
    await render();
    await typeReason(REASON);
    expect(submitButton().disabled).toBe(true);
  });

  it("選的和目前掛的一樣時不能送出", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted(H200_4C)]));
    await render();
    await typeReason(REASON);
    /* 選 h200 時自動補最小的 nvidia-4，正好就是目前的 */
    await pickGpu("h200");
    const profileSelect = host.querySelector("#spec-gpu-profile");
    expect(profileSelect.value).toBe("nvidia-4");
    expect(submitButton().disabled).toBe(true);
    await act(async () => {
      valueSetter(profileSelect).call(profileSelect, "nvidia-8");
      profileSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(submitButton().disabled).toBe(false);
  });

  it("目前掛著的 vGPU 規格在下拉標成目前使用中", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted(H200_4C)]));
    resources.getGpuOptions.mockResolvedValue({
      data: [RTX, A6000, H200_4C_FULL, L40],
      current_node: "pve-a",
    });
    await render();
    await pickGpu("h200");
    const profileSelect = host.querySelector("#spec-gpu-profile");
    const currentOption = [...profileSelect.options].find((o) => o.value === "nvidia-4");
    expect(currentOption.textContent).toBe("NVIDIA H200-4C — 4 GB（目前使用中）");
    expect(currentOption.textContent).not.toContain("記憶體不足");
    expect(currentOption.disabled).toBe(true);
  });

  it("選到和目前一樣的顯卡時說明為什麼不能送出", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()]));
    await render();
    await typeReason(REASON);
    expect(host.textContent).not.toContain("選的顯卡和目前的一樣");

    await pickGpu("rtx4090");
    expect(submitButton().disabled).toBe(true);
    expect(host.textContent).toContain("選的顯卡和目前的一樣");

    await pickGpu("h200");
    expect(submitButton().disabled).toBe(false);
    expect(host.textContent).not.toContain("選的顯卡和目前的一樣");
  });

  it("送出中原因欄也停用", async () => {
    let finish;
    specRequests.create.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    await render();
    await pickGpu("rtx4090");
    await typeReason(REASON);
    expect(reasonBox().disabled).toBe(false);
    await act(async () => submitButton().click());
    expect(reasonBox().disabled).toBe(true);
    await act(async () => finish({ id: "r1" }));
    await flush();
    expect(reasonBox().disabled).toBe(false);
  });

  it("選到的 vGPU 卡還沒有規格時不能送出", async () => {
    await render();
    await typeReason(REASON);
    await pickGpu("l40");
    expect(submitButton().disabled).toBe(true);
  });

  it("has_mdev 但 profile catalog 為空時不能送出 raw mapping", async () => {
    const empty = option({ mapping_id: "empty-mdev", has_mdev: true, profiles: [] });
    resources.getGpuOptions.mockResolvedValue({ data: [empty], current_node: "pve-a" });
    await render();
    await typeReason(REASON);
    await pickGpu("empty-mdev");

    expect(submitButton().disabled).toBe(true);
    await click(submitButton());
    expect(specRequests.create).not.toHaveBeenCalled();
  });

  it("unknown status with a non-empty catalog still cannot submit", async () => {
    const unknown = { ...H200, has_mdev: false, mdev_status: "unknown" };
    resources.getGpuOptions.mockResolvedValue({ data: [unknown], current_node: "pve-a" });
    await render();
    await typeReason(REASON);
    await pickGpu("h200");

    expect(submitButton().disabled).toBe(true);
    await click(submitButton());
    expect(specRequests.create).not.toHaveBeenCalled();
  });

  it("選好的規格在選項重抓後變成建不出來時不能送出", async () => {
    const client = createTestQueryClient();
    await render({}, client);
    await typeReason(REASON);
    await pickGpu("h200");
    expect(host.querySelector("#spec-gpu-profile").value).toBe("nvidia-4");
    expect(submitButton().disabled).toBe(false);

    await replaceOptions(client, "replace", [RTX, A6000, H200_4C_FULL, L40]);
    expect(host.querySelector("#spec-gpu-profile").value).toBe("nvidia-4");
    expect(submitButton().disabled).toBe(true);
  });

  it("申請狀態不明時表單也鎖住", async () => {
    const client = createTestQueryClient();
    await render({}, client);
    await pickGpu("rtx4090");
    await typeReason(REASON);
    expect(submitButton().disabled).toBe(false);

    await render({ requestStateUnknown: true }, client);
    expect(gpuSelect().disabled).toBe(true);
    expect(reasonBox().disabled).toBe(true);
    expect(submitButton().disabled).toBe(true);
    await click(submitButton());
    expect(specRequests.create).not.toHaveBeenCalled();
  });

  it("有處理中的申請時表單鎖住", async () => {
    const openRequest = { id: "r9", vmid: 150, status: "pending", change_type: "combined", created_at: "2026-12-01T00:00:00Z" };
    const client = createTestQueryClient();
    await render({}, client);
    await pickGpu("rtx4090");
    await typeReason(REASON);
    expect(submitButton().disabled).toBe(false);

    await render({ openRequest }, client);
    expect(gpuSelect().disabled).toBe(true);
    expect(reasonBox().disabled).toBe(true);
    expect(submitButton().disabled).toBe(true);
    await click(submitButton());
    expect(specRequests.create).not.toHaveBeenCalled();
  });

  it("送出中按鈕停用，連按不會送兩張", async () => {
    let finish;
    specRequests.create.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    await render();
    await pickGpu("rtx4090");
    await typeReason(REASON);
    const button = submitButton();
    await act(async () => button.click());
    expect(button.disabled).toBe(true);
    await act(async () => button.click());
    expect(specRequests.create).toHaveBeenCalledTimes(1);
    await act(async () => finish({ id: "r1" }));
    await flush();
  });

  it("送出失敗時顯示後端的訊息，選的內容留著", async () => {
    specRequests.create.mockRejectedValueOnce(new Error("這台機器已有一張處理中的申請"));
    await render();
    await pickGpu("rtx4090");
    await typeReason(REASON);
    await click(submitButton());
    expect(toastApi.error).toHaveBeenCalledWith("這台機器已有一張處理中的申請");
    expect(gpuSelect().value).toBe("rtx4090");
    expect(reasonBox().value).toBe(REASON);
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("送出申請失敗時也重抓申請與顯卡快取", async () => {
    const client = createTestQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    specRequests.create.mockRejectedValueOnce(new Error("duplicate"));
    await render({}, client);
    await pickGpu("rtx4090");
    await typeReason(REASON);
    await click(submitButton());

    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(specChangeRequestKeys.mine);
    expect(keys).toContainEqual(resourceDetailKeys.gpus(150));
    expect(keys).toContainEqual(resourceDetailKeys.gpuOptions(150));
    expect(resources.getGpus).toHaveBeenCalledTimes(2);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(2);
  });

  it("多張顯卡的機器對使用者只列出不給申請", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted(), mounted({ slot: 1, ...H200_4C })]));
    await render();
    expect(host.textContent).toContain("多張顯卡由管理員管理");
    expect(host.textContent).toContain("RTX 4090 + NVIDIA H200 · NVIDIA H200-4C");
    expect(submitButton()).toBeUndefined();
    expect(gpuSelect()).toBeNull();
    expect(resources.getGpuOptions).not.toHaveBeenCalled();
  });

  it("課堂機器顯示不接受個別調整", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()], { adjustable: false, locked_reason: "fixed_spec" }));
    await render();
    expect(host.textContent).toContain("這台機器的顯卡不接受個別調整");
    expect(host.textContent).toContain("目前：RTX 4090");
    expect(gpuSelect()).toBeNull();
    expect(reasonBox()).toBeNull();
    expect(submitButton()).toBeUndefined();
    expect(resources.getGpuOptions).not.toHaveBeenCalled();
  });

  it("範本母機與沒登記在平台的機器也說明原因", async () => {
    resources.getGpus.mockResolvedValue(gpus([], { adjustable: false, locked_reason: "template" }));
    await render();
    expect(host.textContent).toContain("範本的母機不能調整顯卡");

    await act(async () => root.unmount());
    root = createRoot(host);
    resources.getGpus.mockResolvedValue(gpus([], { adjustable: false, locked_reason: "not_registered" }));
    await render();
    expect(host.textContent).toContain("這台機器沒有登記在平台上，不能調整顯卡");
  });

  it("不認得或沒給的鎖定原因顯示通用的說明", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()], { adjustable: false, locked_reason: "maintenance" }));
    await render();
    expect(host.textContent).toContain("這台機器目前不能調整顯卡");
    expect(host.textContent).not.toContain("GpuCard.locked");
    expect(gpuSelect()).toBeNull();

    await act(async () => root.unmount());
    root = createRoot(host);
    resources.getGpus.mockResolvedValue(gpus([], { adjustable: false, locked_reason: null }));
    await render();
    expect(host.textContent).toContain("這台機器目前不能調整顯卡");
    expect(host.textContent).not.toContain("GpuCard.locked");
  });

  it("容器不畫這張卡片", async () => {
    resources.getGpus.mockResolvedValue(gpus([], { adjustable: false, locked_reason: "lxc" }));
    await render();
    expect(host.querySelector('[data-guide="resource-spec-gpu"]')).toBeNull();
    expect(host.textContent).toBe("");
  });

  it("目前的顯卡寫成「型號 · 規格名稱」，型號是空的用 mapping id", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted({ mapping_id: "gpu7", model: "", profile_name: "" })]));
    await render();
    expect(host.textContent).toContain("目前：gpu7");
  });

  it("使用者的選項查詢帶 mode=replace", async () => {
    await render();
    expect(resources.getGpuOptions).toHaveBeenCalledWith(150, { mode: "replace" });
  });

  it("卡片最外層是導覽錨點", async () => {
    await render();
    const card = host.querySelector('[data-guide="resource-spec-gpu"]');
    expect(card).not.toBeNull();
    expect(card.parentElement).toBe(host);
    expect(card.textContent).toContain("顯卡");
  });

  it("顯卡清單第一次就讀不到時顯示可重試的錯誤", async () => {
    resources.getGpus.mockRejectedValueOnce(new Error("pve down"));
    await render();
    expect(resources.getGpuOptions).not.toHaveBeenCalled();
    const retry = buttonByText("重試");
    expect(retry).toBeTruthy();
    await click(retry);
    await flush();
    expect(buttonByText("重試")).toBeUndefined();
    expect(gpuSelect()).not.toBeNull();
  });

  it("選項讀不到時照樣顯示目前的顯卡，表單處顯示可重試的錯誤", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()]));
    resources.getGpuOptions.mockRejectedValueOnce(new Error("pve down"));
    await render();
    expect(host.textContent).toContain("目前：RTX 4090");
    expect(gpuSelect()).toBeNull();
    const retry = buttonByText("重試");
    expect(retry).toBeTruthy();
    await click(retry);
    await flush();
    expect(gpuSelect()).not.toBeNull();
  });
});

describe("管理員", () => {
  it("管理員的選項查詢帶 mode=add", async () => {
    await render({ isAdmin: true });
    expect(resources.getGpuOptions).toHaveBeenCalledWith(150, { mode: "add" });
    expect(resources.getGpuOptions).not.toHaveBeenCalledWith(150, { mode: "replace" });
  });

  it("管理員新增第二張", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()]));
    await render({ isAdmin: true });
    /* 管理員沒有原因欄 */
    expect(reasonBox()).toBeNull();
    await pickGpu("h200");
    await click(addButton());

    expect(dialog().textContent).toContain("新增顯卡「NVIDIA H200 · NVIDIA H200-4C」？");
    expect(dialog().textContent).toContain("機器執行中的話會先關機，調整完再開機。");
    expect(resources.setGpus).not.toHaveBeenCalled();
    await confirmDialog();

    /* 第三個參數 expected＝畫面上的清單，後端和 PVE 現況不同就拒絕 */
    expect(resources.setGpus).toHaveBeenCalledWith(150, [
      { mapping_id: "rtx4090", mdev_profile: null },
      { mapping_id: "h200", mdev_profile: "nvidia-4" },
    ], [{ mapping_id: "rtx4090", mdev_profile: null }]);
    expect(toastApi.success).toHaveBeenCalledWith("已開始調整顯卡");
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(gpuSelect().value).toBe("");
    /* 顯卡清單與選項都重抓 */
    expect(resources.getGpus).toHaveBeenCalledTimes(2);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(2);
  });

  it("16 張 GPU 時停用 Add，不開確認框也不送出", async () => {
    resources.getGpus.mockResolvedValue(gpus(
      Array.from({ length: 16 }, (_, index) => mounted({ slot: index, mapping_id: `gpu-${index}` })),
    ));
    await render({ isAdmin: true });
    await pickGpu("rtx4090");

    expect(addButton().disabled).toBe(true);
    await click(addButton());
    expect(dialog()).toBeNull();
    expect(resources.setGpus).not.toHaveBeenCalled();
  });

  it("新增要搬移的顯卡時確認框說明會搬到哪個節點", async () => {
    await render({ isAdmin: true });
    await pickGpu("a6000");
    expect(host.textContent).toContain("這張顯卡在節點 pve-b");
    await click(addButton());
    expect(dialog().textContent).toContain("機器執行中的話會先關機，調整完再開機。");
    expect(dialog().textContent).toContain("機器會搬移到節點 pve-b。");
    await confirmDialog();
    expect(resources.setGpus).toHaveBeenCalledWith(150, [{ mapping_id: "a6000", mdev_profile: null }], []);
  });

  it("確認框按取消就不調整", async () => {
    await render({ isAdmin: true });
    await pickGpu("rtx4090");
    await click(addButton());
    await click(buttonByText("取消", dialog()));
    expect(resources.setGpus).not.toHaveBeenCalled();
    expect(gpuSelect().value).toBe("rtx4090");
  });

  it("管理員移除其中一張", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted(), mounted({ slot: 1, ...H200_4C })]));
    await render({ isAdmin: true });
    expect(host.textContent).toContain("NVIDIA H200 · NVIDIA H200-4C");
    expect(removeButtons()).toHaveLength(2);
    await click(removeButtons()[0]);
    expect(dialog().textContent).toContain("移除顯卡「RTX 4090」？");
    expect(dialog().textContent).toContain("機器執行中的話會先關機，調整完再開機。");
    expect(dialog().textContent).not.toContain("搬移");
    await confirmDialog();
    expect(resources.setGpus).toHaveBeenCalledWith(150, [{ mapping_id: "h200", mdev_profile: "nvidia-4" }], [
      { mapping_id: "rtx4090", mdev_profile: null },
      { mapping_id: "h200", mdev_profile: "nvidia-4" },
    ]);
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it("兩張同一個 mapping 時移除第二列只拿掉那一張", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted(), mounted({ slot: 1 })]));
    await render({ isAdmin: true });
    await click(removeButtons()[1]);
    await confirmDialog();
    expect(resources.setGpus).toHaveBeenCalledWith(150, [{ mapping_id: "rtx4090", mdev_profile: null }], [
      { mapping_id: "rtx4090", mdev_profile: null },
      { mapping_id: "rtx4090", mdev_profile: null },
    ]);
  });

  it("同一個 mapping、不同規格時依列的位置拿掉", async () => {
    resources.getGpus.mockResolvedValue(gpus([
      mounted(H200_4C),
      mounted({ ...H200_4C, slot: 1, mdev_profile: "nvidia-8", profile_name: "NVIDIA H200-8C" }),
    ]));
    await render({ isAdmin: true });
    await click(removeButtons()[1]);
    await confirmDialog();
    expect(resources.setGpus).toHaveBeenCalledWith(150, [{ mapping_id: "h200", mdev_profile: "nvidia-4" }], [
      { mapping_id: "h200", mdev_profile: "nvidia-4" },
      { mapping_id: "h200", mdev_profile: "nvidia-8" },
    ]);
  });

  it("移除最後一張送出空清單", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()]));
    await render({ isAdmin: true });
    await click(removeButtons()[0]);
    await confirmDialog();
    expect(resources.setGpus).toHaveBeenCalledWith(150, [], [{ mapping_id: "rtx4090", mdev_profile: null }]);
  });

  it("直接調整失敗時顯示後端的訊息，選單留著", async () => {
    resources.setGpus.mockRejectedValueOnce(new Error("顯卡「h200」目前沒有空位"));
    await render({ isAdmin: true });
    await pickGpu("h200");
    await click(addButton());
    await confirmDialog();
    expect(toastApi.error).toHaveBeenCalledWith("顯卡「h200」目前沒有空位");
    expect(gpuSelect().value).toBe("h200");
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("畫面上的清單過期（409）時顯示後端的訊息，並重抓顯卡清單、選項與申請清單", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()]));
    const client = createTestQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    await render({ isAdmin: true }, client);
    expect(resources.getGpus).toHaveBeenCalledTimes(1);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(1);
    invalidate.mockClear();

    /* 別的分頁已經把這張拔掉了：後端拿 expected 和 PVE 現況比對後拒絕 */
    const stale = Object.assign(new Error("這台機器掛的顯卡剛剛有變動，請重新確認後再操作一次"), { status: 409 });
    resources.setGpus.mockRejectedValueOnce(stale);
    resources.getGpus.mockResolvedValue(gpus([]));
    await click(removeButtons()[0]);
    await confirmDialog();
    await flush();

    expect(toastApi.error).toHaveBeenCalledWith("這台機器掛的顯卡剛剛有變動，請重新確認後再操作一次");
    expect(resources.getGpus).toHaveBeenCalledTimes(2);
    expect(resources.getGpuOptions).toHaveBeenCalledTimes(2);
    /* 別人的調整可能剛建了一張申請：通知列與鎖定要跟著更新，申請清單也重抓 */
    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(specChangeRequestKeys.mine);
    expect(keys).toContainEqual(["specChangeRequests", "everyone"]);
    expect(onChanged).not.toHaveBeenCalled();
    /* 卡片換成最新的：已經沒有顯卡 */
    expect(removeButtons()).toHaveLength(0);
    expect(host.textContent).toContain("目前沒有顯卡");
  });

  it("有處理中的申請時新增與移除都停用", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()]));
    const openRequest = { id: "d1", vmid: 150, status: "approved", apply_status: "applying", change_type: "gpu", direct: true };
    const client = createTestQueryClient();
    await render({ isAdmin: true }, client);
    await pickGpu("rtx4090");
    expect(addButton().disabled).toBe(false);

    await render({ isAdmin: true, openRequest }, client);
    expect(gpuSelect().disabled).toBe(true);
    expect(addButton().disabled).toBe(true);
    expect(removeButtons()[0].disabled).toBe(true);
    await click(addButton());
    expect(dialog()).toBeNull();
    expect(resources.setGpus).not.toHaveBeenCalled();
  });

  it("不能調整的機器管理員也只看得到原因與目前的顯卡", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()], { adjustable: false, locked_reason: "fixed_spec" }));
    await render({ isAdmin: true });
    expect(host.textContent).toContain("這台機器的顯卡不接受個別調整");
    expect(host.textContent).toContain("RTX 4090");
    expect(addButton()).toBeUndefined();
    expect(removeButtons()).toHaveLength(0);
    expect(gpuSelect()).toBeNull();
  });

  it("還沒選或 vGPU 卡沒有規格時不能新增", async () => {
    await render({ isAdmin: true });
    expect(addButton().disabled).toBe(true);
    await pickGpu("l40");
    expect(addButton().disabled).toBe(true);
    await pickGpu("rtx4090");
    expect(addButton().disabled).toBe(false);
  });

  it("選好的規格在選項重抓後變成建不出來時不能新增", async () => {
    const client = createTestQueryClient();
    await render({ isAdmin: true }, client);
    await pickGpu("h200");
    expect(addButton().disabled).toBe(false);

    await replaceOptions(client, "add", [RTX, A6000, H200_4C_FULL, L40]);
    expect(host.querySelector("#spec-gpu-profile").value).toBe("nvidia-4");
    expect(addButton().disabled).toBe(true);
    await click(addButton());
    expect(dialog()).toBeNull();
    expect(resources.setGpus).not.toHaveBeenCalled();
  });

  it("沒有任何可用的顯卡、機器也沒掛顯卡時管理員也只看到目前沒有可用的顯卡", async () => {
    resources.getGpuOptions.mockResolvedValue({ data: [], current_node: "pve-a" });
    await render({ isAdmin: true });
    expect(host.textContent).toContain(NONE_AVAILABLE);
    expect(gpuSelect()).toBeNull();
    expect(addButton()).toBeUndefined();
    expect(host.textContent).not.toContain(DRIVER_NOTICE);
  });

  it("沒有可用的顯卡但機器掛著顯卡時管理員照樣能移除", async () => {
    resources.getGpus.mockResolvedValue(gpus([mounted()]));
    resources.getGpuOptions.mockResolvedValue({ data: [], current_node: "pve-a" });
    await render({ isAdmin: true });
    expect(host.textContent).not.toContain(NONE_AVAILABLE);
    expect(removeButtons()).toHaveLength(1);
    expect(gpuSelect()).not.toBeNull();
  });
});
