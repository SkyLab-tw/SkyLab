// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import { resourceDetailKeys } from "../../../queries/resourceDetail";
import GpuMgmtPage from "./GpuMgmtPage";

const mocks = vi.hoisted(() => ({
  listMappings: vi.fn(),
  deleteMapping: vi.fn(),
  confirm: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/gpu", () => ({
  GpuService: { listMappings: mocks.listMappings, deleteMapping: mocks.deleteMapping },
}));
vi.mock("react-i18next", async (original) => ({
  ...await original(),
  useTranslation: () => ({ t: (key) => key }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));

const mapping = {
  id: "gpu0",
  description: "RTX 4090",
  maps: [],
  device_count: 1,
  capacity_count: 1,
  used_count: 0,
  available_count: 1,
  total_vram_mb: 24576,
  used_vram_mb: 0,
  used_vram_known: true,
  used_by: [],
};

let host;
let root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.listMappings.mockResolvedValue({ data: [mapping] });
  mocks.deleteMapping.mockResolvedValue({});
  mocks.confirm.mockResolvedValue(true);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

test("mapping deletion invalidates only resource-detail GPU caches", async () => {
  const client = createTestQueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  await act(async () => root.render(withQueryClient(<GpuMgmtPage />, client)));
  await flush();
  await flush();

  const deleteButton = host.querySelector("button[aria-label*='removeMappingTitle']");
  expect(deleteButton).not.toBeNull();
  await act(async () => deleteButton.click());
  await flush();
  await flush();

  expect(mocks.deleteMapping).toHaveBeenCalledWith("gpu0");
  const gpuCall = invalidate.mock.calls.find(([filters]) => {
    const predicate = filters?.predicate;
    return typeof predicate === "function"
      && predicate({ queryKey: resourceDetailKeys.gpus(105) })
      && predicate({ queryKey: resourceDetailKeys.gpuOptions(105, "replace") })
      && !predicate({ queryKey: resourceDetailKeys.detail(105) });
  });
  expect(gpuCall).toBeDefined();
});
