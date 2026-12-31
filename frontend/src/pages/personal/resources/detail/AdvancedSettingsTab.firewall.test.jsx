// @vitest-environment happy-dom
/*
 * 快速練習機的防火牆後端一律拒絕寫入（require_firewall_management），
 * 但 ResourcePublic.can_manage 只代表一般管理權：擁有者照樣是 true。
 * 進階設定分頁傳給防火牆卡片時要另外把快速練習機算成不可管理，
 * 免得看得到「新增規則」按鈕、按下去才收到 403。卡片本身換成
 * 把 canManage 露出來的替身，這裡只驗分頁的判斷。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const { resources, i18n } = vi.hoisted(() => ({
  i18n: { t: (key) => key, i18n: { language: "zh-TW" } },
  resources: { get: vi.fn() },
}));

vi.mock("react-i18next", async (original) => ({
  ...await original(),
  useTranslation: () => i18n,
}));
vi.mock("../../../../services/resources", () => ({ ResourcesService: resources }));
vi.mock("./advanced/LifecycleCard", () => ({ default: () => null }));
vi.mock("./advanced/FirewallCard", () => ({
  default: ({ canManage }) => (
    <div data-card="firewall" data-can-manage={String(canManage)} />
  ),
}));
vi.mock("./advanced/BootOptionsCard", () => ({ default: () => null }));
vi.mock("./advanced/CredentialsCard", () => ({ default: () => null }));
vi.mock("./advanced/SharingCard", () => ({ default: () => null }));

const { default: AdvancedSettingsTab } = await import("./AdvancedSettingsTab");
const { withQueryClient } = await import("../../../../queries/testing");

let host, root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function renderTab(machine) {
  resources.get.mockResolvedValue(machine);
  await act(async () => root.render(withQueryClient(<AdvancedSettingsTab vmid={110} />)));
  await flush();
  await flush();
  return host.querySelector('[data-card="firewall"]');
}

const ownerMachine = (overrides = {}) => ({
  vmid: 110,
  name: "practice-01",
  type: "qemu",
  status: "running",
  node: "pve1",
  access_role: "owner",
  can_manage: true,
  public_urls: [],
  ...overrides,
});

it("treats a quick-practice machine as firewall read-only even for its owner", async () => {
  const card = await renderTab(ownerMachine({ machine_kind: "quick_practice" }));

  expect(card).not.toBeNull();
  expect(card.getAttribute("data-can-manage")).toBe("false");
});

it("keeps the firewall manageable for a personal machine owned by the viewer", async () => {
  const card = await renderTab(ownerMachine({ machine_kind: "personal" }));

  expect(card.getAttribute("data-can-manage")).toBe("true");
});

it("keeps the firewall manageable for a class machine the teacher manages", async () => {
  const card = await renderTab(
    ownerMachine({ machine_kind: "teaching_class", access_role: "class_teacher" }),
  );

  expect(card.getAttribute("data-can-manage")).toBe("true");
});

it("keeps the firewall manageable when the backend omits machine_kind", async () => {
  const card = await renderTab(ownerMachine());

  expect(card.getAttribute("data-can-manage")).toBe("true");
});

it("keeps a quick-practice machine read-only when can_manage is already false", async () => {
  const card = await renderTab(
    ownerMachine({ machine_kind: "quick_practice", can_manage: false }),
  );

  expect(card.getAttribute("data-can-manage")).toBe("false");
});
