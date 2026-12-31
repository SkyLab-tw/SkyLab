// @vitest-environment happy-dom
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const listMock = vi.fn();
const retryMock = vi.fn();
const listMyMock = vi.fn();

vi.mock("react-i18next", async (original) => ({
  ...await original(),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));
vi.mock("../../../services/vmRequests", () => ({
  VmRequestsService: {
    list: (...args) => listMock(...args),
    retry: (...args) => retryMock(...args),
    cancel: vi.fn(),
  },
}));
vi.mock("../../../services/specChangeRequests", () => ({
  SpecChangeRequestsService: {
    listMy: (...args) => listMyMock(...args),
    apply: vi.fn(),
    cancel: vi.fn(),
  },
  canApplySpecRequest: () => false,
  canCancelSpecRequest: () => false,
  specRequestChangeLabel: () => "",
  specRequestDisplayStatus: () => ({ key: "pending", labelKey: "spec.pending", color: "info" }),
  isDirectSpecRequest: () => false,
  gpuApplyConfirmMessage: () => null,
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { role: "student" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("./RequestFormPage", () => ({
  default: ({ initialPrefill, onBack }) => (
    <div>
      <button type="button" data-testid="fake-back" onClick={onBack}>back</button>
      <span data-testid="prefill-display">{initialPrefill ? JSON.stringify(initialPrefill) : "null"}</span>
    </div>
  ),
}));

const { default: RequestsPage } = await import("./RequestsPage");
const { withQueryClient } = await import("../../../queries/testing");

function NavProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <div>
      <button type="button" data-testid="nav-list" onClick={() => navigate("/my-requests")}>nav-list</button>
      <button type="button" data-testid="nav-create" onClick={() => navigate("/my-requests", { state: { create: true } })}>
        nav-create
      </button>
      <span data-testid="location-state">{JSON.stringify(location.state ?? null)}</span>
    </div>
  );
}

let host, root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage(initialEntries) {
  await act(async () =>
    root.render(
      withQueryClient(
        <MemoryRouter initialEntries={initialEntries}>
          <RequestsPage />
          <NavProbe />
        </MemoryRouter>,
      ),
    ),
  );
  await flush();
}

async function click(element) {
  await act(async () => element.dispatchEvent(new MouseEvent("click", { bubbles: true })));
  await flush();
}

/* 假計時器的版本：輪詢與逾時都要靠推進計時器觸發，real timer 的 flush 不適用 */
async function advance(ms) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

async function renderPageFake(initialEntries) {
  await act(async () => {
    root.render(
      withQueryClient(
        <MemoryRouter initialEntries={initialEntries}>
          <RequestsPage />
          <NavProbe />
        </MemoryRouter>,
      ),
    );
  });
  await advance(10);
  await advance(10);
}

async function clickFake(element) {
  await act(async () => element.dispatchEvent(new MouseEvent("click", { bubbles: true })));
  await advance(10);
  await advance(10);
}

const FAILED_REQUEST = {
  id: "r1", hostname: "lab-01", resource_type: "vm", status: "approved",
  cores: 2, memory: 4096, disk_size: 20, vmid: null, provisioning_status: "failed",
  provisioning_error: "boom", created_at: "2026-12-01T06:00:00Z",
};

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  listMyMock.mockResolvedValue({ data: [] });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.useRealTimers();
});

it("shows re-provisioning and disables retry after a retry that still returns failed", async () => {
  listMock.mockResolvedValue({ data: [FAILED_REQUEST] });
  retryMock.mockResolvedValue(FAILED_REQUEST);

  await renderPage([{ pathname: "/my-requests" }]);
  expect(host.textContent).toContain("RequestsPage.statusProvisionFailed");

  const retry = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("RequestRow.retry"));
  expect(retry).toBeTruthy();
  await click(retry);

  expect(retryMock).toHaveBeenCalledTimes(1);
  expect(host.textContent).toContain("RequestsPage.statusRetrying");
  expect(host.textContent).not.toContain("RequestsPage.statusProvisionFailed");
  const queued = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("RequestsPage.statusRetrying"));
  expect(queued?.disabled).toBe(true);
});

it("does not mark a retry as queued when the response already left failed", async () => {
  listMock.mockResolvedValue({ data: [FAILED_REQUEST] });
  retryMock.mockResolvedValue({ ...FAILED_REQUEST, provisioning_status: "running" });

  await renderPage([{ pathname: "/my-requests" }]);
  const retry = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("RequestRow.retry"));
  await click(retry);

  expect(host.textContent).toContain("RequestsPage.statusProvisioning");
  expect(host.textContent).not.toContain("RequestsPage.statusRetrying");
});

it("clears the retrying marker when a refetch returns a different provisioning error", async () => {
  listMock.mockResolvedValueOnce({ data: [FAILED_REQUEST] });
  listMock.mockResolvedValue({ data: [{ ...FAILED_REQUEST, provisioning_error: "NEW ERROR" }] });
  retryMock.mockResolvedValue(FAILED_REQUEST);

  vi.useFakeTimers();
  await renderPageFake([{ pathname: "/my-requests" }]);
  expect(host.textContent).toContain("RequestsPage.statusProvisionFailed");

  const retry = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("RequestRow.retry"));
  expect(retry).toBeTruthy();
  await clickFake(retry);

  expect(host.textContent).toContain("RequestsPage.statusRetrying");
  expect(host.textContent).not.toContain("RequestsPage.statusProvisionFailed");

  await advance(5_000);
  await advance(10);

  expect(host.textContent).toContain("RequestsPage.statusProvisionFailed");
  expect(host.textContent).not.toContain("RequestsPage.statusRetrying");
  const retryAgain = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("RequestRow.retry"));
  expect(retryAgain).toBeTruthy();
  expect(retryAgain.disabled).toBe(false);
});

it("clears the retrying marker after the maximum wait even when the error never changes", async () => {
  listMock.mockResolvedValue({ data: [FAILED_REQUEST] });
  retryMock.mockResolvedValue(FAILED_REQUEST);

  vi.useFakeTimers();
  await renderPageFake([{ pathname: "/my-requests" }]);

  const retry = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("RequestRow.retry"));
  expect(retry).toBeTruthy();
  await clickFake(retry);
  expect(host.textContent).toContain("RequestsPage.statusRetrying");

  await advance(119_000);
  await advance(10);
  expect(host.textContent).toContain("RequestsPage.statusRetrying");

  await advance(2_000);
  await advance(10);
  expect(host.textContent).toContain("RequestsPage.statusProvisionFailed");
  expect(host.textContent).not.toContain("RequestsPage.statusRetrying");
  const retryAgain = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("RequestRow.retry"));
  expect(retryAgain).toBeTruthy();
  expect(retryAgain.disabled).toBe(false);
});

it("refetches about five seconds after a retry and shows provisioning when the list turns running", async () => {
  listMock.mockResolvedValueOnce({ data: [FAILED_REQUEST] });
  listMock.mockResolvedValue({ data: [{ ...FAILED_REQUEST, provisioning_status: "running" }] });
  retryMock.mockResolvedValue(FAILED_REQUEST);

  vi.useFakeTimers();
  await renderPageFake([{ pathname: "/my-requests" }]);
  expect(listMock).toHaveBeenCalledTimes(1);

  const retry = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("RequestRow.retry"));
  expect(retry).toBeTruthy();
  await clickFake(retry);
  expect(host.textContent).toContain("RequestsPage.statusRetrying");
  expect(listMock).toHaveBeenCalledTimes(1);

  await advance(5_000);
  await advance(10);

  expect(listMock.mock.calls.length).toBeGreaterThanOrEqual(2);
  expect(host.textContent).toContain("RequestsPage.statusProvisioning");
  expect(host.textContent).not.toContain("RequestsPage.statusRetrying");
});

it("shows an error instead of the empty state when only the spec-change list fails", async () => {
  listMock.mockResolvedValue({ data: [] });
  listMyMock.mockRejectedValue(new Error("500"));

  await renderPage([{ pathname: "/my-requests" }]);

  expect(host.textContent).toContain("Error.retry");
  expect(host.textContent).not.toContain("RequestsPage.emptyTitle");
});

it("keeps the main list and shows a spec-section error when the spec-change list fails", async () => {
  listMock.mockResolvedValue({ data: [{ ...FAILED_REQUEST, provisioning_status: "idle", provisioning_error: null }] });
  listMyMock.mockRejectedValue(new Error("500"));

  await renderPage([{ pathname: "/my-requests" }]);

  expect(host.textContent).toContain("lab-01");
  expect(host.textContent).toContain("RequestsPage.specSectionTitle");
  expect(host.textContent).toContain("Error.retry");
});

it("clears the create state from history when leaving the form via onBack", async () => {
  listMock.mockResolvedValue({ data: [] });

  await renderPage([
    { pathname: "/my-requests", state: { create: true, prefill: { hostname: "ai-vm" } } },
  ]);
  expect(host.querySelector('[data-testid="fake-back"]')).toBeTruthy();
  expect(host.querySelector('[data-testid="prefill-display"]').textContent).toContain("ai-vm");

  await click(host.querySelector('[data-testid="fake-back"]'));

  expect(host.querySelector('[data-testid="fake-back"]')).toBeNull();
  expect(host.querySelector('[data-testid="location-state"]').textContent).toBe("null");
  expect(host.textContent).toContain("RequestsPage.emptyTitle");
});

it("does not reuse a stale AI prefill after leaving the form through the sidebar", async () => {
  listMock.mockResolvedValue({ data: [] });

  await renderPage([
    { pathname: "/my-requests", state: { create: true, prefill: { hostname: "ai-vm" } } },
  ]);
  expect(host.querySelector('[data-testid="prefill-display"]').textContent).toContain("ai-vm");

  /* 側欄「我的申請」導到同一個路由、沒有 state */
  await click(host.querySelector('[data-testid="nav-list"]'));
  expect(host.querySelector('[data-testid="fake-back"]')).toBeNull();

  /* 再以沒有 prefill 的 create 狀態進表單，不該把舊配置帶回來 */
  await click(host.querySelector('[data-testid="nav-create"]'));
  expect(host.querySelector('[data-testid="fake-back"]')).toBeTruthy();
  expect(host.querySelector('[data-testid="prefill-display"]').textContent).toBe("null");
});
