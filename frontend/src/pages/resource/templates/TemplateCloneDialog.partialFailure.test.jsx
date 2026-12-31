// @vitest-environment happy-dom
/*
 * 批量克隆中途入列失敗時，已送出的任務仍在建立：畫面要顯示失敗筆數，
 * 不能只報成功或報整體失敗，免得使用者重送整批造成重複機器。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import TemplateCloneDialog from "./TemplateCloneDialog";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  clone: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

vi.mock("../../../services/templates", () => ({ TemplatesService: { clone: mocks.clone } }));
vi.mock("../../../services/gpu", () => ({ GpuService: { listOptions: vi.fn() } }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));

const TEMPLATE = Object.freeze({
  id: "tpl-p",
  name: "Lab",
  resource_type: "qemu",
  node: "pve-a",
  password_settable: false,
});

let host;
let root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function open() {
  await act(async () => {
    root.render(withQueryClient(
      <TemplateCloneDialog template={TEMPLATE} onClose={vi.fn()} />,
      createTestQueryClient(),
    ));
  });
  await flush();
}

async function setCount(value) {
  const input = document.querySelector("#clone-count");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await flush();
}

async function submit() {
  const button = [...document.querySelectorAll("button")]
    .find((item) => item.textContent.includes("TemplateCloneDialog.submit"));
  expect(button, "找不到送出按鈕").toBeDefined();
  await act(async () => button.click());
  await flush();
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

test("部分入列失敗時以警告顯示失敗筆數，不報整體成功", async () => {
  mocks.clone.mockResolvedValue({ tasks: [{}, {}], failed_count: 1 });
  await open();
  await setCount("3");
  await submit();

  expect(mocks.clone).toHaveBeenCalledTimes(1);
  expect(mocks.toast.success).not.toHaveBeenCalled();
  expect(mocks.toast.warning).toHaveBeenCalledWith("TemplateCloneDialog.cloneQueuedPartial");
});

test("後端沒給 failed_count 時用請求數與回傳任務數推算失敗筆數", async () => {
  mocks.clone.mockResolvedValue({ tasks: [{}] });
  await open();
  await setCount("2");
  await submit();

  expect(mocks.toast.success).not.toHaveBeenCalled();
  expect(mocks.toast.warning).toHaveBeenCalledWith("TemplateCloneDialog.cloneQueuedPartial");
});

test("全部入列成功時維持原本的成功提示", async () => {
  mocks.clone.mockResolvedValue({ tasks: [{}, {}], failed_count: 0 });
  await open();
  await setCount("2");
  await submit();

  expect(mocks.toast.warning).not.toHaveBeenCalled();
  expect(mocks.toast.success).toHaveBeenCalledWith("TemplateCloneDialog.cloneQueuedMultiple");
});
