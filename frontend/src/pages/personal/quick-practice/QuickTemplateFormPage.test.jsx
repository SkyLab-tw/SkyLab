// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const { service, toast, i18n } = vi.hoisted(() => ({
  service: { getTemplate: vi.fn(), launch: vi.fn() },
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
  i18n: {
    t: (key, options) => (options ? `${key}:${JSON.stringify(options)}` : key),
    i18n: { language: "zh-TW" },
  },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => i18n }));
vi.mock("../../../services/quickPractice", () => ({ QuickPracticeService: service }));
vi.mock("../../../services/api", () => ({ isNotFound: (err) => err?.status === 404 }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => toast }));

import QuickTemplateFormPage from "./QuickTemplateFormPage";
import { nodeMemoryGb } from "./templateFolder";
import { withQueryClient } from "../../../queries/testing";

/* TanStack Query 以 macrotask 批次通知，等一個 timer tick 再看畫面 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

let host, root;
beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

function templateFixture() {
  const nodes = [1, 2, 3].map((n) => ({
    id: `n${n}`, name: `node${n}`, role: "web", type: "lxc", cpu: 1, memory_mb: 512, memory: 1, disk: 8,
  }));
  return { id: "7", name: "Tiny", nodes, duration_hours: 2, version: 1 };
}

function clickButton(text) {
  const button = [...host.querySelectorAll("button")].find((candidate) => candidate.textContent.includes(text));
  expect(button, `找不到按鈕 ${text}`).toBeTruthy();
  act(() => button.click());
  return button;
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((candidate) => candidate.textContent.includes(text));
}

it("converts a node's memory from MB without rounding to whole GB", () => {
  expect(nodeMemoryGb({ memory_mb: 512 })).toBe(0.5);
  expect(nodeMemoryGb({ memory_mb: 2048 })).toBe(2);
});

it("shows sub-GB machines and their total as they will actually be allocated", async () => {
  /* 服務層把 memory_mb 四捨五入成整數 GB 的 memory（最小 1），畫面不能拿它來顯示或加總 */
  const nodes = [1, 2, 3].map((n) => ({
    id: `n${n}`, name: `node${n}`, role: "web", type: "lxc", cpu: 1, memory_mb: 512, memory: 1, disk: 8,
  }));
  service.getTemplate.mockResolvedValue({ id: "7", name: "Tiny", nodes, duration_hours: 2, version: 1 });
  await act(async () => root.render(withQueryClient(
    <MemoryRouter initialEntries={["/quick/7"]}>
      <Routes><Route path="/quick/:id" element={<QuickTemplateFormPage />} /></Routes>
    </MemoryRouter>,
  )));
  await flush();
  expect(service.getTemplate).toHaveBeenCalledWith("7");
  expect(host.textContent).toContain('QuickTemplateFormPage.machineSpec:{"cpu":1,"memory":0.5,"disk":8}');
  expect(host.textContent).toContain('QuickTemplateFormPage.environmentTotalSpec:{"cpu":3,"memory":1.5,"disk":24}');
});

it("shows the not-found panel only for a 404", async () => {
  service.getTemplate.mockRejectedValue({ status: 404, message: "Not Found" });
  await act(async () => root.render(withQueryClient(
    <MemoryRouter initialEntries={["/quick/8"]}>
      <Routes><Route path="/quick/:id" element={<QuickTemplateFormPage />} /></Routes>
    </MemoryRouter>,
  )));
  await flush();
  expect(host.textContent).toContain("QuickTemplateFormPage.notFoundTitle");
  expect(host.textContent).not.toContain("Error.title");
});

it("shows a retryable error instead of not-found for other failures", async () => {
  service.getTemplate.mockReset();
  service.getTemplate
    .mockRejectedValueOnce({ status: 502, message: "Bad Gateway" })
    .mockResolvedValue(templateFixture());
  await act(async () => root.render(withQueryClient(
    <MemoryRouter initialEntries={["/quick/7"]}>
      <Routes><Route path="/quick/:id" element={<QuickTemplateFormPage />} /></Routes>
    </MemoryRouter>,
  )));
  await flush();
  expect(host.textContent).not.toContain("QuickTemplateFormPage.notFoundTitle");
  expect(host.textContent).toContain("Error.title");
  expect(host.textContent).toContain("Error.retry");

  clickButton("Error.retry");
  await flush();
  expect(service.getTemplate).toHaveBeenCalledTimes(2);
  expect(host.textContent).toContain('QuickTemplateFormPage.machineSpec:{"cpu":1,"memory":0.5,"disk":8}');
});

it("navigates to my resources after a successful launch", async () => {
  service.getTemplate.mockResolvedValue(templateFixture());
  service.launch.mockResolvedValue(undefined);
  await act(async () => root.render(withQueryClient(
    <MemoryRouter initialEntries={["/quick/7"]}>
      <Routes>
        <Route path="/quick/:id" element={<QuickTemplateFormPage />} />
        <Route path="/my-resources" element={<div>MyResources</div>} />
      </Routes>
    </MemoryRouter>,
  )));
  await flush();
  clickButton("QuickTemplateFormPage.launchButton");
  await flush();
  expect(service.launch).toHaveBeenCalledWith("7");
  expect(host.textContent).toContain("MyResources");
});

it("a timed-out launch warns instead of reporting failure and does not navigate away", async () => {
  service.getTemplate.mockResolvedValue(templateFixture());
  service.launch.mockRejectedValue({ timeout: true, status: 408, message: "Request timed out" });
  await act(async () => root.render(withQueryClient(
    <MemoryRouter initialEntries={["/quick/7"]}>
      <Routes>
        <Route path="/quick/:id" element={<QuickTemplateFormPage />} />
        <Route path="/my-resources" element={<div>MyResources</div>} />
      </Routes>
    </MemoryRouter>,
  )));
  await flush();
  clickButton("QuickTemplateFormPage.launchButton");
  await flush();

  expect(toast.warning).toHaveBeenCalledWith("QuickTemplateFormPage.launchTimeout");
  expect(toast.error).not.toHaveBeenCalled();
  expect(host.textContent).not.toContain("MyResources");
  /* 仍留在原頁，可以看見仍可再次操作，但已提示不要重按 */
  expect(buttonByText("QuickTemplateFormPage.launchButton")).toBeTruthy();
});

it("locks back and cancel while launching, and does not pull the user back after leaving", async () => {
  let resolveLaunch;
  service.getTemplate.mockResolvedValue(templateFixture());
  service.launch.mockImplementation(() => new Promise((resolve) => { resolveLaunch = resolve; }));
  function LeaveButton() {
    const navigate = useNavigate();
    return <button type="button" onClick={() => navigate("/other")}>LeavePage</button>;
  }
  await act(async () => root.render(withQueryClient(
    <MemoryRouter initialEntries={["/quick/7"]}>
      <LeaveButton />
      <Routes>
        <Route path="/quick/:id" element={<QuickTemplateFormPage />} />
        <Route path="/my-resources" element={<div>MyResources</div>} />
        <Route path="/other" element={<div>OtherPage</div>} />
      </Routes>
    </MemoryRouter>,
  )));
  await flush();
  clickButton("QuickTemplateFormPage.launchButton");
  await flush();
  expect(buttonByText("QuickTemplateFormPage.back").disabled).toBe(true);
  expect(buttonByText("QuickTemplateFormPage.cancel").disabled).toBe(true);

  clickButton("LeavePage");
  await flush();
  expect(host.textContent).toContain("OtherPage");

  await act(async () => { resolveLaunch(); });
  await flush();
  expect(toast.success).toHaveBeenCalledTimes(1);
  expect(host.textContent).toContain("OtherPage");
  expect(host.textContent).not.toContain("MyResources");
});

it("reports a launch error with a toast even after leaving the page", async () => {
  let rejectLaunch;
  service.getTemplate.mockResolvedValue(templateFixture());
  service.launch.mockImplementation(() => new Promise((_, reject) => { rejectLaunch = reject; }));
  function LeaveButton() {
    const navigate = useNavigate();
    return <button type="button" onClick={() => navigate("/other")}>LeavePage</button>;
  }
  await act(async () => root.render(withQueryClient(
    <MemoryRouter initialEntries={["/quick/7"]}>
      <LeaveButton />
      <Routes>
        <Route path="/quick/:id" element={<QuickTemplateFormPage />} />
        <Route path="/my-resources" element={<div>MyResources</div>} />
        <Route path="/other" element={<div>OtherPage</div>} />
      </Routes>
    </MemoryRouter>,
  )));
  await flush();
  clickButton("QuickTemplateFormPage.launchButton");
  await flush();
  clickButton("LeavePage");
  await flush();
  expect(host.textContent).toContain("OtherPage");

  await act(async () => { rejectLaunch({ status: 409, message: "已有進行中的練習" }); });
  await flush();
  expect(toast.error).toHaveBeenCalledTimes(1);
  expect(toast.error).toHaveBeenCalledWith("已有進行中的練習");
  expect(host.textContent).toContain("OtherPage");
  expect(host.textContent).not.toContain("MyResources");
});

it("warns about a timed-out launch even after leaving the page", async () => {
  let rejectLaunch;
  service.getTemplate.mockResolvedValue(templateFixture());
  service.launch.mockImplementation(() => new Promise((_, reject) => { rejectLaunch = reject; }));
  function LeaveButton() {
    const navigate = useNavigate();
    return <button type="button" onClick={() => navigate("/other")}>LeavePage</button>;
  }
  await act(async () => root.render(withQueryClient(
    <MemoryRouter initialEntries={["/quick/7"]}>
      <LeaveButton />
      <Routes>
        <Route path="/quick/:id" element={<QuickTemplateFormPage />} />
        <Route path="/my-resources" element={<div>MyResources</div>} />
        <Route path="/other" element={<div>OtherPage</div>} />
      </Routes>
    </MemoryRouter>,
  )));
  await flush();
  clickButton("QuickTemplateFormPage.launchButton");
  await flush();
  clickButton("LeavePage");
  await flush();
  expect(host.textContent).toContain("OtherPage");

  await act(async () => { rejectLaunch({ timeout: true, status: 408, message: "Request timed out" }); });
  await flush();
  expect(toast.warning).toHaveBeenCalledWith("QuickTemplateFormPage.launchTimeout");
  expect(toast.error).not.toHaveBeenCalled();
  expect(host.textContent).toContain("OtherPage");
  expect(host.textContent).not.toContain("MyResources");
});
