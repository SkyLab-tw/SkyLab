// @vitest-environment happy-dom

/* 使用手冊同時下載兩個附件時，下載中狀態各自獨立：
   按下 A 後按 B，A 的按鈕仍維持「下載中」；A 先完成也不會把 B 的狀態清掉 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { notifyManager } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { withQueryClient } from "../../../queries/testing";
import TemplatesPage from "./TemplatesPage";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listAttachments: vi.fn(),
  downloadAttachment: vi.fn(),
  downloadBlob: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/templates", () => ({
  TemplatesService: {
    list: mocks.list,
    listAttachments: mocks.listAttachments,
    downloadAttachment: mocks.downloadAttachment,
    startUpdateCycle: vi.fn(),
    finishUpdateCycle: vi.fn(),
    cancelUpdateCycle: vi.fn(),
    retry: vi.fn(),
    remove: vi.fn(),
  },
}));
vi.mock("../../../services/api", () => ({ downloadBlob: mocks.downloadBlob }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "teacher-1", role: "teacher" } }) }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("./TemplateFormDialog", () => ({ default: () => null }));
vi.mock("./TemplateCloneDialog", () => ({ default: () => null }));

let root;
let host;

function deferred() {
  let resolve;
  const promise = new Promise((r) => { resolve = r; });
  return { promise, resolve };
}

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  notifyManager.setScheduler((cb) => cb());
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  notifyManager.setScheduler((cb) => setTimeout(cb, 0));
});

const downloadButtons = () =>
  [...document.body.querySelectorAll("button")].filter(
    (b) => b.textContent.includes("TemplatesPage.download") || b.textContent.includes("TemplatesPage.downloading"),
  );

test("兩個附件同時下載：各自維持下載中狀態，先完成的不清掉另一個", async () => {
  const pending = { a: deferred(), b: deferred() };
  mocks.list.mockResolvedValue({
    data: [{
      id: 1, name: "mine", status: "ready", resource_type: "qemu", visibility: "global",
      version: 1, pve_vmid: 9001, attachment_count: 2, owner_id: "teacher-1",
    }],
  });
  mocks.listAttachments.mockResolvedValue({
    data: [
      { id: "a", filename: "a.pdf", size_bytes: 1024 },
      { id: "b", filename: "b.pdf", size_bytes: 2048 },
    ],
  });
  mocks.downloadAttachment.mockImplementation((templateId, attachmentId) => pending[attachmentId].promise);

  await act(async () => { root.render(withQueryClient(<TemplatesPage />)); });
  await flush();

  await act(async () => { host.querySelector('[data-guide="templates-menu"]').click(); });
  await flush();
  const manualItem = [...document.body.querySelectorAll("button")].find((b) => b.textContent.includes("TemplatesPage.menuManual"));
  await act(async () => { manualItem.click(); });
  await flush();

  expect(downloadButtons()).toHaveLength(2);
  const [btnA, btnB] = downloadButtons();
  expect(btnA.disabled).toBe(false);
  expect(btnB.disabled).toBe(false);

  await act(async () => { btnA.click(); });
  await flush();
  expect(downloadButtons()[0].disabled).toBe(true);
  expect(downloadButtons()[0].textContent).toContain("TemplatesPage.downloading");
  expect(downloadButtons()[1].disabled).toBe(false);

  await act(async () => { downloadButtons()[1].click(); });
  await flush();
  /* B 開始後，A 的「下載中」不被蓋掉 */
  expect(downloadButtons()[0].disabled).toBe(true);
  expect(downloadButtons()[0].textContent).toContain("TemplatesPage.downloading");
  expect(downloadButtons()[1].disabled).toBe(true);
  expect(downloadButtons()[1].textContent).toContain("TemplatesPage.downloading");

  await act(async () => { pending.a.resolve(new Blob(["a"])); });
  await flush();
  /* A 先完成：只放開 A，B 仍在下載中 */
  expect(downloadButtons()[0].disabled).toBe(false);
  expect(downloadButtons()[0].textContent).not.toContain("TemplatesPage.downloading");
  expect(downloadButtons()[1].disabled).toBe(true);
  expect(downloadButtons()[1].textContent).toContain("TemplatesPage.downloading");

  await act(async () => { pending.b.resolve(new Blob(["b"])); });
  await flush();
  expect(downloadButtons().every((b) => !b.disabled)).toBe(true);
  expect(mocks.downloadAttachment).toHaveBeenCalledTimes(2);
});
