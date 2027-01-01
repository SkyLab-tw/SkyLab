// @vitest-environment happy-dom
/*
 * 申請表單的未儲存攔截：填了一半就離開會整張丟掉，所以「有沒有填」要回報給
 * 全站的 UnsavedChangesContext，返回與取消也先經同一個確認；送出成功後不再問。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  setDirty: vi.fn(),
  confirmLeave: vi.fn(),
  vmRequests: { advise: vi.fn(), create: vi.fn() },
  toast: { success: vi.fn(), error: vi.fn() },
  translation: { t: (key) => key, i18n: { language: "zh-TW" } },
}));
mocks.unsaved = { setDirty: mocks.setDirty, confirmLeave: mocks.confirmLeave };

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => mocks.translation }));
vi.mock("../../../contexts/UnsavedChangesContext", () => ({ useUnsavedChangesOptional: () => mocks.unsaved }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "teacher" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../services/vmRequests", () => ({ VmRequestsService: mocks.vmRequests }));
vi.mock("../../../services/vmRequestAvailability", () => ({ VmRequestAvailabilityService: { windowAvailability: vi.fn() } }));
vi.mock("../../../services/gpu", () => ({ GpuService: { listOptions: vi.fn().mockResolvedValue([]) } }));
vi.mock("../../../services/templates", () => ({
  TemplatesService: { list: vi.fn().mockResolvedValue({ data: [] }), catalog: vi.fn().mockResolvedValue({ data: [] }) },
}));
vi.mock("../../../services/resources", () => ({
  ResourcesService: {
    listLxcOsImages: vi.fn().mockResolvedValue([]),
    listVmOsTemplates: vi.fn().mockResolvedValue([{ vmid: 9001, name: "ubuntu-24.04", node: "pve1", disk_gb: 20 }]),
  },
}));
vi.mock("../../../services/quotas", () => ({ QuotasService: { getMyUsage: vi.fn().mockResolvedValue(null) } }));
vi.mock("../../../services/policies", () => ({
  PoliciesService: {
    getUsernameRules: vi.fn().mockResolvedValue({ max_length: 32, reserved_prefixes: [] }),
    checkUsername: vi.fn().mockResolvedValue({ valid: true, violations: [] }),
  },
}));
vi.mock("../../../components/AvailabilityPanel/AvailabilityPanel", () => ({ default: () => null }));

const { default: RequestFormPage } = await import("./RequestFormPage");
const { withQueryClient } = await import("../../../queries/testing");
const { LayoutContext } = await import("../../../layout/layoutContext");

const layout = { setCompactFooter: () => {}, registerRequestForm: () => {}, registerSurface: () => {} };
const onBack = vi.fn();
let host;
let root;

/* TanStack Query 以 macrotask 批次通知，等一個 timer tick 再看畫面 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

/* React 受控欄位要透過原生 setter 改值再丟事件，onChange 才收得到 */
async function typeInto(selector, value) {
  const element = host.querySelector(selector);
  await act(async () => {
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), "value").set.call(element, value);
    element.dispatchEvent(new Event(element.tagName === "SELECT" ? "change" : "input", { bubbles: true }));
  });
}

const button = (label) => [...host.querySelectorAll("button")].find((el) => el.textContent.includes(label));
const backButton = () => host.querySelector('[data-guide="request-form-back"]');
const registeredDirty = () => mocks.setDirty.mock.lastCall[0];
/* 表單收起動畫結束後才真的呼叫 onBack，期限內都沒叫才算沒離開 */
const waitPastClosing = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 250)); });

beforeEach(async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.confirmLeave.mockResolvedValue(true);
  mocks.vmRequests.advise.mockResolvedValue({ resource_type: "vm" });
  mocks.vmRequests.create.mockResolvedValue({ id: "req-1" });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await act(async () => root.render(withQueryClient(
    <LayoutContext.Provider value={layout}><RequestFormPage onBack={onBack} /></LayoutContext.Provider>,
  )));
  await flush();
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

it("registers as dirty only once something has been filled in", async () => {
  expect(registeredDirty()).toBe(false);

  await typeInto("textarea", "course project");
  expect(registeredDirty()).toBe(true);

  await typeInto("textarea", "");
  expect(registeredDirty()).toBe(false);
});

it("counts a picked operating system as filled in", async () => {
  await typeInto("select", "vm:9001");
  expect(registeredDirty()).toBe(true);
});

it("stays on the form when leaving is declined and leaves when it is accepted", async () => {
  await typeInto('[data-field="hostname"] input', "lab-01");

  mocks.confirmLeave.mockResolvedValue(false);
  await act(async () => backButton().click());
  await waitPastClosing();
  expect(onBack).not.toHaveBeenCalled();
  expect(registeredDirty()).toBe(true);

  mocks.confirmLeave.mockResolvedValue(true);
  await act(async () => backButton().click());
  await waitPastClosing();
  expect(onBack).toHaveBeenCalledOnce();
  expect(registeredDirty()).toBe(false);
});

it("does not ask again after the request has been submitted", async () => {
  await act(async () => button("RequestFormPage.modeImmediate").click());
  await typeInto("select", "vm:9001");
  await typeInto('[data-field="hostname"] input', "lab-01");
  await typeInto('[data-field="username"] input', "amy");
  await typeInto('[data-field="password"] input', "Passw0rd!");
  await typeInto("textarea", "course project for the network lab");
  await act(async () => host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
  await vi.waitFor(() => expect(mocks.vmRequests.create).toHaveBeenCalledOnce());
  await waitPastClosing();

  expect(onBack).toHaveBeenCalledOnce();
  expect(mocks.confirmLeave).not.toHaveBeenCalled();
  expect(registeredDirty()).toBe(false);
});
