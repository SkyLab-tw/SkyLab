// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import TemplateCloneDialog from "./TemplateCloneDialog";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import { gpuKeys } from "../../../queries/gpu";

const mocks = vi.hoisted(() => ({
  clone: vi.fn(),
  listOptions: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/templates", () => ({ TemplatesService: { clone: mocks.clone } }));
vi.mock("../../../services/gpu", () => ({ GpuService: { listOptions: mocks.listOptions } }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));

const TEMPLATE = Object.freeze({
  id: "tpl-g",
  name: "CUDA",
  requires_gpu: true,
  resource_type: "qemu",
  node: "pve-a",
  password_settable: false,
});

let host;
let root;
let client;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function open(gpu) {
  mocks.listOptions.mockResolvedValue([gpu]);
  client = createTestQueryClient();
  await act(async () => {
    root.render(withQueryClient(
      <TemplateCloneDialog template={TEMPLATE} onClose={vi.fn()} />,
      client,
    ));
  });
  await flush();
}

async function selectGpu(mappingId) {
  await act(async () => {
    gpuSelect().value = mappingId;
    gpuSelect().dispatchEvent(new Event("change", { bubbles: true }));
  });
  await flush();
}

async function refetchGpu(gpu) {
  mocks.listOptions.mockResolvedValue([gpu]);
  await act(async () => {
    await client.refetchQueries({ queryKey: gpuKeys.options({ node: TEMPLATE.node }) });
  });
  await flush();
}

const gpuSelect = () => document.querySelector("#clone-gpu");
const submitButton = () => [...document.querySelectorAll("button")]
  .find((button) => button.textContent.includes("TemplateCloneDialog.submit"));

const usableGpu = (mappingId) => ({
  mapping_id: mappingId,
  description: "H200",
  available_count: 1,
  device_count: 1,
  has_mdev: true,
  profiles: [{ mdev_type: "nvidia-4", name: "H200-4C", vram_mb: 4096, creatable: true }],
});

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.clone.mockResolvedValue({ tasks: [{}] });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

test("empty mdev catalog disables clone and never sends raw mapping", async () => {
  await open(usableGpu("gpu-empty"));

  await selectGpu("gpu-empty");
  expect(gpuSelect().querySelector('option[value="gpu-empty"]').disabled).toBe(false);
  expect(submitButton().disabled).toBe(false);

  await refetchGpu({
    mapping_id: "gpu-empty",
    description: "H200",
    available_count: 1,
    device_count: 1,
    has_mdev: true,
    profiles: [],
  });

  expect(gpuSelect().querySelector('option[value="gpu-empty"]').disabled).toBe(true);
  expect(submitButton().disabled).toBe(true);
  await act(async () => submitButton().click());
  await flush();
  expect(mocks.clone).not.toHaveBeenCalled();
});

test("unknown mdev status with a non-empty catalog also disables clone", async () => {
  await open(usableGpu("gpu-unknown"));

  await selectGpu("gpu-unknown");
  expect(gpuSelect().querySelector('option[value="gpu-unknown"]').disabled).toBe(false);
  expect(submitButton().disabled).toBe(false);

  await refetchGpu({
    mapping_id: "gpu-unknown",
    description: "H200",
    available_count: 1,
    device_count: 1,
    has_mdev: false,
    mdev_status: "unknown",
    profiles: [{ mdev_type: "nvidia-4", name: "H200-4C", vram_mb: 4096, creatable: true }],
  });

  expect(gpuSelect().querySelector('option[value="gpu-unknown"]').disabled).toBe(true);
  expect(submitButton().disabled).toBe(true);
  await act(async () => submitButton().click());
  await flush();
  expect(mocks.clone).not.toHaveBeenCalled();
});
