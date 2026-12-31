// @vitest-environment happy-dom
/* 容量與類型標籤：capacity_count=0 是後端「容量不明」的明確值，不得退回 device_count；
   類型以 mdev_status 為準，unknown 與非 SR-IOV 的 mdev 卡不得寫成 Passthrough */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { withQueryClient } from "../../../queries/testing";
import GpuMgmtPage from "./GpuMgmtPage";

const mocks = vi.hoisted(() => ({
  listMappings: vi.fn(),
  t: (key) => key,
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

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

beforeEach(() => {
  mocks.listMappings.mockReset();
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
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
});

const mapping = (overrides = {}) => ({
  id: "gpu0",
  description: "Test GPU",
  maps: [{ node: "pve-01", path: "0000:41:00.0", id: "0" }],
  device_count: 1,
  capacity_count: 1,
  used_count: 0,
  available_count: 1,
  total_vram_mb: 0,
  used_vram_mb: 0,
  used_vram_known: true,
  per_instance_vram_mb: 0,
  mdev_profile: "",
  is_sriov: false,
  has_mdev: false,
  mdev_status: "passthrough",
  used_by: [],
  ...overrides,
});

async function renderPage(mappings) {
  mocks.listMappings.mockResolvedValue({ data: mappings });
  await act(async () => { root.render(withQueryClient(<GpuMgmtPage />)); });
  await flush();
  return host.querySelector("tbody tr").textContent;
}

test("capacity_count 為 0 時顯示未知，不退回 device_count", async () => {
  const text = await renderPage([
    mapping({ device_count: 16, capacity_count: 0, available_count: 0, used_count: 0, is_sriov: true, has_mdev: true, mdev_status: "unknown" }),
  ]);
  expect(text).toContain("0 / 0");
  expect(text).not.toContain("0 / 16");
  expect(text).toContain("GpuMgmtPage.statusUnknown");
  expect(text).not.toContain("GpuMgmtPage.statusAvailable");
});

test("capacity_count 為 0 且已有使用時仍顯示未知，不顯示使用中", async () => {
  const text = await renderPage([
    mapping({ device_count: 16, capacity_count: 0, available_count: 0, used_count: 2, is_sriov: true, has_mdev: true, mdev_status: "unknown" }),
  ]);
  expect(text).toContain("GpuMgmtPage.statusUnknown");
  expect(text).not.toContain("GpuMgmtPage.statusInUse");
});

test("舊後端沒帶 capacity_count 時才退回 device_count", async () => {
  const text = await renderPage([
    mapping({ device_count: 4, capacity_count: undefined, available_count: 0, used_count: 0 }),
  ]);
  expect(text).toContain("0 / 4");
  expect(text).toContain("GpuMgmtPage.statusAvailable");
});

test("非 SR-IOV 的 mdev 卡顯示 vGPU，不顯示 Passthrough", async () => {
  const text = await renderPage([
    mapping({ device_count: 1, capacity_count: 4, is_sriov: false, has_mdev: true, mdev_status: "mdev", mdev_profile: "GRID T4-4C" }),
  ]);
  expect(text).toContain("GpuMgmtPage.typeVgpu");
  expect(text).toContain("GRID T4-4C");
  expect(text).not.toContain("GpuMgmtPage.typePassthrough");
});

test("mdev 探測不明時顯示類型不明，不顯示 Passthrough", async () => {
  const text = await renderPage([
    mapping({ device_count: 1, capacity_count: 0, available_count: 0, is_sriov: false, has_mdev: true, mdev_status: "unknown" }),
  ]);
  expect(text).toContain("GpuMgmtPage.typeUnknown");
  expect(text).not.toContain("GpuMgmtPage.typePassthrough");
});

test("明確 passthrough 的卡顯示 Passthrough", async () => {
  const text = await renderPage([
    mapping({ is_sriov: false, has_mdev: false, mdev_status: "passthrough" }),
  ]);
  expect(text).toContain("GpuMgmtPage.typePassthrough");
  expect(text).not.toContain("GpuMgmtPage.typeVgpu");
  expect(text).not.toContain("GpuMgmtPage.typeUnknown");
});

test("SR-IOV 卡顯示 SR-IOV", async () => {
  const text = await renderPage([
    mapping({ device_count: 4, capacity_count: 4, is_sriov: true, has_mdev: true, mdev_status: "mdev" }),
  ]);
  expect(text).toContain("GpuMgmtPage.typeSriov");
});

test("沒帶 mdev_status 時以 has_mdev 區分 vGPU 與 Passthrough", async () => {
  const vgpuText = await renderPage([
    mapping({ is_sriov: false, has_mdev: true, mdev_status: undefined }),
  ]);
  expect(vgpuText).toContain("GpuMgmtPage.typeVgpu");
  expect(vgpuText).not.toContain("GpuMgmtPage.typePassthrough");

  act(() => root.unmount());
  host.remove();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);

  const passthroughText = await renderPage([
    mapping({ is_sriov: false, has_mdev: false, mdev_status: undefined }),
  ]);
  expect(passthroughText).toContain("GpuMgmtPage.typePassthrough");
});
