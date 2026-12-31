// @vitest-environment happy-dom
/**
 * 回歸：AI 預填換型別時不能殘留另一種來源的欄位。
 *
 * 學生先選 password_settable=false 的 VM 應用範本，再請 AI 規劃成 LXC 基礎映像，
 * 殘留的 template_id 會讓 selectedCatalogItem 仍認得舊 VM 範本，表單誤顯示
 * 「沿用範本內的密碼」而沒有密碼欄，送出時密碼是 null，後端就回 400。
 * 反向的 VM 預填也不能留下舊的 ostemplate，否則下一次沒帶映像的 LXC 預填會誤用它。
 */
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  vmRequests: { advise: vi.fn(), create: vi.fn() },
  resources: { listLxcOsImages: vi.fn(), listVmOsTemplates: vi.fn() },
  templates: { list: vi.fn(), catalog: vi.fn() },
  policies: { getUsernameRules: vi.fn(), checkUsername: vi.fn() },
  translation: { t: (key) => key, i18n: { language: "zh-TW" } },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => mocks.translation }));
/* 學生：只看「全部可見」的應用範本目錄，selectedCatalogItem 從這裡比對 */
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "student" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../services/vmRequests", () => ({ VmRequestsService: mocks.vmRequests }));
vi.mock("../../../services/vmRequestAvailability", () => ({ VmRequestAvailabilityService: { windowAvailability: vi.fn() } }));
vi.mock("../../../services/gpu", () => ({ GpuService: { listOptions: vi.fn().mockResolvedValue([]) } }));
vi.mock("../../../services/templates", () => ({ TemplatesService: mocks.templates }));
vi.mock("../../../services/resources", () => ({ ResourcesService: mocks.resources }));
vi.mock("../../../services/quotas", () => ({ QuotasService: { getMyUsage: vi.fn().mockResolvedValue(null) } }));
vi.mock("../../../services/policies", () => ({ PoliciesService: mocks.policies }));
vi.mock("../../../components/AvailabilityPanel/AvailabilityPanel", () => ({ default: () => null }));

const { default: RequestFormPage } = await import("./RequestFormPage");
const { withQueryClient } = await import("../../../queries/testing");
const { LayoutContext } = await import("../../../layout/layoutContext");

const layout = {
  requestForm: null,
  surface: null,
  value: {
    setCompactFooter: () => {},
    registerRequestForm: (form) => { layout.requestForm = form; },
    registerSurface: (_id, surface) => { layout.surface = surface; },
  },
};

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

function typeInto(element, value) {
  const proto = Object.getPrototypeOf(element);
  Object.getOwnPropertyDescriptor(proto, "value").set.call(element, value);
  element.dispatchEvent(new Event(element.tagName === "SELECT" ? "change" : "input", { bubbles: true }));
}

const LXC_IMAGE = "local:vztmpl/ubuntu-24.04-standard_24.04-1_amd64.tar.zst";

let host, root;
beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.vmRequests.advise.mockResolvedValue({ resource_type: "lxc" });
  mocks.vmRequests.create.mockResolvedValue({ id: "req-1" });
  mocks.resources.listLxcOsImages.mockResolvedValue([{ volid: LXC_IMAGE }]);
  mocks.resources.listVmOsTemplates.mockResolvedValue([]);
  mocks.policies.getUsernameRules.mockResolvedValue({ max_length: 32, reserved_prefixes: [] });
  mocks.policies.checkUsername.mockResolvedValue({ violations: [] });
  mocks.templates.list.mockResolvedValue({ data: [] });
  mocks.templates.catalog.mockResolvedValue({
    data: [{
      id: "cat-app",
      pve_vmid: 9001,
      name: "app-no-cloudinit",
      description: "catalog-app-description",
      resource_type: "qemu",
      cores: 2,
      memory_mb: 2048,
      disk_gb: 20,
      password_settable: false,
    }],
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

async function renderForm() {
  await act(async () => root.render(withQueryClient(
    <LayoutContext.Provider value={layout.value}><RequestFormPage onBack={() => {}} /></LayoutContext.Provider>,
  )));
  await flush();
  await flush();
}

it("clears the VM catalog template when AI prefill switches to an LXC image", async () => {
  await renderForm();
  await act(async () => typeInto(host.querySelector("select"), "vm:9001"));
  await flush();
  expect(host.textContent).toContain("RequestFormPage.templatePasswordKept");
  expect(host.querySelector('[data-field="password"] input')).toBeNull();

  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "lxc", lxc_os_image: LXC_IMAGE, mode: "scheduled",
  }));
  await flush();

  /* 舊 VM 範本不能再被認作選中：密碼欄要出現，目錄說明也要消失 */
  expect(host.querySelector("select").value).toBe(`img:${LXC_IMAGE}`);
  expect(host.textContent).not.toContain("RequestFormPage.templatePasswordKept");
  expect(host.textContent).not.toContain("catalog-app-description");
  expect(host.querySelector('[data-field="password"] input')).toBeTruthy();
});

it("does not reuse a stale LXC image for a later LXC prefill without one", async () => {
  await renderForm();
  await act(async () => typeInto(host.querySelector("select"), `img:${LXC_IMAGE}`));
  await flush();
  expect(layout.surface.getState()["request.os"].value).toBe(LXC_IMAGE);

  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "vm", vm_template_id: 9001, mode: "scheduled",
  }));
  await flush();
  expect(host.querySelector("select").value).toBe("vm:9001");

  /* 沒帶映像檔的 LXC 預填不該沿用切到 VM 之前留下的 ostemplate */
  await act(async () => layout.requestForm.applyPrefill({
    resource_type: "lxc", mode: "scheduled",
  }));
  await flush();
  expect(host.querySelector("select").value).toBe("");
  expect(layout.surface.getState()["request.os"].value).toBe("");
});
