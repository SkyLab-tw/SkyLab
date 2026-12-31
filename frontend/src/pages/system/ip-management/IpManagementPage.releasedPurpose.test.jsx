// @vitest-environment happy-dom
/* 機器刪掉後 IP 會先扣住（purpose=released），等其他機器上指向它的防火牆規則清完才重新配發：
   用途徽章要說得出這件事，不能顯示後端的英文代碼 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import i18n from "../../../i18n";
import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  listAllocations: vi.fn(),
  getSubnet: vi.fn(),
  getStatus: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/ipManagement", () => ({ IpManagementService: mocks }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "me", role: "admin", is_superuser: true } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));

const { default: IpManagementPage } = await import("./IpManagementPage");

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  mocks.listAllocations.mockResolvedValue({
    allocations: [
      { ip_address: "10.0.0.5", purpose: "released", vmid: null, allocated_at: "2026-12-30T06:30:15Z", description: "VMID 101" },
      { ip_address: "10.0.0.6", purpose: "vm", vmid: 102, allocated_at: "2026-12-30T06:30:15Z", description: "VMID 102" },
    ],
  });
  mocks.getSubnet.mockResolvedValue({ cidr: "10.0.0.0/24", bridge_name: "vmbr1", total_ips: 254, used_ips: 2, available_ips: 252 });
  mocks.getStatus.mockResolvedValue({ configured: true });
});

afterEach(async () => {
  act(() => root.unmount());
  host.remove();
  await i18n.changeLanguage("zh-TW");
});

test.each([
  ["zh-TW", "已釋放，清除規則中", "清完才會重新配發"],
  ["en", "Released, clearing rules", "assigned again once they are gone"],
  ["ja", "解放済み・ルール削除中", "再び割り当てられる"],
])("已釋放、還在清規則的 IP 用 %s 說明狀態", async (language, label, reason) => {
  await i18n.changeLanguage(language);
  await act(async () => {
    root.render(<I18nextProvider i18n={i18n}>{withQueryClient(<IpManagementPage />)}</I18nextProvider>);
  });
  for (let round = 0; round < 3; round += 1) {
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  }

  const [released, vm] = [...host.querySelectorAll("tbody tr")];
  const badge = released.children[1].querySelector("span");
  expect(badge.textContent).toBe(label);
  expect(badge.getAttribute("title")).toContain(reason);
  expect(released.textContent).not.toContain("released");
  /* 其他用途不加說明 */
  expect(vm.children[1].querySelector("span").hasAttribute("title")).toBe(false);
});
