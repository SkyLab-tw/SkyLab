// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 班級票券上的上課時間：一週上好幾次的班級每個時段各一行
 * （票面的值不換行，全部擠在一行會超出票券）。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, test, vi } from "vitest";
import ClassManagementPage from "./ClassManagementPage";
import { withQueryClient } from "../../../queries/testing";
import { TeachingClassesService } from "../../../services/teachingClasses";
import "../../../i18n";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));

let cleanup = null;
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

async function mount(rows) {
  vi.spyOn(TeachingClassesService, "list").mockResolvedValue({ data: rows });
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

/** 票券上「上課時間」那一格的每一行 */
function scheduleLines(container) {
  const label = [...container.querySelectorAll("span")].find((node) => node.firstChild?.nodeValue === "上課時間");
  return [...label.parentElement.children].slice(1).map((node) => node.textContent);
}

test("a once-a-week class shows its schedule on one line", async () => {
  const container = await mount([classRow()]);

  expect(scheduleLines(container)).toEqual(["每週二 13:10–16:00"]);
});

test("a class that meets twice a week shows one line per slot", async () => {
  const container = await mount([classRow({
    schedule_slots: [
      { id: "s1", weekday: 1, start_time: "13:10:00", end_time: "16:00:00" },
      { id: "s2", weekday: 3, start_time: "09:10:00", end_time: "12:00:00" },
    ],
  })]);

  expect(scheduleLines(container)).toEqual(["每週二 13:10–16:00", "週四 09:10–12:00"]);
});
