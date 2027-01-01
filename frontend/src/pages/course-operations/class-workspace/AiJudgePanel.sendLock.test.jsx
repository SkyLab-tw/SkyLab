// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

import { act } from "react";
import { createRoot } from "react-dom/client";
import { notifyManager } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { RubricsTab } from "./AiJudgePanel";
import { AiJudgeService } from "../../../services/aiJudge";
import { ConfirmProvider } from "../../../components/ConfirmDialog/ConfirmProvider";
import { aiJudgeKeys } from "../../../queries/aiJudge";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const originalScrollIntoView = Element.prototype.scrollIntoView;
let queryClient;

beforeEach(() => {
  notifyManager.setScheduler((callback) => callback());
  queryClient = createTestQueryClient();
  /* 預設讓伺服器還原失敗：保留瀏覽器備援的還原結果，不真的發出請求 */
  window.localStorage.clear();
  vi.spyOn(AiJudgeService, "listPendingAttachments").mockRejectedValue(new Error("附件清單讀取失敗"));
});

afterEach(() => {
  Element.prototype.scrollIntoView = originalScrollIntoView;
  notifyManager.setScheduler((callback) => setTimeout(callback, 0));
  queryClient.clear();
  vi.restoreAllMocks();
});

function mount(element) {
  Element.prototype.scrollIntoView = vi.fn();
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(withQueryClient(element, queryClient));
  });
  const cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return { container, cleanup };
}

function rubricFile(title, revision) {
  return {
    id: "file-1", template_key: "linux", environment_keys: ["linux"],
    analysis_revision: revision, source_type: "created", display_name: "送出鎖定",
    updated_at: "2026-09-15T00:00:00Z",
    analysis_json: {
      items: [{ id: "item-1", title, checked: false, detectable: "manual", judgement_mode: "ai", check_steps: [] }],
      total_items: 1,
    },
  };
}

const setValue = (element, value) => act(() => {
  Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set.call(element, value);
  element.dispatchEvent(new Event("input", { bubbles: true }));
});

async function pressEnter(element) {
  await act(async () => {
    element.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

describe("RubricsTab 待送附件還原", () => {
  test("重開頁面後還原上次沒送出的附件，可以移除釋放名額", async () => {
    window.localStorage.clear();
    window.localStorage.setItem(
      "aiJudge.pendingAttachments.class-1.session-restore",
      JSON.stringify([{ id: "att-1", original_filename: "notes.md", status: "ready" }]),
    );
    vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([{
      id: "file-1", analysis_revision: 3, source_type: "created", template_key: "linux",
      display_name: "附件還原", environment_keys: ["linux"],
      analysis_json: { items: [], total_items: 0 },
    }]);
    vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([]);
    const remove = vi.spyOn(AiJudgeService, "deleteSessionAttachment").mockResolvedValue({});
    const { container, cleanup } = mount(
      <ConfirmProvider>
        <RubricsTab classId="class-1" judgeSession={{ id: "session-restore", selected_file_id: "file-1" }} />
      </ConfirmProvider>,
    );
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(container.textContent).toContain("notes.md");
    const removeButton = container.querySelector('button[aria-label="移除附件 notes.md"]');
    expect(removeButton).toBeTruthy();
    await act(async () => { removeButton.click(); await new Promise((resolve) => setTimeout(resolve, 0)); });
    expect(remove).toHaveBeenCalledWith("class-1", "session-restore", "att-1");
    expect(container.textContent).not.toContain("notes.md");
    cleanup();
  });
});

describe("RubricsTab 有待處理提案時停用表格編輯", () => {
  test("提案顯示期間檢查項目欄位停用，並說明先套用或忽略", async () => {
    window.localStorage.clear();
    vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([{
      id: "file-1", analysis_revision: 3, source_type: "created", template_key: "linux",
      display_name: "提案鎖定", environment_keys: ["linux"],
      analysis_json: {
        items: [{ id: "item-1", title: "既有項目", checked: false, detectable: "manual", judgement_mode: "ai", check_steps: [] }],
        total_items: 1,
      },
    }]);
    vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([{
      id: "assistant-1", role: "assistant", content: "已完成核對，請確認提案",
      metadata_json: {
        source_file_id: "file-1", analysis_revision: 3,
        rubric_proposal: [{ id: "version", title: "AI 新增的項目", operation: "add", detectable: "manual" }],
        item_results: [{ item_id: "version", status: "ready", operation: { id: "version" } }],
      },
    }]);
    const { container, cleanup } = mount(
      <ConfirmProvider>
        <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />
      </ConfirmProvider>,
    );
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(container.querySelector('[aria-label="AI 提案"]')).toBeTruthy();
    expect(container.querySelector("td textarea").disabled).toBe(true);
    expect(container.textContent).toContain("請先同意套用或忽略目前的 AI 提案");
    cleanup();
  });
});

describe("RubricsTab 送出期間的鎖定", () => {
  test("等待自動儲存存完的期間輸入框已鎖住，存完只送一次", async () => {
    window.localStorage.clear();
    vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([rubricFile("舊標題", 3)]);
    vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([]);
    let finishSave;
    vi.spyOn(AiJudgeService, "updateFileAnalysis").mockImplementation((_classId, _fileId, analysis, expected) => (
      new Promise((resolve) => { finishSave = () => resolve({ ...rubricFile(analysis.items[0].title, expected + 1), analysis_json: analysis }); })
    ));
    const send = vi.spyOn(AiJudgeService, "sendSessionMessage").mockResolvedValue({
      user_message: { id: "user-1", role: "user", content: "幫我檢查" },
      assistant_message: { id: "assistant-1", role: "assistant", content: "已收到" },
    });
    const { container, cleanup } = mount(
      <ConfirmProvider>
        <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />
      </ConfirmProvider>,
    );
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    setValue(container.querySelector("td textarea"), "新標題");
    const chat = container.querySelector('textarea[aria-label="與 AI 對話輸入框"]');
    setValue(chat, "幫我檢查");
    await pressEnter(chat);
    expect(container.querySelector('textarea[aria-label="與 AI 對話輸入框"]').disabled).toBe(true);
    expect(send).not.toHaveBeenCalled();
    await act(async () => { finishSave(); await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(send).toHaveBeenCalledTimes(1);
    cleanup();
  });

  test("對話首次讀取未完成時輸入框停用", async () => {
    window.localStorage.clear();
    vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([rubricFile("舊標題", 3)]);
    vi.spyOn(AiJudgeService, "listSessionMessages").mockReturnValue(new Promise(() => {}));
    const send = vi.spyOn(AiJudgeService, "sendSessionMessage").mockResolvedValue({});
    const { container, cleanup } = mount(
      <ConfirmProvider>
        <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />
      </ConfirmProvider>,
    );
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(container.querySelector('textarea[aria-label="與 AI 對話輸入框"]').disabled).toBe(true);
    expect(send).not.toHaveBeenCalled();
    cleanup();
  });

  test("對話首次讀取失敗後輸入框不被停用，送出後既有訊息與這一輪回覆都顯示", async () => {
    window.localStorage.clear();
    vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([rubricFile("舊標題", 3)]);
    vi.spyOn(AiJudgeService, "listSessionMessages")
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValue([
        { id: "server-1", role: "assistant", content: "既有訊息" },
      ]);
    const send = vi.spyOn(AiJudgeService, "sendSessionMessage").mockResolvedValue({
      user_message: { id: "user-1", role: "user", content: "幫我檢查" },
      assistant_message: { id: "assistant-1", role: "assistant", content: "已收到" },
    });
    const { container, cleanup } = mount(
      <ConfirmProvider>
        <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />
      </ConfirmProvider>,
    );
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    const chat = container.querySelector('textarea[aria-label="與 AI 對話輸入框"]');
    expect(chat.disabled).toBe(false);
    setValue(chat, "幫我檢查");
    await pressEnter(chat);
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(send).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain("既有訊息");
    expect(container.textContent).toContain("已收到");
    cleanup();
  });

  test("分析失敗但附件已被後端綁定時，同步後從待送列移除附件", async () => {
    window.localStorage.clear();
    window.localStorage.setItem(
      "aiJudge.pendingAttachments.class-1.session-1",
      JSON.stringify([{ id: "att-1", original_filename: "notes.md", status: "ready" }]),
    );
    vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([rubricFile("檢查表", 3)]);
    vi.spyOn(AiJudgeService, "listSessionMessages")
      .mockResolvedValueOnce([])
      .mockResolvedValue([{
        id: "user-1", role: "user", content: "幫我分析",
        attachments: [{ id: "att-1", original_filename: "notes.md" }],
      }]);
    vi.spyOn(AiJudgeService, "sendSessionMessage").mockRejectedValue(new Error("分析逾時"));

    const { container, cleanup } = mount(
      <ConfirmProvider>
        <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />
      </ConfirmProvider>,
    );
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(container.querySelector('button[aria-label="移除附件 notes.md"]')).toBeTruthy();
    const chat = container.querySelector('textarea[aria-label="與 AI 對話輸入框"]');
    setValue(chat, "幫我分析");
    await pressEnter(chat);
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });

    expect(container.querySelector('button[aria-label="移除附件 notes.md"]')).toBeNull();
    expect(window.localStorage.getItem("aiJudge.pendingAttachments.class-1.session-1")).toBeNull();
    cleanup();
  });

  test("分析失敗且後端尚未受理時，附件保留在待送列", async () => {
    window.localStorage.clear();
    window.localStorage.setItem(
      "aiJudge.pendingAttachments.class-1.session-1",
      JSON.stringify([{ id: "att-1", original_filename: "notes.md", status: "ready" }]),
    );
    vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([rubricFile("檢查表", 3)]);
    vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([]);
    vi.spyOn(AiJudgeService, "sendSessionMessage").mockRejectedValue(new Error("附件已經附加到其他訊息"));

    const { container, cleanup } = mount(
      <ConfirmProvider>
        <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />
      </ConfirmProvider>,
    );
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    const chat = container.querySelector('textarea[aria-label="與 AI 對話輸入框"]');
    setValue(chat, "幫我分析");
    await pressEnter(chat);
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });

    expect(container.querySelector('button[aria-label="移除附件 notes.md"]')).toBeTruthy();
    cleanup();
  });

  test("回覆到達時依暫時 id 移除樂觀訊息，不切掉伺服器上的最後一則", async () => {
    window.localStorage.clear();
    vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([rubricFile("舊標題", 3)]);
    vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([
      { id: "server-1", role: "assistant", content: "上一則" },
      { id: "server-2", role: "assistant", content: "最後一則" },
    ]);
    let resolveSend;
    vi.spyOn(AiJudgeService, "sendSessionMessage").mockImplementation(() => new Promise((resolve) => {
      resolveSend = resolve;
    }));
    const { container, cleanup } = mount(
      <ConfirmProvider>
        <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />
      </ConfirmProvider>,
    );
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    const chat = container.querySelector('textarea[aria-label="與 AI 對話輸入框"]');
    setValue(chat, "幫我檢查");
    await pressEnter(chat);
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    /* 送出期間把快取換成只有兩則伺服器訊息：樂觀訊息不在最後一則的位置，
       回覆到達時若依位置刪一則就會刪到「最後一則」 */
    act(() => {
      queryClient.setQueryData(aiJudgeKeys.sessionMessages("class-1", "session-1", "file-1"), [
        { id: "server-1", role: "assistant", content: "上一則" },
        { id: "server-2", role: "assistant", content: "最後一則" },
      ]);
    });
    await act(async () => {
      resolveSend({
        user_message: { id: "user-1", role: "user", content: "幫我檢查" },
        assistant_message: { id: "assistant-1", role: "assistant", content: "已收到" },
      });
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(container.textContent).toContain("上一則");
    expect(container.textContent).toContain("最後一則");
    expect(container.textContent).toContain("已收到");
    cleanup();
  });
});

describe("RubricsTab 套用提案防重入", () => {
  test("套用儲存中按鈕停用，連點只存一次且不誤報版本衝突", async () => {
    window.localStorage.clear();
    vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([{
      id: "file-1", analysis_revision: 3, source_type: "created", template_key: "linux",
      display_name: "套用鎖定", environment_keys: ["linux"],
      analysis_json: { items: [], total_items: 0 },
    }]);
    vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([{
      id: "assistant-1", role: "assistant", content: "已完成核對，請確認提案",
      metadata_json: {
        source_file_id: "file-1", analysis_revision: 3,
        rubric_proposal: [{ id: "version", title: "AI 新增的項目", operation: "add", detectable: "manual" }],
        item_results: [{ item_id: "version", status: "ready", operation: { id: "version" } }],
      },
    }]);
    let finishSave;
    const save = vi.spyOn(AiJudgeService, "updateFileAnalysis").mockImplementation(
      (_classId, _fileId, analysis, expected) => new Promise((resolve) => {
        finishSave = () => resolve({
          id: "file-1", analysis_revision: expected + 1, analysis_json: analysis,
        });
      }),
    );
    const { container, cleanup } = mount(
      <ConfirmProvider>
        <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />
      </ConfirmProvider>,
    );
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    const applyButton = () => [...container.querySelectorAll("button")]
      .find((button) => button.textContent.includes("同意套用"));
    expect(applyButton()).toBeTruthy();
    expect(applyButton().disabled).toBe(false);

    await act(async () => { applyButton().click(); await new Promise((resolve) => setTimeout(resolve, 0)); });
    expect(save).toHaveBeenCalledTimes(1);
    expect(applyButton().disabled).toBe(true);
    await act(async () => { applyButton().click(); await new Promise((resolve) => setTimeout(resolve, 0)); });
    expect(save).toHaveBeenCalledTimes(1);

    await act(async () => { finishSave(); await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(save).toHaveBeenCalledTimes(1);
    expect(container.querySelector('[aria-label="AI 提案"]')).toBeNull();
    expect(container.textContent).toContain("AI 新增的項目");
    cleanup();
  });
});
