// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const confirmMock = vi.hoisted(() => vi.fn());
const navigateMock = vi.hoisted(() => vi.fn());

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("react-router-dom", () => ({ useNavigate: () => navigateMock }));
vi.mock("../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => confirmMock }));

import { UnsavedChangesProvider, useUnsavedChanges, useUnsavedChangesGuard } from "./UnsavedChangesContext";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;
let api;

function Guarded() {
  const { confirmLeave } = useUnsavedChanges();
  useUnsavedChangesGuard(true);
  api = { confirmLeave };
  return null;
}

async function renderTree(showGuard = true) {
  await act(async () => {
    root.render(
      <UnsavedChangesProvider>
        {showGuard ? <Guarded /> : null}
      </UnsavedChangesProvider>
    );
  });
}

async function flushTimers() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 10));
  });
}

function beforeUnloadBlocked() {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

beforeEach(async () => {
  confirmMock.mockReset();
  navigateMock.mockReset();
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await renderTree();
});

afterEach(async () => {
  await act(async () => root.unmount());
  document.body.innerHTML = "";
});

test("同意離開但頁面仍掛著時，下一 tick 恢復攔截（beforeunload 與再次確認）", async () => {
  confirmMock.mockResolvedValue(true);
  expect(beforeUnloadBlocked()).toBe(true);

  let ok;
  await act(async () => {
    ok = await api.confirmLeave();
  });
  expect(ok).toBe(true);
  // 放行這一次導覽的當下先解除，導覽若沒卸載頁面，下一 tick 要恢復
  await flushTimers();

  expect(beforeUnloadBlocked()).toBe(true);
  confirmMock.mockClear();
  await act(async () => {
    ok = await api.confirmLeave();
  });
  expect(ok).toBe(true);
  expect(confirmMock).toHaveBeenCalledTimes(1);
});

test("取消離開時攔截不變", async () => {
  confirmMock.mockResolvedValue(false);
  let ok;
  await act(async () => {
    ok = await api.confirmLeave();
  });
  expect(ok).toBe(false);
  await flushTimers();
  expect(beforeUnloadBlocked()).toBe(true);
  confirmMock.mockClear();
  await act(async () => {
    ok = await api.confirmLeave();
  });
  expect(confirmMock).toHaveBeenCalledTimes(1);
});

test("頁面卸載後不再攔截：同意離開的還原不會復活已解除的 guard", async () => {
  confirmMock.mockResolvedValue(true);
  await act(async () => {
    await api.confirmLeave();
  });
  await renderTree(false);
  await flushTimers();

  expect(beforeUnloadBlocked()).toBe(false);
  confirmMock.mockClear();
  const ok = await api.confirmLeave();
  expect(ok).toBe(true);
  expect(confirmMock).not.toHaveBeenCalled();
});
