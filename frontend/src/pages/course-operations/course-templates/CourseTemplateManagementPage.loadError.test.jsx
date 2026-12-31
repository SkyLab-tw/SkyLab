// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 回歸：教學環境清單首載失敗時，畫面不能顯示成「沒有符合條件的教學環境」
 * 並引導建立——那是真的空清單才該出現的狀態。載入失敗要有常駐的錯誤狀態
 * 與重試鈕（toast 會自動消失），按下重試成功後才回到表格。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, test, vi } from "vitest";
import CourseTemplateManagementPage from "./CourseTemplateManagementPage";
import { withQueryClient } from "../../../queries/testing";
import { CourseEnvironmentsService } from "../../../services/courseEnvironments";
import "../../../i18n";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));

const ENVIRONMENT = {
  id: "7",
  name: "Linux 實驗環境",
  status: "published",
  version: 3,
  usageScope: "both",
  classes: 2,
  nodes: [{ cpu: 2, memory: 4, disk: 20 }, { cpu: 4, memory: 8, disk: 40 }],
};

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

let host;
let root;

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.restoreAllMocks();
});

async function renderPage() {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/course-template-management"]}>
        <CourseTemplateManagementPage />
      </MemoryRouter>,
    ));
  });
  await flush();
}

describe("CourseTemplateManagementPage：清單載入失敗", () => {
  test("首載失敗顯示錯誤狀態與重試鈕，不顯示空清單", async () => {
    vi.spyOn(CourseEnvironmentsService, "list").mockRejectedValue(new Error("伺服器暫時無法使用"));

    await renderPage();

    expect(host.textContent).toContain("發生錯誤");
    expect([...host.querySelectorAll("button")].some((button) => button.textContent.includes("重試"))).toBe(true);
    expect(host.textContent).not.toContain("沒有符合條件的教學環境。");
  });

  test("按重試成功後顯示表格，不再顯示錯誤狀態", async () => {
    const list = vi.spyOn(CourseEnvironmentsService, "list").mockRejectedValue(new Error("伺服器暫時無法使用"));
    await renderPage();
    expect(host.textContent).toContain("發生錯誤");

    list.mockResolvedValue([ENVIRONMENT]);
    const retryButton = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("重試"));
    await act(async () => { retryButton.click(); });
    await flush();

    expect(host.textContent).toContain("Linux 實驗環境");
    expect(host.textContent).not.toContain("發生錯誤");
  });
});
