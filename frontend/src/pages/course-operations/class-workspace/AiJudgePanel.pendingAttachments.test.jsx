// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

import { act } from "react";
import { createRoot } from "react-dom/client";
import { notifyManager } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

vi.mock("../../../services/api", () => ({
  apiDelete: vi.fn(),
  apiGet: vi.fn(),
  apiGetBlob: vi.fn(),
  apiPatch: vi.fn(),
  apiPost: vi.fn(),
  apiPostMultipart: vi.fn(),
  apiPut: vi.fn(),
  downloadBlob: vi.fn(),
}));

import { RubricsTab } from "./AiJudgePanel";
import { AiJudgeService } from "../../../services/aiJudge";
import { ConfirmProvider } from "../../../components/ConfirmDialog/ConfirmProvider";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const originalScrollIntoView = Element.prototype.scrollIntoView;
let queryClient;

beforeEach(() => {
  notifyManager.setScheduler((callback) => callback());
  queryClient = createTestQueryClient();
  window.localStorage.clear();
  vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([{
    id: "file-1", analysis_revision: 3, source_type: "created",
    template_key: "linux", display_name: "附件還原", environment_keys: ["linux"],
    analysis_json: { items: [], total_items: 0 },
  }]);
  vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([]);
});

afterEach(() => {
  Element.prototype.scrollIntoView = originalScrollIntoView;
  notifyManager.setScheduler((callback) => setTimeout(callback, 0));
  queryClient.clear();
  vi.restoreAllMocks();
});

async function mountRubricsTab(sessionId) {
  Element.prototype.scrollIntoView = vi.fn();
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(withQueryClient(
      <ConfirmProvider>
        <RubricsTab
          classId="class-1"
          judgeSession={{ id: sessionId, selected_file_id: "file-1" }}
        />
      </ConfirmProvider>,
      queryClient,
    ));
  });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  const cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return { container, cleanup };
}

async function uploadFile(container, name) {
  const input = container.querySelector('input[type="file"]');
  expect(input).toBeTruthy();
  Object.defineProperty(input, "files", {
    configurable: true,
    value: [new File(["內容"], name)],
  });
  await act(async () => {
    input.dispatchEvent(new Event("change", { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 10));
  });
}

describe("RubricsTab 從伺服器還原未送出的附件", () => {
  test("進頁時向伺服器讀取未送出附件並顯示，可移除釋放名額", async () => {
    const listPending = vi.spyOn(AiJudgeService, "listPendingAttachments")
      .mockResolvedValue([
        { id: "att-server", original_filename: "server-notes.md", status: "ready" },
      ]);
    const remove = vi.spyOn(AiJudgeService, "deleteSessionAttachment").mockResolvedValue({});

    const { container, cleanup } = await mountRubricsTab("session-server");

    expect(listPending).toHaveBeenCalledWith("class-1", "session-server");
    expect(container.textContent).toContain("server-notes.md");
    const removeButton = container.querySelector(
      'button[aria-label="移除附件 server-notes.md"]',
    );
    expect(removeButton).toBeTruthy();
    await act(async () => removeButton.click());
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)); });
    expect(remove).toHaveBeenCalledWith("class-1", "session-server", "att-server");
    expect(container.textContent).not.toContain("server-notes.md");
    cleanup();
  });

  test("伺服器沒有未送出附件時，清掉瀏覽器裡已送出或已刪除的舊紀錄", async () => {
    window.localStorage.setItem(
      "aiJudge.pendingAttachments.class-1.session-empty",
      JSON.stringify([{ id: "att-stale", original_filename: "stale.md", status: "ready" }]),
    );
    vi.spyOn(AiJudgeService, "listPendingAttachments").mockResolvedValue([]);

    const { container, cleanup } = await mountRubricsTab("session-empty");

    expect(container.textContent).not.toContain("stale.md");
    expect(
      window.localStorage.getItem("aiJudge.pendingAttachments.class-1.session-empty"),
    ).toBeNull();
    cleanup();
  });

  test("瀏覽器儲存讀取拋錯時，仍向伺服器還原未送出附件", async () => {
    const blocked = {
      getItem() { throw new Error("儲存被封鎖"); },
      setItem() { throw new Error("儲存被封鎖"); },
      removeItem() { throw new Error("儲存被封鎖"); },
      clear() {},
    };
    vi.spyOn(window, "localStorage", "get").mockReturnValue(blocked);
    expect(() => window.localStorage.getItem("x")).toThrow();
    vi.spyOn(AiJudgeService, "listPendingAttachments").mockResolvedValue([
      { id: "att-server", original_filename: "server-notes.md", status: "ready" },
    ]);

    const { container, cleanup } = await mountRubricsTab("session-blocked-storage");

    expect(container.textContent).toContain("server-notes.md");
    cleanup();
  });

  test("上傳失敗後，伺服器清單回來仍顯示未送出附件", async () => {
    let resolveList;
    const listPromise = new Promise((resolve) => { resolveList = resolve; });
    vi.spyOn(AiJudgeService, "listPendingAttachments").mockReturnValue(listPromise);
    vi.spyOn(AiJudgeService, "uploadSessionAttachment")
      .mockRejectedValue(new Error("上傳失敗"));

    const { container, cleanup } = await mountRubricsTab("session-upload-failed");

    await uploadFile(container, "failed.md");
    await act(async () => {
      resolveList([{ id: "att-server", original_filename: "server-notes.md", status: "ready" }]);
      await new Promise((resolve) => setTimeout(resolve, 10));
    });

    expect(container.textContent).toContain("server-notes.md");
    cleanup();
  });

  test("上傳成功後，較舊的伺服器清單不蓋掉新附件", async () => {
    let resolveList;
    const listPromise = new Promise((resolve) => { resolveList = resolve; });
    vi.spyOn(AiJudgeService, "listPendingAttachments").mockReturnValue(listPromise);
    vi.spyOn(AiJudgeService, "uploadSessionAttachment").mockResolvedValue({
      attachment: { id: "att-new", original_filename: "new.md", status: "ready" },
    });

    const { container, cleanup } = await mountRubricsTab("session-upload-succeeded");

    await uploadFile(container, "new.md");
    expect(container.textContent).toContain("new.md");
    await act(async () => {
      resolveList([]);
      await new Promise((resolve) => setTimeout(resolve, 10));
    });

    expect(container.textContent).toContain("new.md");
    cleanup();
  });
});
