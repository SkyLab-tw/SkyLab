// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

import { act } from "react";
import { createRoot } from "react-dom/client";
import { notifyManager } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const toastApi = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => toastApi }));

import { RubricsTab } from "./AiJudgePanel";
import { AiJudgeService } from "../../../services/aiJudge";
import { ConfirmProvider } from "../../../components/ConfirmDialog/ConfirmProvider";
import { aiJudgeKeys } from "../../../queries/aiJudge";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import i18n from "../../../i18n";

const tt = (key) => i18n.t(`AiJudgePanel.${key}`, { ns: "teaching" });
const originalScrollIntoView = Element.prototype.scrollIntoView;
const wait = (ms) => act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });
let queryClient;

beforeEach(() => {
  /* TanStack Query 預設用 setTimeout(0) 通知元件；改成同步通知，讀取結果在同一個 act 裡就上畫面 */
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
  Object.values(toastApi).forEach((fn) => fn.mockReset());
});

function file(title, revision) {
  return {
    id: "file-1",
    template_key: "linux",
    environment_keys: ["linux"],
    analysis_revision: revision,
    source_type: "created",
    display_name: "測試檢查表",
    updated_at: "2026-10-01T00:00:00Z",
    analysis_json: {
      items: [{ id: "item-1", title, checked: false, detectable: "manual", judgement_mode: "ai", check_steps: [] }],
      total_items: 1,
    },
  };
}

async function setup() {
  const listFiles = vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([file("舊標題", 3)]);
  vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([]);
  const sendMessage = vi.spyOn(AiJudgeService, "sendSessionMessage").mockResolvedValue({});
  const save = vi.spyOn(AiJudgeService, "updateFileAnalysis")
    .mockRejectedValue(Object.assign(new Error("伺服器暫時無法使用"), { status: 503 }));

  Element.prototype.scrollIntoView = vi.fn();
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(withQueryClient(
      <ConfirmProvider>
        <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />
      </ConfirmProvider>,
      queryClient,
    ));
  });
  await wait(20);

  const titleInput = () => container.querySelector("td textarea");
  const setValue = (element, value) => act(() => {
    const proto = Object.getPrototypeOf(element);
    Object.getOwnPropertyDescriptor(proto, "value").set.call(element, value);
    element.dispatchEvent(new Event("input", { bubbles: true }));
  });

  // 編輯標題 → debounce 後自動儲存失敗（503）
  setValue(titleInput(), "新標題");
  await wait(750);

  const cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return { container, titleInput, setValue, listFiles, sendMessage, save, cleanup };
}

const unsavedNotice = (container) => container.querySelector('[data-autosave-status="unsaved"]');
const buttonWith = (container, text) => [...container.querySelectorAll("button")].find((b) => b.textContent.includes(text));

describe("RubricsTab 自動儲存失敗（409 以外）", () => {
  test("保留修改並標示未儲存；背景重抓不覆蓋；手動重試存的是同一份修改", async () => {
    const view = await setup();
    expect(view.save).toHaveBeenCalledTimes(1);
    expect(view.titleInput().value).toBe("新標題");
    expect(unsavedNotice(view.container)).not.toBeNull();
    expect(unsavedNotice(view.container).textContent).toContain(tt("unsavedTitle"));
    expect(toastApi.error).toHaveBeenCalledWith("伺服器暫時無法使用");

    /* 背景刷新拿到伺服器上的舊內容，不能把畫面上的修改蓋掉 */
    act(() => { void queryClient.refetchQueries({ queryKey: aiJudgeKeys.files("class-1") }); });
    await wait(10);
    expect(view.listFiles).toHaveBeenCalledTimes(2);
    expect(view.titleInput().value).toBe("新標題");

    view.save.mockImplementation(async (_classId, _fileId, analysis, expected) => ({
      ...file(analysis.items[0].title, expected + 1),
      analysis_json: analysis,
    }));
    await act(async () => buttonWith(view.container, tt("unsavedRetryBtn")).click());
    await wait(10);

    expect(view.save.mock.calls.at(-1)[2].items[0].title).toBe("新標題");
    expect(view.save.mock.calls.at(-1)[3]).toBe(3);
    expect(unsavedNotice(view.container)).toBeNull();
    expect(view.titleInput().value).toBe("新標題");
    expect(toastApi.success).toHaveBeenCalledWith(tt("unsavedRetrySucceeded"));
    view.cleanup();
  });

  test("有未儲存的修改時不傳送給助理，保留輸入草稿並說明原因", async () => {
    const view = await setup();
    const textarea = view.container.querySelector("textarea[aria-label]");
    view.setValue(textarea, "幫我檢查這份檢查表");
    await act(async () => {
      textarea.closest("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await wait(10);

    expect(view.sendMessage).not.toHaveBeenCalled();
    expect(toastApi.error).toHaveBeenCalledWith(tt("unsavedBlocksChat"));
    expect(view.container.querySelector("textarea[aria-label]").value).toBe("幫我檢查這份檢查表");
    expect(unsavedNotice(view.container)).not.toBeNull();
    view.cleanup();
  });

  test("有未儲存的修改時不製作腳本，顯示明確原因", async () => {
    const view = await setup();
    expect(view.container.textContent).toContain(tt("unsavedBuildHint"));
    await act(async () => buttonWith(view.container, tt("saveAndBuildBtn")).click());
    await wait(10);

    expect(view.sendMessage).not.toHaveBeenCalled();
    expect(view.container.textContent).toContain(tt("unsavedBlocksBuild"));
    expect(toastApi.error).toHaveBeenCalledWith(tt("unsavedBlocksBuild"));
    expect(view.titleInput().value).toBe("新標題");
    view.cleanup();
  });

  test("製作前重試儲存成功就照常往下走", async () => {
    const view = await setup();
    view.save.mockImplementation(async (_classId, _fileId, analysis, expected) => ({
      ...file(analysis.items[0].title, expected + 1),
      analysis_json: analysis,
    }));
    await act(async () => buttonWith(view.container, tt("saveAndBuildBtn")).click());
    await wait(10);

    expect(view.save.mock.calls[1][2].items[0].title).toBe("新標題");
    expect(view.sendMessage).toHaveBeenCalled();
    expect(view.sendMessage.mock.calls[0][3]).toBe(4);
    view.cleanup();
  });
});

describe("RubricsTab 自動儲存結果不明後撞 409 的恢復", () => {
  test("第一次已存到伺服器但回應逾時，期間又有新輸入時，以新版號重存新輸入", async () => {
    let serverHasFirstSave = false;
    vi.spyOn(AiJudgeService, "listFiles").mockImplementation(async () => (
      serverHasFirstSave ? [file("新標題", 4)] : [file("舊標題", 3)]
    ));
    vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([]);
    let saveCalls = 0;
    const save = vi.spyOn(AiJudgeService, "updateFileAnalysis")
      .mockImplementation(async (_classId, _fileId, analysis, expected) => {
        saveCalls += 1;
        if (saveCalls === 1) {
          serverHasFirstSave = true;
          throw Object.assign(new Error("逾時"), { status: 408, timeout: true });
        }
        if (saveCalls === 2) {
          throw Object.assign(new Error("conflict"), { status: 409 });
        }
        return { ...file(analysis.items[0].title, expected + 1), analysis_json: analysis };
      });

    Element.prototype.scrollIntoView = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    act(() => {
      root.render(withQueryClient(
        <ConfirmProvider>
          <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />
        </ConfirmProvider>,
        queryClient,
      ));
    });
    await wait(20);

    const titleInput = () => container.querySelector("td textarea");
    const setValue = (element, value) => act(() => {
      const proto = Object.getPrototypeOf(element);
      Object.getOwnPropertyDescriptor(proto, "value").set.call(element, value);
      element.dispatchEvent(new Event("input", { bubbles: true }));
    });

    setValue(titleInput(), "新標題");
    await wait(750);
    expect(save).toHaveBeenCalledTimes(1);
    expect(unsavedNotice(container)).not.toBeNull();

    // 等待期間老師又改了內容；重試時帶舊版號撞 409，但伺服器其實已有第一份
    setValue(titleInput(), "新標題（續）");
    await act(async () => buttonWith(container, tt("unsavedRetryBtn")).click());
    await wait(10);

    expect(save).toHaveBeenCalledTimes(3);
    expect(save.mock.calls[1][3]).toBe(3);
    expect(save.mock.calls[2][2].items[0].title).toBe("新標題（續）");
    expect(save.mock.calls[2][3]).toBe(4);
    expect(titleInput().value).toBe("新標題（續）");
    expect(unsavedNotice(container)).toBeNull();
    expect(toastApi.error).not.toHaveBeenCalledWith(tt("rubricConflict"));

    act(() => root.unmount());
    container.remove();
  });

  test("連續兩次結果不明後撞 409 時，仍能用較早已提交的那份恢復並重存最新輸入", async () => {
    /* 伺服器狀態：第一次送出「新標題」實際已提交（版號 3→4）但回應逾時，
       第二次送出「新標題（續）」斷線伺服器仍是「新標題」，
       第三次重試版號不符撞 409，恢復後以新版號 4 重存才成功。 */
    let serverTitle = "舊標題";
    let serverRevision = 3;
    vi.spyOn(AiJudgeService, "listFiles").mockImplementation(async () => (
      [file(serverTitle, serverRevision)]
    ));
    vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([]);
    let saveCalls = 0;
    const save = vi.spyOn(AiJudgeService, "updateFileAnalysis")
      .mockImplementation(async (_classId, _fileId, analysis, expected) => {
        saveCalls += 1;
        if (saveCalls === 1) {
          serverTitle = analysis.items[0].title;
          serverRevision += 1;
          throw Object.assign(new Error("逾時"), { status: 408, timeout: true });
        }
        if (saveCalls === 2) {
          throw new TypeError("Failed to fetch");
        }
        if (saveCalls === 3) {
          throw Object.assign(new Error("conflict"), { status: 409 });
        }
        serverTitle = analysis.items[0].title;
        serverRevision = expected + 1;
        return { ...file(analysis.items[0].title, expected + 1), analysis_json: analysis };
      });

    Element.prototype.scrollIntoView = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    act(() => {
      root.render(withQueryClient(
        <ConfirmProvider>
          <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />
        </ConfirmProvider>,
        queryClient,
      ));
    });
    await wait(20);

    const titleInput = () => container.querySelector("td textarea");
    const setValue = (element, value) => act(() => {
      const proto = Object.getPrototypeOf(element);
      Object.getOwnPropertyDescriptor(proto, "value").set.call(element, value);
      element.dispatchEvent(new Event("input", { bubbles: true }));
    });

    setValue(titleInput(), "新標題");
    await wait(750);
    expect(save).toHaveBeenCalledTimes(1);
    expect(serverTitle).toBe("新標題");
    expect(serverRevision).toBe(4);
    expect(unsavedNotice(container)).not.toBeNull();

    // 等待期間老師又改了內容；debounce 後第二次送出斷線，伺服器仍是第一份
    setValue(titleInput(), "新標題（續）");
    await wait(750);
    expect(save).toHaveBeenCalledTimes(2);
    expect(save.mock.calls[1][2].items[0].title).toBe("新標題（續）");
    expect(save.mock.calls[1][3]).toBe(3);
    expect(serverTitle).toBe("新標題");
    expect(unsavedNotice(container)).not.toBeNull();

    // 手動重試撞 409：恢復應比對到較早已提交的第一份，採用版號 4 重存最新輸入
    await act(async () => buttonWith(container, tt("unsavedRetryBtn")).click());
    await wait(10);

    expect(save).toHaveBeenCalledTimes(4);
    expect(save.mock.calls[2][3]).toBe(3);
    expect(save.mock.calls[3][2].items[0].title).toBe("新標題（續）");
    expect(save.mock.calls[3][3]).toBe(4);
    expect(titleInput().value).toBe("新標題（續）");
    expect(unsavedNotice(container)).toBeNull();
    expect(toastApi.error).not.toHaveBeenCalledWith(tt("rubricConflict"));

    act(() => root.unmount());
    container.remove();
  });
});

describe("RubricsTab 套用 AI 提案時儲存失敗", () => {
  const initialFile = () => ({
    ...file("既有項目", 3),
    analysis_json: { items: [], total_items: 0 },
  });

  async function mountWithProposal(error, listFilesImpl) {
    await i18n.changeLanguage("zh-TW");
    const listFiles = listFilesImpl
      ? vi.spyOn(AiJudgeService, "listFiles").mockImplementation(listFilesImpl)
      : vi.spyOn(AiJudgeService, "listFiles").mockResolvedValue([initialFile()]);
    vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([{
      id: "assistant-1", role: "assistant", content: "已完成核對，請確認提案",
      metadata_json: {
        source_file_id: "file-1", analysis_revision: 3,
        rubric_proposal: [{ id: "version", title: "AI 新增的項目", operation: "add", detectable: "manual" }],
        item_results: [{ item_id: "version", status: "ready", operation: { id: "version" } }],
      },
    }]);
    const save = vi.spyOn(AiJudgeService, "updateFileAnalysis").mockRejectedValue(error);
    Element.prototype.scrollIntoView = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(withQueryClient(
      <ConfirmProvider><RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} /></ConfirmProvider>,
      queryClient,
    )));
    await wait(20);
    expect(container.querySelector('[aria-label="AI 提案"]')).toBeTruthy();
    await act(async () => buttonWith(container, tt("applyBtn")).click());
    await wait(10);
    const cleanup = () => {
      act(() => root.unmount());
      container.remove();
    };
    return { container, save, listFiles, cleanup };
  }

  test("非 409：保留套用後的內容並標成未儲存，提案收起來避免重複套用", async () => {
    const view = await mountWithProposal(Object.assign(new Error("逾時"), { status: 504 }));
    expect(view.save).toHaveBeenCalledTimes(1);
    expect(view.container.querySelector('[aria-label="AI 提案"]')).toBeNull();
    expect(view.container.querySelector("td textarea").value).toBe("AI 新增的項目");
    expect(unsavedNotice(view.container)).not.toBeNull();
    expect(toastApi.success).not.toHaveBeenCalledWith(tt("proposalApplied"));
    view.cleanup();
  });

  test("409：重抓到伺服器較新版本後換上新內容，下一次編輯以新版本送出", async () => {
    let listCalls = 0;
    const view = await mountWithProposal(
      Object.assign(new Error("conflict"), { status: 409 }),
      async () => {
        listCalls += 1;
        if (listCalls === 1) return [initialFile()];
        /* 延遲回應：立即退回先發生，重抓到的版本才會由同步效果換上畫面 */
        await new Promise((resolve) => setTimeout(resolve, 20));
        return [file("別人新增的項目", 4)];
      },
    );
    await wait(50);
    expect(view.listFiles).toHaveBeenCalledTimes(2);
    expect(view.container.querySelector("td textarea").value).toBe("別人新增的項目");
    expect(unsavedNotice(view.container)).toBeNull();
    expect(toastApi.error).toHaveBeenCalledWith(tt("rubricConflict"));

    view.save.mockImplementation(async (_classId, _fileId, analysis, expected) => ({
      ...file(analysis.items[0].title, expected + 1),
      analysis_json: analysis,
    }));
    const titleInput = view.container.querySelector("td textarea");
    act(() => {
      const proto = Object.getPrototypeOf(titleInput);
      Object.getOwnPropertyDescriptor(proto, "value").set.call(titleInput, "別人新增的項目（已編輯）");
      titleInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await wait(750);

    expect(view.save).toHaveBeenCalledTimes(2);
    expect(view.save.mock.calls.at(-1)[2].items[0].title).toBe("別人新增的項目（已編輯）");
    expect(view.save.mock.calls.at(-1)[3]).toBe(4);
    view.cleanup();
  });

  test("409：重抓尚未回來時已先退回套用前的內容", async () => {
    let listCalls = 0;
    const view = await mountWithProposal(
      Object.assign(new Error("conflict"), { status: 409 }),
      () => {
        listCalls += 1;
        return listCalls === 1 ? Promise.resolve([initialFile()]) : new Promise(() => {});
      },
    );
    await wait(20);
    expect(view.listFiles).toHaveBeenCalledTimes(2);
    expect(view.container.querySelector("td textarea")).toBeNull();
    expect(unsavedNotice(view.container)).toBeNull();
    expect(toastApi.error).toHaveBeenCalledWith(tt("rubricConflict"));
    view.cleanup();
  });
});
