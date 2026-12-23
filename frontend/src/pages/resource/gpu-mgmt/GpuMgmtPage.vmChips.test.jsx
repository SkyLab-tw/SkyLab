// @vitest-environment happy-dom
/* 「使用中 VM」欄：同一台 VM 在同一個對應上掛了好幾張（後端 used_by 每張一筆）時合併成一個標籤、
   名稱後面寫張數；不同對應上的同一台 VM 各自一個標籤 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { withQueryClient } from "../../../queries/testing";
import GpuMgmtPage from "./GpuMgmtPage";

const mocks = vi.hoisted(() => ({
  listMappings: vi.fn(),
  /* 只把 vmChipCount 照語系檔的寫法帶入張數，其餘回 key */
  t: (key, params) => (key === "GpuMgmtPage.vmChipCount" ? `×${params.count}` : key),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/gpu", () => ({ GpuService: { listMappings: mocks.listMappings, deleteMapping: vi.fn() } }));
vi.mock("react-i18next", async (importOriginal) => ({ ...await importOriginal(), useTranslation: () => ({ t: mocks.t }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
let host;
let root;
let consoleError;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

beforeEach(() => {
  mocks.listMappings.mockReset();
  consoleError = vi.spyOn(console, "error");
  /* 表格夠寬，「使用中 VM」欄不收起 */
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return this.getAttribute("data-guide") === "gpu-mgmt-table" ? 1400 : 0; },
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  consoleError.mockRestore();
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
});

/* 後端 GPUMappingDetail.used_by：一個 hostpci 一筆，同一台掛兩張就出現兩筆同 vmid */
const mapping = (id, usedBy) => ({
  id,
  description: id,
  maps: [0, 1, 2].map((index) => ({ node: "pve-01", path: `0000:4${index}:00.0`, id: String(index) })),
  device_count: 3,
  capacity_count: 3,
  used_count: usedBy.length,
  available_count: 3 - usedBy.length,
  used_by: usedBy,
});
const use = (vmid, name) => ({ vmid, vm_name: name, node: "pve-01", status: "running", mdev_type: "", allocated_vram_mb: 0 });

async function renderPage(mappings) {
  mocks.listMappings.mockResolvedValue({ data: mappings, count: mappings.length });
  await act(async () => { root.render(withQueryClient(<GpuMgmtPage />)); });
  await flush();
}

const chipsIn = (row) => [...row.querySelector('[data-guide="gpu-mgmt-usage"]').querySelectorAll('[title^="GpuMgmtPage.vmidTitle"]')];
const duplicateKeyWarnings = () => consoleError.mock.calls.filter((args) => args.some((arg) => String(arg).includes("same key")));

test("同一台 VM 掛同一組兩張時合併成一個標籤", async () => {
  await renderPage([mapping("rtx-a4000", [use(101, "train-01"), use(101, "train-01"), use(102, "infer-01")])]);

  const row = host.querySelector("tbody tr");
  const chips = chipsIn(row);
  expect(chips).toHaveLength(2);
  const train = chips.filter((chip) => chip.textContent.includes("train-01"));
  expect(train).toHaveLength(1);
  expect(train[0].textContent).toContain("×2");
  /* 只掛一張的不寫張數 */
  const infer = chips.find((chip) => chip.textContent.includes("infer-01"));
  expect(infer.textContent).not.toContain("×");
  expect(duplicateKeyWarnings()).toHaveLength(0);
});

test("不同對應上的同一台 VM 各自一個標籤", async () => {
  await renderPage([
    mapping("rtx-a4000", [use(101, "train-01")]),
    mapping("rtx-4090", [use(101, "train-01")]),
  ]);

  const rows = [...host.querySelectorAll("tbody tr")];
  expect(rows).toHaveLength(2);
  for (const row of rows) {
    const chips = chipsIn(row);
    expect(chips).toHaveLength(1);
    expect(chips[0].textContent).toContain("train-01");
    expect(chips[0].textContent).not.toContain("×");
  }
  expect(duplicateKeyWarnings()).toHaveLength(0);
});
