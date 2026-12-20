// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../queries/testing";
import { useTrashedToast } from "./useTrashedToast";

const mocks = vi.hoisted(() => ({
  restore: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
  t: (key, options) => {
    if (!options) return key;
    const { ns: _ns, ...rest } = options;
    return Object.keys(rest).length ? `${key} ${JSON.stringify(rest)}` : key;
  },
}));

vi.mock("../services/recycleBin", () => ({ RecycleBinService: { restore: mocks.restore } }));
vi.mock("./useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

let root;
let host;
let notify;
let queryClient;

function Probe() {
  notify = useTrashedToast();
  return null;
}

async function flush() {
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
}

beforeEach(async () => {
  vi.resetAllMocks();
  mocks.restore.mockResolvedValue({ message: "ok" });
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  queryClient = createTestQueryClient();
  vi.spyOn(queryClient, "invalidateQueries");
  await act(async () => { root.render(withQueryClient(<Probe />, queryClient)); });
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

/* 最後一則提示的「復原」鈕 */
const undoOf = (call) => call[1].action;

test("names a single item and offers undo, which restores it and refreshes everything", async () => {
  const onRestored = vi.fn();
  notify({ items: [{ kind: "template", id: "t-1" }], name: "ubuntu-24", onRestored });

  const [message, options] = mocks.toast.success.mock.calls[0];
  expect(message).toBe('TrashToast.moved {"name":"ubuntu-24"}');
  expect(options.duration).toBeGreaterThan(4000);
  expect(undoOf(mocks.toast.success.mock.calls[0]).label).toBe("TrashToast.undo");

  await act(async () => { undoOf(mocks.toast.success.mock.calls[0]).onClick(); await flush(); });
  expect(mocks.restore).toHaveBeenCalledWith("template", "t-1");
  expect(mocks.toast.success).toHaveBeenLastCalledWith('TrashToast.restored {"name":"ubuntu-24"}');
  expect(queryClient.invalidateQueries).toHaveBeenCalledWith();
  expect(onRestored).toHaveBeenCalledTimes(1);
});

test("several items are counted; undo restores each one and reports a partial failure", async () => {
  mocks.restore
    .mockResolvedValueOnce({ message: "ok" })
    .mockRejectedValueOnce(new Error("名稱已被使用"));
  const onRestored = vi.fn();
  notify({ items: [{ kind: "user", id: "a" }, { kind: "user", id: "b" }], onRestored });

  expect(mocks.toast.success.mock.calls[0][0]).toBe('TrashToast.movedCount {"count":2}');
  await act(async () => { undoOf(mocks.toast.success.mock.calls[0]).onClick(); await flush(); });
  expect(mocks.restore.mock.calls).toEqual([["user", "a"], ["user", "b"]]);
  expect(mocks.toast.error).toHaveBeenCalledWith('TrashToast.restorePartial {"succeeded":1,"failed":1,"reason":"名稱已被使用"}');
  expect(onRestored).toHaveBeenCalledTimes(1);
});

test("when nothing could be restored it shows the reason and does not refresh", async () => {
  mocks.restore.mockRejectedValue(new Error("已經被永久刪除"));
  const onRestored = vi.fn();
  notify({ items: [{ kind: "feedback", id: "f-1" }], name: "回饋", onRestored });

  await act(async () => { undoOf(mocks.toast.success.mock.calls[0]).onClick(); await flush(); });
  expect(mocks.toast.error).toHaveBeenCalledWith("已經被永久刪除");
  expect(queryClient.invalidateQueries).not.toHaveBeenCalled();
  expect(onRestored).not.toHaveBeenCalled();
});

test("nothing to report when no item went to the recycle bin", () => {
  notify({ items: [] });
  expect(mocks.toast.success).not.toHaveBeenCalled();
});
