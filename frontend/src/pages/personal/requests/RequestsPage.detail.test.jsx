// @vitest-environment happy-dom
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const listMock = vi.fn();
const listMyMock = vi.fn();
const confirmMock = vi.fn();

vi.mock("react-i18next", async (original) => ({ ...await original(),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));
vi.mock("../../../services/vmRequests", () => ({
  VmRequestsService: { list: (...args) => listMock(...args) },
}));
vi.mock("../../../services/specChangeRequests", async (original) => ({
  ...await original(),
  SpecChangeRequestsService: { listMy: (...args) => listMyMock(...args) },
  canApplySpecRequest: () => false,
  canCancelSpecRequest: () => false,
  specRequestChangeLabel: () => "CPU 2 → 4",
  specRequestDisplayStatus: () => ({ key: "pending", labelKey: "spec.pending", color: "info" }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { role: "student" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => confirmMock }));
vi.mock("./RequestFormPage", () => ({ default: () => null }));

const { default: RequestsPage } = await import("./RequestsPage");
const { withQueryClient } = await import("../../../queries/testing");

const LONG_REASON = "星期六要教學使用，Jerry lin 跟我說要先把 Dify 架起來\n第二行：還要接上課程的知識庫";

const VM_REQUEST = {
  id: "r1", hostname: "docker-dify", resource_type: "vm", status: "approved",
  cores: 4, memory: 8192, storage: "local-lvm", os_info: "Ubuntu 26.04", username: "student",
  reason: LONG_REASON, review_comment: "記得課後關機",
  created_at: "2026-12-02T06:00:00Z", reviewed_at: "2026-12-02T06:05:00Z",
  start_at: "2026-12-02T06:06:05Z", end_at: "2026-12-06T15:59:59Z",
  vmid: null, provisioning_status: "idle",
};

const SPEC_REQUEST = {
  id: "s1", vmid: 321, resource_name: "stayscope", reason: "跑模型記憶體不夠",
  review_comment: null, created_at: "2026-12-01T06:00:00Z", applied_at: null,
};

let host, root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage({ requests = [VM_REQUEST], specs = [] } = {}) {
  listMock.mockResolvedValue({ data: requests });
  listMyMock.mockResolvedValue({ data: specs });
  await act(async () => root.render(withQueryClient(<MemoryRouter><RequestsPage /></MemoryRouter>)));
  await flush();
}

const dialog = () => document.body.querySelector("[role='dialog']");
const rowOf = (name) => [...host.querySelectorAll("tbody tr")].find((tr) => tr.textContent.includes(name));

async function click(element) {
  await act(async () => element.dispatchEvent(new MouseEvent("click", { bubbles: true })));
  await flush();
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  confirmMock.mockResolvedValue(false);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

it("opens the request detail with the full reason and review note when the row is clicked", async () => {
  await renderPage();
  expect(dialog()).toBeNull();

  await click(rowOf("docker-dify").querySelector("td:last-child"));

  const open = dialog();
  expect(open).not.toBeNull();
  expect(open.textContent).toContain("docker-dify");
  /* 全文（含換行）都在，不是表格裡截斷的那一行 */
  expect(open.querySelector("p").textContent).toBe(LONG_REASON);
  expect(open.textContent).toContain("RequestDetail.reviewComment");
  expect(open.textContent).toContain("記得課後關機");
  expect(open.textContent).toContain("RequestDetail.reviewedAt");
});

it("opens the detail from the name button so keyboard users can reach it", async () => {
  await renderPage();
  const nameButton = rowOf("docker-dify").querySelector("button[aria-haspopup='dialog']");
  expect(nameButton.textContent).toBe("docker-dify");

  await click(nameButton);

  expect(dialog()?.textContent).toContain(LONG_REASON.split("\n")[0]);
});

it("does not open the detail when a row action button is clicked", async () => {
  await renderPage({ requests: [{ ...VM_REQUEST, status: "pending", reviewed_at: null }] });
  const cancel = [...rowOf("docker-dify").querySelectorAll("button")]
    .find((button) => button.textContent.includes("RequestRow.cancelRequest"));

  await click(cancel);

  expect(confirmMock).toHaveBeenCalledTimes(1);
  expect(dialog()).toBeNull();
});

it("opens the spec change request detail with the change and the reason", async () => {
  await renderPage({ requests: [], specs: [SPEC_REQUEST] });

  await click(rowOf("stayscope").querySelector("td:last-child"));

  const open = dialog();
  expect(open?.textContent).toContain("stayscope");
  expect(open.textContent).toContain("CPU 2 → 4");
  expect(open.textContent).toContain("跑模型記憶體不夠");
  expect(open.textContent).toContain("spec.pending");
});

it("shows cancellation metadata separately from the original reviewer", async () => {
  await renderPage({
    requests: [],
    specs: [{
      ...SPEC_REQUEST,
      status: "cancelled",
      reviewer_name: "Admin A",
      cancelled_by_name: "Admin B",
      cancelled_at: "2026-12-21T06:00:00Z",
      cancel_comment: "Cancelled by admin",
    }],
  });

  await click(rowOf("stayscope").querySelector("td:last-child"));

  const open = dialog();
  expect(open?.textContent).toContain("SpecRequest.cancelledBy");
  expect(open?.textContent).toContain("Admin B");
  expect(open?.textContent).toContain("SpecRequest.cancelledAt");
  expect(open?.textContent).toContain("SpecRequest.cancelComment");
  expect(open?.textContent).toContain("Cancelled by admin");
  expect(open?.textContent).not.toContain("RequestDetail.reviewComment");
});

it("does not show the system marker of a request cancelled by an ownership transfer as a review note", async () => {
  /* 後端 sharing_service.TRANSFER_CANCEL_MARKER：轉移擁有者時作廢的申請，不是審核人留的備註 */
  const marker = "Cancelled: resource ownership transferred";
  await renderPage({ requests: [], specs: [{ ...SPEC_REQUEST, status: "cancelled", review_comment: marker }] });

  expect(host.textContent).not.toContain(marker);
  await click(rowOf("stayscope").querySelector("td:last-child"));

  const open = dialog();
  expect(open?.textContent).toContain("stayscope");
  expect(open.textContent).not.toContain(marker);
  expect(open.textContent).not.toContain("RequestDetail.reviewComment");
});
