// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

import { act } from "react";
import { createRoot } from "react-dom/client";
import { notifyManager } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const toastApi = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }));
const confirmState = vi.hoisted(() => ({ resolve: null, promise: null }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => toastApi }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({
  useConfirm: () => () => {
    confirmState.promise = new Promise((resolve) => { confirmState.resolve = resolve; });
    return confirmState.promise;
  },
}));

import { RubricsTab } from "./AiJudgePanel";
import { AiJudgeService } from "../../../services/aiJudge";
import { aiJudgeKeys } from "../../../queries/aiJudge";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import i18n from "../../../i18n";

const originalScrollIntoView = Element.prototype.scrollIntoView;
const wait = (ms) => act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });
let queryClient;

beforeEach(() => {
  notifyManager.setScheduler((callback) => callback());
  queryClient = createTestQueryClient();
});

afterEach(() => {
  Element.prototype.scrollIntoView = originalScrollIntoView;
  notifyManager.setScheduler((callback) => setTimeout(callback, 0));
  queryClient.clear();
  vi.restoreAllMocks();
  Object.values(toastApi).forEach((fn) => fn.mockReset());
});

function fileWith(items, revision) {
  return {
    id: "file-1",
    template_key: "linux",
    environment_keys: ["linux"],
    analysis_revision: revision,
    source_type: "created",
    display_name: "刪除競態",
    updated_at: "2026-09-15T00:00:00Z",
    analysis_json: { items, total_items: items.length },
  };
}

const item = (id, title) => ({
  id, title, checked: false, detectable: "manual", judgement_mode: "ai", check_steps: [],
});

async function mountTab() {
  Element.prototype.scrollIntoView = vi.fn();
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(withQueryClient(
      <RubricsTab classId="class-1" judgeSession={{ id: "session-1", selected_file_id: "file-1" }} />,
      queryClient,
    ));
  });
  await wait(20);
  return {
    container,
    cleanup: () => { act(() => root.unmount()); container.remove(); },
  };
}

describe("RubricsTab 刪除項目確認期間版本改變", () => {
  test("確認視窗開著時換上較新版本，確認後中止且不送出舊內容", async () => {
    const listFiles = vi.spyOn(AiJudgeService, "listFiles")
      .mockResolvedValue([fileWith([item("item-1", "第一項"), item("item-2", "第二項")], 3)]);
    vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([]);
    const save = vi.spyOn(AiJudgeService, "updateFileAnalysis").mockResolvedValue({});
    const { container, cleanup } = await mountTab();
    const deleteButton = container.querySelector('button[aria-label="刪除第 2 項：第二項"]');
    expect(deleteButton).toBeTruthy();

    await act(async () => { deleteButton.click(); await new Promise((resolve) => setTimeout(resolve, 0)); });
    expect(confirmState.resolve).toBeTruthy();

    /* 確認視窗開著時別處已存成版本 4，背景重抓換上新內容 */
    listFiles.mockResolvedValue([fileWith([item("item-1", "第一項（已修改）"), item("item-2", "第二項")], 4)]);
    act(() => { void queryClient.refetchQueries({ queryKey: aiJudgeKeys.files("class-1") }); });
    await wait(20);
    expect(container.querySelector("td textarea").value).toBe("第一項（已修改）");

    await act(async () => { confirmState.resolve(true); await new Promise((resolve) => setTimeout(resolve, 10)); });

    expect(save).not.toHaveBeenCalled();
    expect(toastApi.error).toHaveBeenCalledWith(
      i18n.t("AiJudgePanel.rubricConflict", { ns: "teaching" }),
    );
    cleanup();
  });

  test("版本未變時確認後照常刪除該項目", async () => {
    vi.spyOn(AiJudgeService, "listFiles")
      .mockResolvedValue([fileWith([item("item-1", "第一項"), item("item-2", "第二項")], 3)]);
    vi.spyOn(AiJudgeService, "listSessionMessages").mockResolvedValue([]);
    const save = vi.spyOn(AiJudgeService, "updateFileAnalysis")
      .mockImplementation(async (_classId, _fileId, analysis, expected) => ({
        ...fileWith(analysis.items, expected + 1),
        analysis_json: analysis,
      }));
    const { container, cleanup } = await mountTab();
    const deleteButton = container.querySelector('button[aria-label="刪除第 2 項：第二項"]');
    expect(deleteButton).toBeTruthy();

    await act(async () => { deleteButton.click(); await new Promise((resolve) => setTimeout(resolve, 0)); });
    await act(async () => { confirmState.resolve(true); await new Promise((resolve) => setTimeout(resolve, 750)); });

    expect(save).toHaveBeenCalledTimes(1);
    expect(save.mock.calls[0][2].items.map((entry) => entry.id)).toEqual(["item-1"]);
    expect(save.mock.calls[0][3]).toBe(3);
    cleanup();
  });
});
