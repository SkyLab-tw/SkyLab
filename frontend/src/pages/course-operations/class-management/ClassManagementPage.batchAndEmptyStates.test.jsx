// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import ClassManagementPage from "./ClassManagementPage";
import { withQueryClient } from "../../../queries/testing";
import { TeachingClassesService } from "../../../services/teachingClasses";
import "../../../i18n";

const mocks = vi.hoisted(() => ({
  confirm: vi.fn(),
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  toastWarning: vi.fn(),
  toastInfo: vi.fn(),
}));

vi.mock("sonner", () => ({
  toast: {
    error: mocks.toastError,
    success: mocks.toastSuccess,
    warning: mocks.toastWarning,
    info: mocks.toastInfo,
  },
}));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));

let cleanup = null;
beforeEach(() => {
  mocks.confirm.mockReset();
  mocks.toastError.mockReset();
  mocks.toastSuccess.mockReset();
  mocks.toastWarning.mockReset();
  mocks.toastInfo.mockReset();
});
afterEach(() => {
  cleanup?.();
  cleanup = null;
  vi.restoreAllMocks();
});

/* TanStack Query 的通知走 setTimeout(0)：先等一個 timer tick 再清 microtask */
async function flush() {
  await new Promise((resolve) => setTimeout(resolve, 0));
  for (let i = 0; i < 5; i += 1) await Promise.resolve();
}

async function mount() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/class-management"]}>
        <ClassManagementPage />
      </MemoryRouter>,
    ));
  });
  await act(async () => {
    await flush();
    await flush();
  });
  cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return container;
}

function classRow(overrides = {}) {
  return {
    id: "c1",
    name: "網路實務",
    term: "115-1",
    status: "active",
    start_date: "2026-09-07",
    end_date: "2027-01-10",
    schedule_slots: [{ id: "s1", weekday: 1, start_time: "13:10:00", end_time: "16:00:00" }],
    boot_lead_minutes: 10,
    member_count: 20,
    weeks: [],
    machine_nodes: [{ node_key: "web" }],
    ready_machines: 20,
    total_machines: 20,
    ...overrides,
  };
}

function buttonByText(container, text) {
  return [...container.querySelectorAll("button")].find((button) => button.textContent.includes(text));
}

function checkboxByClass(container, name) {
  return container.querySelector(`input[type="checkbox"][aria-label="選取 ${name}"]`);
}

async function click(element) {
  await act(async () => {
    element.click();
    await flush();
  });
}

describe("批量封存的確認框", () => {
  test("只算已建好的機器，準備中的班級不會把預計台數算進去", async () => {
    vi.spyOn(TeachingClassesService, "list").mockResolvedValue({ data: [
      classRow({ id: "c1", name: "準備中的班級", status: "planning", ready_machines: 0, total_machines: 40 }),
      classRow({ id: "c2", name: "已建好的班級", ready_machines: 3, total_machines: 20 }),
    ] });
    mocks.confirm.mockResolvedValue(false);
    const container = await mount();

    await click(checkboxByClass(container, "準備中的班級"));
    await click(checkboxByClass(container, "已建好的班級"));
    await click(buttonByText(container, "封存並回收"));

    expect(mocks.confirm).toHaveBeenCalledTimes(1);
    const message = mocks.confirm.mock.calls[0][0].message;
    expect(message).toContain("已建立的 3 台");
    expect(message).not.toContain("60 台");
  });
});

describe("批量封存的結果提示", () => {
  test("同時有封存失敗與回收未送出時，兩種情況都要提及", async () => {
    vi.spyOn(TeachingClassesService, "list").mockResolvedValue({ data: [
      classRow({ id: "c1", name: "成功班級" }),
      classRow({ id: "c2", name: "回收失敗班級" }),
      classRow({ id: "c3", name: "封存失敗班級" }),
    ] });
    vi.spyOn(TeachingClassesService, "archive").mockImplementation((classId) => {
      if (classId === "c1") return Promise.resolve({ reclaim: { failed: [] } });
      if (classId === "c2") {
        return Promise.resolve({ reclaim: { failed: [{ vmid: 101 }, { vmid: 102 }, { vmid: 103 }, { vmid: 104 }] } });
      }
      return Promise.reject(new Error("請求逾時"));
    });
    mocks.confirm.mockResolvedValue(true);
    const container = await mount();

    await click(checkboxByClass(container, "成功班級"));
    await click(checkboxByClass(container, "回收失敗班級"));
    await click(checkboxByClass(container, "封存失敗班級"));
    await click(buttonByText(container, "封存並回收"));
    await act(async () => {
      await flush();
      await flush();
    });

    expect(mocks.toastError).toHaveBeenCalledTimes(1);
    const message = mocks.toastError.mock.calls[0][0];
    expect(message).toContain("失敗 1 班");
    expect(message).toContain("4 台機器未送出回收");
  });
});

describe("班級清單載入失敗", () => {
  test("顯示錯誤狀態與重試按鈕，不顯示「還沒有任何班級」，重試成功後列出班級", async () => {
    vi.spyOn(TeachingClassesService, "list")
      .mockRejectedValueOnce(new Error("伺服器暫時無法使用"))
      .mockResolvedValue({ data: [classRow()] });
    const container = await mount();

    expect(container.textContent).toContain("發生錯誤");
    expect(container.textContent).not.toContain("還沒有任何班級");
    await click(buttonByText(container, "重試"));

    expect(container.textContent).toContain("網路實務");
  });
});

describe("只有已封存班級", () => {
  test("顯示「目前沒有進行中的班級」，按顯示已結束後列出已封存班級", async () => {
    vi.spyOn(TeachingClassesService, "list").mockResolvedValue({ data: [
      classRow({ id: "c1", name: "已結束甲班", status: "archived" }),
      classRow({ id: "c2", name: "已結束乙班", status: "archived" }),
    ] });
    const container = await mount();

    expect(container.textContent).toContain("目前沒有進行中的班級");
    expect(container.textContent).not.toContain("沒有符合搜尋或篩選條件的班級");
    await click(buttonByText(container, "顯示已結束（2）"));

    expect(container.textContent).toContain("已結束甲班");
    expect(container.textContent).toContain("已結束乙班");
  });

  test("有進行中的班級時，篩選後沒有結果仍顯示清除篩選", async () => {
    vi.spyOn(TeachingClassesService, "list").mockResolvedValue({ data: [classRow()] });
    const container = await mount();

    await click(buttonByText(container, "準備中"));

    expect(container.textContent).toContain("沒有符合搜尋或篩選條件的班級");
    await click(buttonByText(container, "清除篩選"));

    expect(container.textContent).toContain("網路實務");
  });
});
