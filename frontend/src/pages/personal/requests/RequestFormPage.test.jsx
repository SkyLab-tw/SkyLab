// @vitest-environment happy-dom
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import zhTWCommon from "../../../locales/zh-TW/common.json";

const mocks = vi.hoisted(() => ({
  vmRequests: { advise: vi.fn(), create: vi.fn() },
  resources: { listLxcOsImages: vi.fn(), listVmOsTemplates: vi.fn() },
  policies: { getUsernameRules: vi.fn(), checkUsername: vi.fn() },
  toast: { success: vi.fn(), error: vi.fn() },
  availabilityDraft: null,
  availabilityProps: null,
  translation: { t: (key) => key, i18n: { language: "zh-TW" } },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => mocks.translation }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "teacher" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../services/vmRequests", () => ({ VmRequestsService: mocks.vmRequests }));
vi.mock("../../../services/vmRequestAvailability", () => ({ VmRequestAvailabilityService: { windowAvailability: vi.fn() } }));
vi.mock("../../../services/gpu", () => ({ GpuService: { listOptions: vi.fn().mockResolvedValue([]) } }));
vi.mock("../../../services/templates", () => ({
  TemplatesService: { list: vi.fn().mockResolvedValue({ data: [] }), catalog: vi.fn().mockResolvedValue({ data: [] }) },
}));
vi.mock("../../../services/resources", () => ({ ResourcesService: mocks.resources }));
vi.mock("../../../services/quotas", () => ({ QuotasService: { getMyUsage: vi.fn().mockResolvedValue(null) } }));
vi.mock("../../../services/policies", () => ({ PoliciesService: mocks.policies }));
vi.mock("../../../components/AvailabilityPanel/AvailabilityPanel", () => ({
  default: (props) => { mocks.availabilityProps = props; mocks.availabilityDraft = props.draft; return null; },
}));

const { default: RequestFormPage } = await import("./RequestFormPage");
const { withQueryClient } = await import("../../../queries/testing");
const { LayoutContext } = await import("../../../layout/layoutContext");

/* AI 助手經這裡拿到表單（就地填入）與欄位當下的值 */
const layout = {
  requestForm: null,
  surface: null,
  value: {
    setCompactFooter: () => {},
    registerRequestForm: (form) => { layout.requestForm = form; },
    registerSurface: (_id, surface) => { layout.surface = surface; },
  },
};

/* TanStack Query 以 macrotask 批次通知，等一個 timer tick 再看畫面 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}
/* 沒有正向條件可等的負向斷言（不該發出某種查詢）：等到防抖期限真的過去
   為止再斷言，期限用 vi.waitFor 撐住，慢的環境不會提前結束。 */
async function waitPastDebounce() {
  const deadline = Date.now() + 350;
  await vi.waitFor(() => {
    expect(Date.now()).toBeGreaterThanOrEqual(deadline);
  });
  await flush();
}
async function renderForm() {
  await act(async () => root.render(withQueryClient(
    <LayoutContext.Provider value={layout.value}><RequestFormPage onBack={() => {}} /></LayoutContext.Provider>,
  )));
  await flush();
}

let host, root;
beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.availabilityDraft = null;
  mocks.availabilityProps = null;
  mocks.vmRequests.advise.mockResolvedValue({ resource_type: "vm" });
  mocks.vmRequests.create.mockResolvedValue({ id: "req-1" });
  mocks.resources.listLxcOsImages.mockResolvedValue([]);
  mocks.resources.listVmOsTemplates.mockResolvedValue([{ vmid: 9001, name: "ubuntu-24.04", node: "pve1", disk_gb: 20 }]);
  mocks.policies.getUsernameRules.mockResolvedValue({ max_length: 32, reserved_prefixes: [] });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

/* React 受控欄位要透過原生 setter 改值再丟事件，onChange 才收得到 */
function typeInto(element, value) {
  const proto = Object.getPrototypeOf(element);
  Object.getOwnPropertyDescriptor(proto, "value").set.call(element, value);
  element.dispatchEvent(new Event(element.tagName === "SELECT" ? "change" : "input", { bubbles: true }));
}

it("locks the submit button while the last-moment username check is still in flight", async () => {
  await renderForm();

  const button = (label) => [...host.querySelectorAll("button")].find((el) => el.textContent.includes(label));
  await act(async () => button("RequestFormPage.modeImmediate").click());
  await act(async () => typeInto(host.querySelector("select"), "vm:9001"));
  await act(async () => typeInto(host.querySelector('[data-field="hostname"] input'), "lab-01"));
  await act(async () => typeInto(host.querySelector('[data-field="password"] input'), "Passw0rd!"));
  await act(async () => typeInto(host.querySelector("textarea"), "course project for the network lab"));

  /* 帳號剛打完就送出：防抖中的即時檢查還沒回來，送出時要先補查 */
  let resolveCheck;
  mocks.policies.checkUsername.mockReturnValue(new Promise((resolve) => { resolveCheck = resolve; }));
  await act(async () => typeInto(host.querySelector('[data-field="username"] input'), "student"));

  const submit = host.querySelector('button[type="submit"][form="request-form"]');
  await act(async () => {
    host.querySelector("form#request-form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });

  /* 補查還在路上：送出鈕必須已經鎖住，否則連按兩下會送出兩張申請 */
  expect(mocks.policies.checkUsername).toHaveBeenCalledWith("student");
  expect(submit.disabled).toBe(true);

  await act(async () => resolveCheck({ violations: [] }));
  expect(mocks.vmRequests.create).toHaveBeenCalledTimes(1);
});

it("registers only getState for the AI assistant surface", async () => {
  await renderForm();
  expect(Object.keys(layout.surface)).toEqual(["getState"]);
  expect(layout.surface.getState()["request.hostname"].value).toBe("");
});

it("unlocks the submit button again when validation fails", async () => {
  await renderForm();
  const submit = host.querySelector('button[type="submit"][form="request-form"]');

  await act(async () => {
    host.querySelector("form#request-form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });

  expect(mocks.vmRequests.create).not.toHaveBeenCalled();
  expect(submit.disabled).toBe(false);
});

it("loads GPU options for a GPU template on its node once the OS is chosen", async () => {
  const { GpuService } = await import("../../../services/gpu");
  GpuService.listOptions.mockResolvedValue([{ mapping_id: "gpu-a", description: "H200", available_count: 1, device_count: 1 }]);
  mocks.resources.listVmOsTemplates.mockResolvedValue([{ vmid: 9002, name: "ubuntu-gpu", node: "pve2", disk_gb: 20 }]);
  await renderForm();

  const button = (label) => [...host.querySelectorAll("button")].find((el) => el.textContent.includes(label));
  await act(async () => button("RequestFormPage.modeImmediate").click());
  await act(async () => typeInto(host.querySelector("select"), "vm:9002"));
  await flush();
  await flush();

  /* 立即模式也帶時段：從現在起無期限，後續申請的預約才會反映在可用數量裡 */
  expect(GpuService.listOptions).toHaveBeenCalledWith(expect.objectContaining({
    node: "pve2", openEnded: true, startAt: expect.any(String),
  }));
  expect(Math.abs(new Date().getTime() - new Date(GpuService.listOptions.mock.calls.at(-1)[0].startAt).getTime()))
    .toBeLessThan(5 * 60_000);
  expect(host.querySelector('option[value="gpu-a"]')).toBeTruthy();
  expect(host.textContent).not.toContain("RequestFormPage.gpuRecalculatingHint");
  expect(host.textContent).not.toContain("RequestFormPage.noGpuAvailableHint");
});

it("offers a retry when an OS source fails and re-fetches only the list that has no data", async () => {
  mocks.resources.listLxcOsImages
    .mockRejectedValueOnce(new Error("500"))
    .mockResolvedValue([{ volid: "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst" }]);
  await renderForm();

  const retry = [...host.querySelectorAll("button")].find((el) => el.textContent.includes("RequestFormPage.retry"));
  expect(retry).toBeTruthy();
  expect(mocks.resources.listVmOsTemplates).toHaveBeenCalledTimes(1);

  await act(async () => retry.click());
  await flush();

  expect(mocks.resources.listLxcOsImages).toHaveBeenCalledTimes(2);
  expect(mocks.resources.listVmOsTemplates).toHaveBeenCalledTimes(1);
  expect([...host.querySelectorAll("button")].some((el) => el.textContent.includes("RequestFormPage.retry"))).toBe(false);
});

it("a teacher can send a scheduled request with no end date", async () => {
  const { VmRequestAvailabilityService } = await import("../../../services/vmRequestAvailability");
  await renderForm();

  await act(async () => typeInto(host.querySelector("select"), "vm:9001"));
  await act(async () => typeInto(host.querySelector('[data-field="hostname"] input'), "lab-01"));
  await act(async () => typeInto(host.querySelector('[data-field="password"] input'), "Passw0rd!"));
  mocks.policies.checkUsername.mockResolvedValue({ violations: [] });
  await act(async () => typeInto(host.querySelector('[data-field="username"] input'), "student"));
  await act(async () => typeInto(host.querySelector("textarea"), "long-running service for the research group"));
  /* datetime-local 吃本地時間的 YYYY-MM-DDTHH:mm */
  const start = new Date(Date.now() + 2 * 86_400_000);
  const pad = (n) => String(n).padStart(2, "0");
  const startLocal = `${start.getFullYear()}-${pad(start.getMonth() + 1)}-${pad(start.getDate())}T09:00`;
  await act(async () => typeInto(host.querySelector('[data-field="start_at"] input'), startLocal));

  const submitForm = async () => {
    await act(async () => {
      host.querySelector("form#request-form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();
  };

  /* 沒勾無期限：結束時間還是必填 */
  await submitForm();
  expect(mocks.vmRequests.create).not.toHaveBeenCalled();
  expect(host.querySelector('[data-field="end_at"]')).toBeTruthy();

  const noEnd = [...host.querySelectorAll("label")]
    .find((label) => label.textContent.includes("RequestFormPage.noEndDate"))
    .querySelector("input[type=checkbox]");
  await act(async () => noEnd.click());
  /* 無期限沒有結束時間可填，摘要寫明無期限 */
  expect(host.querySelector('[data-field="end_at"]')).toBeNull();
  expect(host.textContent).toContain("RequestFormPage.scheduledNoEndHint");
  expect(host.textContent).toContain("RequestFormPage.summaryNoEnd");

  await submitForm();

  const [windowDraft] = VmRequestAvailabilityService.windowAvailability.mock.calls.at(-1);
  expect(windowDraft.start_at).toBeTruthy();
  expect(windowDraft).not.toHaveProperty("end_at");
  expect(mocks.vmRequests.create).toHaveBeenCalledTimes(1);
  const [body] = mocks.vmRequests.create.mock.calls[0];
  expect(body.mode).toBe("scheduled");
  expect(body.start_at).toBe(windowDraft.start_at);
  expect(body).not.toHaveProperty("end_at");
});

/* gpus：一張卡、幾張卡，或依查詢參數回清單的函式 */
async function prepareGpuForm(gpus) {
  const { GpuService } = await import("../../../services/gpu");
  GpuService.listOptions.mockImplementation(async (params) => (
    typeof gpus === "function" ? gpus(params ?? {}) : [gpus].flat()
  ));
  mocks.resources.listVmOsTemplates.mockResolvedValue([
    { vmid: 9002, name: "ubuntu-gpu", node: "pve2", disk_gb: 20 },
    { vmid: 9003, name: "debian-gpu", node: "pve3", disk_gb: 20 },
  ]);
  mocks.policies.checkUsername.mockResolvedValue({ violations: [] });
  await renderForm();
  const button = (label) => [...host.querySelectorAll("button")].find((el) => el.textContent.includes(label));
  await act(async () => button("RequestFormPage.modeImmediate").click());
  await act(async () => typeInto(host.querySelector("select"), "vm:9002"));
  await flush();
  await flush();
  await act(async () => typeInto(host.querySelector('[data-field="hostname"] input'), "lab-01"));
  await act(async () => typeInto(host.querySelector('[data-field="password"] input'), "Passw0rd!"));
  await act(async () => typeInto(host.querySelector('[data-field="username"] input'), "student"));
  await act(async () => typeInto(host.querySelector("textarea"), "course project for the network lab"));
}

async function submitRequestForm() {
  await act(async () => {
    host.querySelector("form#request-form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await flush();
}

it("empty mdev catalog cannot be submitted as a raw GPU mapping", async () => {
  await prepareGpuForm({
    mapping_id: "gpu-empty",
    description: "H200",
    available_count: 1,
    device_count: 1,
    has_mdev: true,
    profiles: [],
  });

  expect(host.querySelector('option[value="gpu-empty"]').disabled).toBe(true);
  expect(host.textContent).toContain("RequestFormPage.noGpuAvailableHint");
  await submitRequestForm();
  expect(mocks.vmRequests.create).not.toHaveBeenCalled();
});

it("unknown mdev status with profiles cannot be submitted", async () => {
  await prepareGpuForm({
    mapping_id: "gpu-unknown",
    description: "H200",
    available_count: 1,
    device_count: 1,
    has_mdev: false,
    mdev_status: "unknown",
    profiles: [{ mdev_type: "nvidia-4", name: "H200-4C", vram_mb: 4096, creatable: true }],
  });

  expect(host.querySelector('option[value="gpu-unknown"]').disabled).toBe(true);
  await submitRequestForm();
  expect(mocks.vmRequests.create).not.toHaveBeenCalled();
});

/* ── vGPU 規格：畫面顯示、摘要、送出的值要是同一個 ──
   表單沒帶規格時，後端會以最大的規格預留顯存（一張 24 GB 的卡整張算成有人用）。 */
const vgpuCard = (id, creatable = { 4: true, 8: true, 24: true }) => ({
  mapping_id: id,
  description: `${id} description`,
  available_count: 6,
  device_count: 6,
  has_mdev: true,
  mdev_status: "mdev",
  /* 最小的刻意不放第一個：原生 select 對不到值時會顯示第一項，要分得出來 */
  profiles: [24, 8, 4].map((gb) => ({
    mdev_type: `${id}-${gb}`, name: `${id} ${gb}C`, vram_mb: gb * 1024, creatable: creatable[gb] === true,
  })),
});
const rawCard = (id) => ({
  mapping_id: id, description: `${id} description`, available_count: 1, device_count: 1,
  has_mdev: false, mdev_status: "passthrough", profiles: [],
});
const gpuSelect = () => host.querySelector('[data-field="gpu_mapping_id"] select');
const profileSelect = () => [...host.querySelectorAll("label")]
  .find((label) => label.textContent.includes("RequestFormPage.vgpuSpecLabel"))
  ?.parentElement.querySelector("select");
const summaryText = () => host.querySelector('[data-guide="request-summary"]').textContent;
const pickGpu = async (id) => { await act(async () => typeInto(gpuSelect(), id)); await flush(); };
const pickProfile = async (type) => { await act(async () => typeInto(profileSelect(), type)); await flush(); };
const createdBody = () => {
  expect(mocks.vmRequests.create).toHaveBeenCalledTimes(1);
  return mocks.vmRequests.create.mock.calls[0][0];
};

it("submits the smallest vGPU profile that the form preselected", async () => {
  await prepareGpuForm(vgpuCard("gpu-a"));
  await pickGpu("gpu-a");

  expect(profileSelect().value).toBe("gpu-a-4");
  expect(summaryText()).toContain("gpu-a 4C — 4 GB");
  expect(layout.surface.getState()["request.vgpu"].value).toBe("gpu-a-4");
  await submitRequestForm();

  expect(createdBody()).toMatchObject({ gpu_mapping_id: "gpu-a", gpu_mdev_profile: "gpu-a-4" });
});

it("submits the preselected vGPU profile for a scheduled request too", async () => {
  const { GpuService } = await import("../../../services/gpu");
  const { VmRequestAvailabilityService } = await import("../../../services/vmRequestAvailability");
  await prepareGpuForm(vgpuCard("gpu-a"));
  await act(async () => [...host.querySelectorAll("button")]
    .find((el) => el.textContent.includes("RequestFormPage.modeScheduled")).click());
  /* 切到預約模式會重抓清單：等 gpu-a 這個選項真的出現再選，否則選擇會落空 */
  await flush();
  await vi.waitFor(() => {
    expect(gpuSelect()?.querySelector('option[value="gpu-a"]')).toBeTruthy();
  });
  /* 先選卡再選時段：清單會依時段重查一次，預設規格要留著 */
  await pickGpu("gpu-a");
  expect(gpuSelect().value).toBe("gpu-a");
  const pad = (n) => String(n).padStart(2, "0");
  const localDay = (days) => {
    const date = new Date(Date.now() + days * 86_400_000);
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T09:00`;
  };
  await act(async () => typeInto(host.querySelector('[data-field="start_at"] input'), localDay(2)));
  await act(async () => typeInto(host.querySelector('[data-field="end_at"] input'), localDay(5)));
  /* 防抖 300ms：等清單真的帶 endAt 重查過，不用固定等待時間 */
  await vi.waitFor(() => {
    expect(GpuService.listOptions).toHaveBeenCalledWith(
      expect.objectContaining({ endAt: expect.any(String) }),
    );
  });
  /* waitFor 一看到呼叫就回來，查詢結果還沒落進畫面：等規格下拉真的選到預設規格 */
  await vi.waitFor(() => {
    expect(profileSelect()?.value).toBe("gpu-a-4");
  });
  expect(GpuService.listOptions).toHaveBeenLastCalledWith(expect.objectContaining({ endAt: expect.any(String) }));
  /* 月曆草稿與送出前的時段檢查都要帶規格，否則選點不會依規格篩節點 */
  expect(mocks.availabilityDraft).toMatchObject({
    gpu_mapping_id: "gpu-a", gpu_mdev_profile: "gpu-a-4",
  });
  await submitRequestForm();
  expect(VmRequestAvailabilityService.windowAvailability).toHaveBeenCalled();
  expect(VmRequestAvailabilityService.windowAvailability.mock.calls.at(-1)[0])
    .toMatchObject({ gpu_mapping_id: "gpu-a", gpu_mdev_profile: "gpu-a-4" });
  expect(createdBody()).toMatchObject({
    mode: "scheduled", gpu_mapping_id: "gpu-a", gpu_mdev_profile: "gpu-a-4",
  });
});

it("submits the vGPU profile the user picked, not the default", async () => {
  await prepareGpuForm(vgpuCard("gpu-a"));
  await pickGpu("gpu-a");
  await pickProfile("gpu-a-8");

  expect(profileSelect().value).toBe("gpu-a-8");
  expect(summaryText()).toContain("gpu-a 8C — 8 GB");
  await submitRequestForm();
  expect(createdBody().gpu_mdev_profile).toBe("gpu-a-8");
});

it("replaces the profile when the GPU is changed and drops it when the GPU is cleared", async () => {
  await prepareGpuForm([vgpuCard("gpu-a"), vgpuCard("gpu-b"), rawCard("gpu-raw")]);

  await pickGpu("gpu-a");
  await pickProfile("gpu-a-8");
  await pickGpu("gpu-b");
  expect(profileSelect().value).toBe("gpu-b-4");
  expect(summaryText()).toContain("gpu-b 4C — 4 GB");

  await pickGpu("__none__");
  expect(profileSelect()).toBeUndefined();
  expect(summaryText()).not.toContain("RequestFormPage.vgpuSpecLabel");

  /* 直通卡沒有規格：不帶欄位 */
  await pickGpu("gpu-raw");
  await submitRequestForm();
  const body = createdBody();
  expect(body.gpu_mapping_id).toBe("gpu-raw");
  expect(body).not.toHaveProperty("gpu_mdev_profile");
});

/* 換到另一個節點的範本會重查清單，那邊建不出 4 GB 的規格 */
const smallProfileGoneOnPve3 = ({ node }) => [
  vgpuCard("gpu-a", node === "pve3" ? { 8: true, 24: true } : undefined),
];

it("moves the preselected profile to the smallest one left when the list no longer offers it", async () => {
  await prepareGpuForm(smallProfileGoneOnPve3);
  await pickGpu("gpu-a");
  expect(profileSelect().value).toBe("gpu-a-4");

  await act(async () => typeInto(host.querySelector("select"), "vm:9003"));
  await flush();
  await flush();

  /* 卡還能用，只換掉表單自己帶入的規格 */
  expect(gpuSelect().value).toBe("gpu-a");
  expect(profileSelect().value).toBe("gpu-a-8");
  await submitRequestForm();
  expect(createdBody()).toMatchObject({ gpu_mapping_id: "gpu-a", gpu_mdev_profile: "gpu-a-8" });
});

it("never swaps a profile the user picked for another one", async () => {
  await prepareGpuForm(smallProfileGoneOnPve3);
  await pickGpu("gpu-a");
  await pickProfile("gpu-a-8");
  await pickProfile("gpu-a-4");

  await act(async () => typeInto(host.querySelector("select"), "vm:9003"));
  await flush();
  await flush();

  expect(gpuSelect().value).toBe("__none__");
  await submitRequestForm();
  expect(mocks.vmRequests.create).not.toHaveBeenCalled();
});

it("stops the submit when the shown profile was taken in the meantime, then refreshes the list", async () => {
  let taken = false;
  await prepareGpuForm(() => [vgpuCard("gpu-a", taken ? { 8: true, 24: true } : undefined)]);
  await pickGpu("gpu-a");
  taken = true;
  await submitRequestForm();

  /* 畫面上是 4 GB，不能默默改送別的規格 */
  expect(mocks.vmRequests.create).not.toHaveBeenCalled();
  await flush();
  expect(profileSelect().value).toBe("gpu-a-8");

  await submitRequestForm();
  expect(createdBody().gpu_mdev_profile).toBe("gpu-a-8");
});

it("does not submit without a profile when the card turns out to be a vGPU card at the last check", async () => {
  let switched = false;
  await prepareGpuForm(() => [switched ? vgpuCard("gpu-a") : rawCard("gpu-a")]);
  await pickGpu("gpu-a");
  switched = true;
  await submitRequestForm();

  expect(mocks.vmRequests.create).not.toHaveBeenCalled();
  await flush();
  expect(profileSelect().value).toBe("gpu-a-4");
  await submitRequestForm();
  expect(createdBody().gpu_mdev_profile).toBe("gpu-a-4");
});

it("gives the GPU suggested by the assistant its own profile, not the previous card's", async () => {
  await prepareGpuForm([vgpuCard("gpu-a"), vgpuCard("gpu-b")]);
  await pickGpu("gpu-a");
  await pickProfile("gpu-a-8");

  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "vm", vm_template_id: 9002, gpu_mapping_id: "gpu-b", mode: "immediate",
  }));
  await flush();

  expect(gpuSelect().value).toBe("gpu-b");
  expect(profileSelect().value).toBe("gpu-b-4");
  await submitRequestForm();
  expect(createdBody()).toMatchObject({ gpu_mapping_id: "gpu-b", gpu_mdev_profile: "gpu-b-4" });
});

it("keeps a datetime-local value whose year is not four digits", async () => {
  await renderForm();
  const start = host.querySelector('[data-field="start_at"] input');
  await act(async () => typeInto(start, "0002-12-28T09:00"));
  expect(start.value).toBe("0002-12-28T09:00");
});

it("does not flatten an AI start time on today back to midnight", async () => {
  await renderForm();
  const todayMidnight = new Date();
  todayMidnight.setHours(0, 0, 0, 0);
  const tomorrowEnd = new Date(Date.now() + 86_400_000);
  tomorrowEnd.setHours(23, 59, 59, 0);
  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "vm",
    vm_template_id: 9001,
    mode: "scheduled",
    start_at: todayMidnight.toISOString(),
    end_at: tomorrowEnd.toISOString(),
  }));
  await flush();

  const pad = (n) => String(n).padStart(2, "0");
  const midnightLocal = `${todayMidnight.getFullYear()}-${pad(todayMidnight.getMonth() + 1)}-${pad(todayMidnight.getDate())}T00:00`;
  expect(host.querySelector('[data-field="start_at"] input').value).not.toBe(midnightLocal);
  expect(new Date(layout.surface.getState()["request.start_at"].value).getTime())
    .toBeGreaterThanOrEqual(Date.now() - 60_000);
});

it("does not ask for a password when a teacher picks a VM template the platform cannot set one on", async () => {
  const { TemplatesService } = await import("../../../services/templates");
  TemplatesService.list.mockResolvedValue({ data: [{
    id: "tpl-vm-nopw", pve_vmid: 9001, name: "ubuntu-no-cloudinit",
    resource_type: "qemu", status: "ready", version: 1, password_settable: false,
  }] });
  await renderForm();

  await act(async () => typeInto(host.querySelector("select"), "vm:9001"));

  expect(host.textContent).toContain("RequestFormPage.templatePasswordKept");
  expect(host.querySelector('[data-field="password"] input')).toBeNull();
});

const LXC_IMAGE = "local:vztmpl/ubuntu-24.04-standard_24.04-1_amd64.tar.zst";
async function prepareLxcTemplateForm() {
  const { TemplatesService } = await import("../../../services/templates");
  TemplatesService.list.mockResolvedValue({ data: [{
    id: "tpl-nginx", pve_vmid: 9101, name: "nginx-app", resource_type: "lxc",
    status: "ready", version: 1, password_settable: true,
    default_cores: 2, default_memory: 2048, default_disk: 8,
  }] });
  mocks.resources.listLxcOsImages.mockResolvedValue([{ volid: LXC_IMAGE }]);
  await renderForm();
  await act(async () => typeInto(host.querySelector("select"), `img:${LXC_IMAGE}`));
  await flush();
  expect(layout.surface.getState()["request.os"].value).toBe(LXC_IMAGE);
}

it("applies an AI LXC template pick for a teacher by pve_vmid", async () => {
  await prepareLxcTemplateForm();

  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "lxc", lxc_template_id: 9101, lxc_os_image: "", mode: "scheduled",
  }));
  await flush();

  expect(host.querySelector("select").value).toBe("tpl:tpl-nginx");
  expect(layout.surface.getState()["request.os"].value).toBe("tpl-nginx");
});

it("sends the selected LXC template id to the assistant context", async () => {
  await prepareLxcTemplateForm();

  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "lxc", lxc_template_id: 9101, lxc_os_image: "", mode: "scheduled",
  }));
  await flush();

  /* 選了容器範本時 ostemplate 已清空，lxc_template_id 才是快照裡的已選範本 */
  const context = layout.requestForm.getContext();
  expect(context.lxc_template_id).toBe(9101);
  expect(context.lxc_os_image).toBeNull();
});

function dateStrFor(offsetDays) {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function availabilityRun(startOffset, days = 3) {
  return {
    days: Array.from({ length: days }, (_, i) => ({
      date: dateStrFor(startOffset + i),
      slots: [{ status: "available" }],
    })),
  };
}

function localDateStr(value) {
  const d = new Date(value);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

it("waits for availability of the new spec before picking a duration from AI prefill", async () => {
  await renderForm();
  expect(mocks.availabilityProps?.onDataChange).toBeTypeOf("function");

  /* 先以預設小規格載入舊資料：連續三天可用，從十天後開始 */
  await act(async () => mocks.availabilityProps.onDataChange(availabilityRun(10)));
  await flush();

  /* 同批把規格改大並帶待選天數：面板的作廢通知還沒送到時，
     不能先拿舊規格的資料挑完並清掉待選天數 */
  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "vm", vm_template_id: 9001, mode: "scheduled",
    cores: 8, memory_mb: 16384, disk_gb: 40, duration_days: 3,
  }));
  await flush();
  expect(layout.surface.getState()["request.start_at"].value).toBe("");

  await act(async () => mocks.availabilityProps.onDataChange(null));
  await flush();
  expect(layout.surface.getState()["request.start_at"].value).toBe("");

  /* 新規格的資料回來後才依新資料挑：連續三天可用，從二十天後開始 */
  await act(async () => mocks.availabilityProps.onDataChange(availabilityRun(20)));
  await flush();
  expect(localDateStr(layout.surface.getState()["request.start_at"].value)).toBe(dateStrFor(20));
});

it("picks a 14-calendar-day duration from today without moving the start to midnight", async () => {
  /* 2027-01-04 14:00：今天還有時段，14 天的時段應是 1/4～1/17，
     開始時間要是現在而非 00:00，否則低於欄位的 min 會擋下送出 */
  vi.useFakeTimers({ toFake: ["Date"], now: new Date(2027, 0, 4, 14, 0, 0) });
  try {
    await renderForm();
    await act(async () => layout.requestForm.applyPrefill({
      resource_type: "vm", vm_template_id: 9001, mode: "scheduled", duration_days: 14,
    }));
    await flush();
    await act(async () => mocks.availabilityProps.onDataChange(availabilityRun(0, 15)));
    await flush();

    const request = layout.surface.getState();
    expect(new Date(request["request.start_at"].value).getTime())
      .toBeGreaterThanOrEqual(new Date(2027, 0, 4, 14, 0, 0).getTime());
    expect(localDateStr(request["request.end_at"].value)).toBe("2027-01-17");
  } finally {
    vi.useRealTimers();
  }
});

it("does not pick a duration that crosses a day with one unavailable hour", async () => {
  function dayWithBlockedHour(offset, blockedHour) {
    return {
      date: dateStrFor(offset),
      slots: Array.from({ length: 24 }, (_, hour) => {
        const start = new Date(`${dateStrFor(offset)}T${String(hour).padStart(2, "0")}:00:00`);
        const blocked = hour === blockedHour;
        return {
          hour,
          start_at: start.toISOString(),
          end_at: new Date(start.getTime() + 3_600_000).toISOString(),
          feasible: !blocked,
          status: blocked ? "unavailable" : "available",
        };
      }),
    };
  }
  /* 中間一天（第 11 天）有一小時額滿：整天不能算可用，
     3 天的時段要從後面連續三天（第 12 天起）挑，不能跨過去 */
  const data = {
    days: [10, 11, 12, 13, 14].map((offset) => dayWithBlockedHour(offset, offset === 11 ? 12 : -1)),
  };

  await renderForm();
  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "vm", vm_template_id: 9001, mode: "scheduled",
    cores: 8, memory_mb: 16384, disk_gb: 40, duration_days: 3,
  }));
  await flush();

  await act(async () => mocks.availabilityProps.onDataChange(data));
  await flush();
  expect(localDateStr(layout.surface.getState()["request.start_at"].value)).toBe(dateStrFor(12));
});

it("clears the previous image when an AI LXC template pick cannot be matched", async () => {
  await prepareLxcTemplateForm();

  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "lxc", lxc_template_id: 9999, lxc_os_image: "", mode: "scheduled",
  }));
  await flush();

  expect(host.querySelector("select").value).toBe("");
  expect(layout.surface.getState()["request.os"].value).toBe("");
});

it("clears scheduled_no_end when an AI prefill brings a finite period", async () => {
  await renderForm();
  const noEndCheckbox = () => [...host.querySelectorAll("label")]
    .find((label) => label.textContent.includes("RequestFormPage.noEndDate"))
    .querySelector("input[type=checkbox]");

  await act(async () => noEndCheckbox().click());
  expect(noEndCheckbox().checked).toBe(true);
  expect(host.querySelector('[data-field="end_at"]')).toBeNull();

  const start = new Date(Date.now() + 2 * 86_400_000);
  start.setHours(9, 0, 0, 0);
  const end = new Date(Date.now() + 16 * 86_400_000);
  end.setHours(23, 59, 59, 0);
  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "vm",
    vm_template_id: 9001,
    mode: "scheduled",
    start_at: start.toISOString(),
    end_at: end.toISOString(),
  }));
  await flush();

  expect(noEndCheckbox().checked).toBe(false);
  expect(host.querySelector('[data-field="end_at"]')).toBeTruthy();

  /* 只帶天數、還沒挑到時段時也要先取消無期限 */
  await act(async () => noEndCheckbox().click());
  expect(noEndCheckbox().checked).toBe(true);
  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "vm", vm_template_id: 9001, mode: "scheduled", duration_days: 14,
  }));
  await flush();
  expect(noEndCheckbox().checked).toBe(false);
});

it("keeps the AI GPU suggestion while the VM template list is still loading", async () => {
  const { GpuService } = await import("../../../services/gpu");
  const { TemplatesService } = await import("../../../services/templates");
  TemplatesService.list.mockResolvedValue({ data: [] });
  GpuService.listOptions.mockImplementation(async () => [vgpuCard("gpu-b")]);
  let resolveVmTemplates;
  mocks.resources.listVmOsTemplates.mockReturnValue(new Promise((resolve) => {
    resolveVmTemplates = resolve;
  }));

  await act(async () => root.render(withQueryClient(
    <LayoutContext.Provider value={layout.value}>
      <RequestFormPage
        onBack={() => {}}
        initialPrefill={{ resource_type: "vm", vm_template_id: 9002, gpu_mapping_id: "gpu-b", mode: "immediate" }}
      />
    </LayoutContext.Provider>,
  )));
  await flush();
  await flush();
  /* VM 清單還沒回來時 GPU 區塊尚未出現，建議不能在這時被判定丟掉 */
  expect(gpuSelect()).toBeNull();

  await act(async () => resolveVmTemplates([
    { vmid: 9002, name: "ubuntu-24-GPU", node: "pve2", disk_gb: 20 },
  ]));
  await flush();
  await flush();
  await flush();

  expect(gpuSelect().value).toBe("gpu-b");
  expect(profileSelect().value).toBe("gpu-b-4");
});

it("marks the form as AI-prefilled when the assistant fills it in place", async () => {
  await renderForm();
  expect(host.textContent).not.toContain("RequestFormPage.aiPrefillNotice");

  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "vm", vm_template_id: 9001, mode: "scheduled",
  }));
  await flush();

  expect(host.textContent).toContain("RequestFormPage.aiPrefillNotice");
});

it("requires an end time in immediate mode when no-end is unchecked", async () => {
  await renderForm();
  const button = (label) => [...host.querySelectorAll("button")].find((el) => el.textContent.includes(label));
  await act(async () => button("RequestFormPage.modeImmediate").click());
  await act(async () => typeInto(host.querySelector("select"), "vm:9001"));
  await act(async () => typeInto(host.querySelector('[data-field="hostname"] input'), "lab-01"));
  await act(async () => typeInto(host.querySelector('[data-field="password"] input'), "Passw0rd!"));
  mocks.policies.checkUsername.mockResolvedValue({ violations: [] });
  await act(async () => typeInto(host.querySelector('[data-field="username"] input'), "student"));
  await act(async () => typeInto(host.querySelector("textarea"), "course project for the network lab"));

  const noEnd = [...host.querySelectorAll("label")]
    .find((label) => label.textContent.includes("RequestFormPage.noEndDate"))
    .querySelector("input[type=checkbox]");
  await act(async () => noEnd.click());
  expect(host.querySelector('[data-field="end_at"]')).toBeTruthy();

  await submitRequestForm();
  /* 取消無期限卻沒填結束時間：不能以無期限送出，要先補結束時間 */
  expect(mocks.vmRequests.create).not.toHaveBeenCalled();
  expect(host.textContent).toContain("RequestFormPage.msgEndRequired");
});

it("rechecks an immediate GPU with a now-based open-ended window before submitting", async () => {
  const { GpuService } = await import("../../../services/gpu");
  await prepareGpuForm(vgpuCard("gpu-a"));
  await pickGpu("gpu-a");
  await submitRequestForm();

  expect(mocks.vmRequests.create).toHaveBeenCalledTimes(1);
  /* 送出前複查是最後一次 listOptions：必須帶從現在起無期限的時段 */
  const lastParams = GpuService.listOptions.mock.calls.at(-1)[0];
  expect(lastParams).toMatchObject({ openEnded: true, node: "pve2" });
  expect(lastParams.startAt).toBeTruthy();
  expect(Math.abs(new Date().getTime() - new Date(lastParams.startAt).getTime())).toBeLessThan(5 * 60_000);
});

it("queries immediate GPU options with end_at instead of open-ended when a finite end is set", async () => {
  const { GpuService } = await import("../../../services/gpu");
  await prepareGpuForm(vgpuCard("gpu-a"));
  const noEnd = [...host.querySelectorAll("label")]
    .find((label) => label.textContent.includes("RequestFormPage.noEndDate"))
    .querySelector("input[type=checkbox]");
  await act(async () => noEnd.click());
  const end = new Date(Date.now() + 3 * 86_400_000);
  const pad = (n) => String(n).padStart(2, "0");
  await act(async () => typeInto(
    host.querySelector('[data-field="end_at"] input'),
    `${end.getFullYear()}-${pad(end.getMonth() + 1)}-${pad(end.getDate())}T09:00`,
  ));
  /* 有結束時間時也要等防抖時間過了才會重查：等查詢真的帶 endAt 來 */
  await vi.waitFor(() => {
    const lastParams = GpuService.listOptions.mock.calls.at(-1)?.[0];
    expect(lastParams?.endAt).toBeTruthy();
    expect(lastParams?.openEnded).toBeUndefined();
  });
  await flush();
  await flush();

  const lastParams = GpuService.listOptions.mock.calls.at(-1)[0];
  expect(lastParams.endAt).toBeTruthy();
  expect(lastParams.openEnded).toBeUndefined();
});

it("keeps the selected GPU while an immediate end time is typed digit by digit", async () => {
  const { GpuService } = await import("../../../services/gpu");
  await prepareGpuForm((params) => {
    if (params.endAt && params.startAt && new Date(params.endAt) <= new Date(params.startAt)) {
      throw new Error("gpu.endNotAfterStart");
    }
    return [rawCard("gpu-a")];
  });
  await pickGpu("gpu-a");
  expect(gpuSelect().value).toBe("gpu-a");

  const noEnd = [...host.querySelectorAll("label")]
    .find((label) => label.textContent.includes("RequestFormPage.noEndDate"))
    .querySelector("input[type=checkbox]");
  await act(async () => noEnd.click());

  const hasInvalidWindowCall = () => GpuService.listOptions.mock.calls
    .some(([params]) => params?.endAt && params?.startAt
      && new Date(params.endAt) <= new Date(params.startAt));

  for (const value of ["0002-06-20T09:00", "0020-06-20T09:00", "0202-06-20T09:00"]) {
    await act(async () => typeInto(host.querySelector('[data-field="end_at"] input'), value));
    await waitPastDebounce();
    expect(gpuSelect().value).toBe("gpu-a");
    expect(hasInvalidWindowCall()).toBe(false);
  }

  const end = new Date(Date.now() + 3 * 86_400_000);
  const pad = (n) => String(n).padStart(2, "0");
  const callsBeforeValidEnd = GpuService.listOptions.mock.calls.length;
  await act(async () => typeInto(
    host.querySelector('[data-field="end_at"] input'),
    `${end.getFullYear()}-${pad(end.getMonth() + 1)}-${pad(end.getDate())}T09:00`,
  ));
  /* 合法的結束時間也要等防抖：防抖時間內不應立刻重查 */
  await flush();
  expect(GpuService.listOptions.mock.calls.length).toBe(callsBeforeValidEnd);
  /* 等查詢真的帶合法的結束時間來 */
  await vi.waitFor(() => {
    const lastParams = GpuService.listOptions.mock.calls.at(-1)?.[0];
    expect(lastParams?.endAt).toBeTruthy();
    expect(lastParams?.openEnded).toBeUndefined();
    expect(new Date(lastParams.endAt).getTime()).toBeGreaterThan(new Date(lastParams.startAt).getTime());
  });
  await flush();
  expect(gpuSelect().value).toBe("gpu-a");
  const lastParams = GpuService.listOptions.mock.calls.at(-1)[0];
  expect(lastParams.endAt).toBeTruthy();
  expect(lastParams.openEnded).toBeUndefined();
  expect(new Date(lastParams.endAt).getTime()).toBeGreaterThan(new Date(lastParams.startAt).getTime());
});

it("does not clear the selected GPU when a valid-window GPU query fails", async () => {
  const { GpuService } = await import("../../../services/gpu");
  await prepareGpuForm((params) => {
    if (params.endAt) throw new Error("500");
    return [rawCard("gpu-a")];
  });
  await pickGpu("gpu-a");
  expect(gpuSelect().value).toBe("gpu-a");

  const noEnd = [...host.querySelectorAll("label")]
    .find((label) => label.textContent.includes("RequestFormPage.noEndDate"))
    .querySelector("input[type=checkbox]");
  await act(async () => noEnd.click());
  const end = new Date(Date.now() + 3 * 86_400_000);
  const pad = (n) => String(n).padStart(2, "0");
  await act(async () => typeInto(
    host.querySelector('[data-field="end_at"] input'),
    `${end.getFullYear()}-${pad(end.getMonth() + 1)}-${pad(end.getDate())}T09:00`,
  ));
  /* 等帶結束時間的查詢真的發出並失敗，再看表單狀態 */
  await vi.waitFor(() => {
    expect(GpuService.listOptions.mock.calls.at(-1)?.[0]?.endAt).toBeTruthy();
  });
  await flush();
  await flush();

  /* 清單是空的時下拉沒有 gpu-a 這個選項，DOM 值會退回第一項；
     查詢失敗不能清掉表單裡的選擇，要看表單狀態本身 */
  expect(layout.surface.getState()["request.gpu"].value).toBe("gpu-a");
});

it("does not query GPU with an end before the start in scheduled mode", async () => {
  const { GpuService } = await import("../../../services/gpu");
  await prepareGpuForm((params) => {
    if (params.endAt && params.startAt && new Date(params.endAt) <= new Date(params.startAt)) {
      throw new Error("gpu.endNotAfterStart");
    }
    return [rawCard("gpu-a")];
  });
  await pickGpu("gpu-a");
  await act(async () => [...host.querySelectorAll("button")]
    .find((el) => el.textContent.includes("RequestFormPage.modeScheduled")).click());
  await flush();

  const pad = (n) => String(n).padStart(2, "0");
  const localDay = (days) => {
    const date = new Date(Date.now() + days * 86_400_000);
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T09:00`;
  };
  await act(async () => typeInto(host.querySelector('[data-field="start_at"] input'), localDay(5)));
  await act(async () => typeInto(host.querySelector('[data-field="end_at"] input'), localDay(2)));
  await waitPastDebounce();
  expect(gpuSelect().value).toBe("gpu-a");
  expect(GpuService.listOptions.mock.calls.some(([params]) => params?.endAt
    && params?.startAt && new Date(params.endAt) <= new Date(params.startAt))).toBe(false);

  await act(async () => typeInto(host.querySelector('[data-field="end_at"] input'), localDay(7)));
  /* 等查詢真的帶合法的結束時間來 */
  await vi.waitFor(() => {
    const lastParams = GpuService.listOptions.mock.calls.at(-1)?.[0];
    expect(lastParams?.endAt).toBeTruthy();
    expect(new Date(lastParams.endAt).getTime()).toBeGreaterThan(new Date(lastParams.startAt).getTime());
  });
  await flush();
  expect(gpuSelect().value).toBe("gpu-a");
  const lastParams = GpuService.listOptions.mock.calls.at(-1)[0];
  expect(new Date(lastParams.endAt).getTime()).toBeGreaterThan(new Date(lastParams.startAt).getTime());
});

it("sends the LXC template_id in the scheduled window check and calendar draft", async () => {
  const { TemplatesService } = await import("../../../services/templates");
  const { VmRequestAvailabilityService } = await import("../../../services/vmRequestAvailability");
  TemplatesService.list.mockResolvedValue({ data: [{
    id: "tpl-nginx", pve_vmid: 9101, name: "nginx-app", resource_type: "lxc",
    status: "ready", version: 1, password_settable: true,
    default_cores: 2, default_memory: 2048, default_disk: 8,
  }] });
  await renderForm();
  await act(async () => typeInto(host.querySelector("select"), "tpl:tpl-nginx"));
  await flush();

  /* 月曆草稿：LXC 克隆只能放在範本所屬連線，預檢要帶 template_id 才能被限制 */
  expect(mocks.availabilityDraft).toMatchObject({ resource_type: "lxc", template_id: 9101 });
  expect(mocks.availabilityDraft.ostemplate).toBeUndefined();

  await act(async () => typeInto(host.querySelector('[data-field="hostname"] input'), "lab-01"));
  await act(async () => typeInto(host.querySelector('[data-field="password"] input'), "Passw0rd!"));
  await act(async () => typeInto(host.querySelector("textarea"), "course project for the network lab"));
  const pad = (n) => String(n).padStart(2, "0");
  const localDay = (days) => {
    const date = new Date(Date.now() + days * 86_400_000);
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T09:00`;
  };
  await act(async () => typeInto(host.querySelector('[data-field="start_at"] input'), localDay(2)));
  await act(async () => typeInto(host.querySelector('[data-field="end_at"] input'), localDay(5)));
  await submitRequestForm();

  const [windowDraft] = VmRequestAvailabilityService.windowAvailability.mock.calls.at(-1);
  expect(windowDraft).toMatchObject({ resource_type: "lxc", template_id: 9101 });
  expect(windowDraft.ostemplate).toBeUndefined();
  expect(mocks.vmRequests.create).toHaveBeenCalledTimes(1);
  expect(mocks.vmRequests.create.mock.calls[0][0]).toMatchObject({ template_id: 9101 });
});

it("tells an immediate submitter the request was auto-approved instead of waiting for review", async () => {
  await renderForm();
  const button = (label) => [...host.querySelectorAll("button")].find((el) => el.textContent.includes(label));
  await act(async () => button("RequestFormPage.modeImmediate").click());
  await act(async () => typeInto(host.querySelector("select"), "vm:9001"));
  await act(async () => typeInto(host.querySelector('[data-field="hostname"] input'), "lab-01"));
  await act(async () => typeInto(host.querySelector('[data-field="password"] input'), "Passw0rd!"));
  mocks.policies.checkUsername.mockResolvedValue({ violations: [] });
  await act(async () => typeInto(host.querySelector('[data-field="username"] input'), "student"));
  await act(async () => typeInto(host.querySelector("textarea"), "course project for the network lab"));
  await submitRequestForm();

  expect(mocks.vmRequests.create).toHaveBeenCalledTimes(1);
  expect(mocks.toast.success).toHaveBeenCalledWith("RequestFormPage.submitSuccessImmediate");
});

it("keeps the review-pending message for a scheduled submit", async () => {
  await renderForm();
  await act(async () => typeInto(host.querySelector("select"), "vm:9001"));
  await act(async () => typeInto(host.querySelector('[data-field="hostname"] input'), "lab-01"));
  await act(async () => typeInto(host.querySelector('[data-field="password"] input'), "Passw0rd!"));
  mocks.policies.checkUsername.mockResolvedValue({ violations: [] });
  await act(async () => typeInto(host.querySelector('[data-field="username"] input'), "student"));
  await act(async () => typeInto(host.querySelector("textarea"), "course project for the network lab"));
  const pad = (n) => String(n).padStart(2, "0");
  const localDay = (days) => {
    const date = new Date(Date.now() + days * 86_400_000);
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T09:00`;
  };
  await act(async () => typeInto(host.querySelector('[data-field="start_at"] input'), localDay(2)));
  await act(async () => typeInto(host.querySelector('[data-field="end_at"] input'), localDay(5)));
  await submitRequestForm();

  expect(mocks.vmRequests.create).toHaveBeenCalledTimes(1);
  expect(mocks.toast.success).toHaveBeenCalledWith("RequestFormPage.submitSuccess");
});

it("renders the AI prefill notice as a direct child of the scroll container", async () => {
  await renderForm();
  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "vm", vm_template_id: 9001, mode: "scheduled",
  }));
  await flush();

  const form = host.querySelector("form#request-form");
  /* 不再有沒有樣式的包覆層：表單直接掛在捲動區，.formScroll 的 gap 才作用在提示與表單之間 */
  expect(form.parentElement.className).toContain("formScroll");
  expect(form.previousElementSibling).toBeTruthy();
  expect(form.parentElement.children).toContain(form);
});

it("shows the configured username length range instead of a hard-coded lower bound", async () => {
  mocks.policies.getUsernameRules.mockResolvedValue({
    min_length: 3, max_length: 16, reserved_prefixes: [],
  });
  mocks.policies.checkUsername.mockResolvedValue({
    violations: [{ code: "LNX_FORMAT", severity: "error", message: "fallback" }],
  });
  const originalT = mocks.translation.t;
  /* 只讓 UsernamePolicy 訊息依真實 zh-TW 語系檔插值，其餘 key 仍回傳 key 本身 */
  mocks.translation.t = (key, vars = {}) => {
    if (!key.startsWith("common:UsernamePolicy.")) return key;
    const template = zhTWCommon[key.slice("common:".length)];
    return template
      ? template.replace(/\{\{(\w+)\}\}/g, (_, name) => String(vars[name] ?? ""))
      : key;
  };
  try {
    await renderForm();
    await act(async () => typeInto(host.querySelector("select"), "vm:9001"));
    await act(async () => typeInto(host.querySelector('[data-field="username"] input'), "ab"));
    /* 即時檢查防抖 300ms：等檢查真的被呼叫並回來再看畫面 */
    await vi.waitFor(() => {
      expect(mocks.policies.checkUsername.mock.calls.some(([name]) => name === "ab")).toBe(true);
    });
    await flush();
    await flush();

    expect(host.textContent).toContain("3–16");
    expect(host.textContent).not.toContain("1–16");
  } finally {
    mocks.translation.t = originalT;
  }
});
