// @vitest-environment happy-dom
/**
 * 從資源回收桶還原已到期的機器：預定刪除是未來的時間，不可以說成「已排入刪除佇列、無法復原」，
 * 要告訴使用者延期就留得住，而且申請延期的按鈕這段期間真的能用。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const { specs, auth, i18n } = vi.hoisted(() => ({
  i18n: { t: (key) => key, i18n: { language: "zh-TW" } },
  specs: { listMy: vi.fn(), create: vi.fn(), cancel: vi.fn() },
  auth: { user: { id: "u1", role: "student" } },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => i18n }));
vi.mock("../../../../../services/resources", () => ({ ResourcesService: {} }));
vi.mock("../../../../../services/specChangeRequests", () => ({ SpecChangeRequestsService: specs }));
vi.mock("../../../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => async () => false }));
vi.mock("../../../../../contexts/AuthContext", () => ({ useAuth: () => auth }));

const { default: LifecycleCard } = await import("./LifecycleCard");
const { withQueryClient } = await import("../../../../../queries/testing");

const DAY = 24 * 60 * 60 * 1000;
const isoDate = (offsetDays) => new Date(Date.now() + offsetDays * DAY).toISOString().slice(0, 10);

let host;
let root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderCard(resource) {
  await act(async () => root.render(withQueryClient(
    <LifecycleCard
      vmid={132}
      canManage
      resource={{ vmid: 132, status: "stopped", can_extend: true, allocation_scope: "personal", ...resource }}
    />,
  )));
  await flush();
}

const button = (text) => [...document.body.querySelectorAll("button")].find((node) => node.textContent.includes(text));

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  specs.listMy.mockResolvedValue({ data: [] });
  specs.create.mockResolvedValue({ id: "r1" });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

it.each([
  ["already expired", -15],
  ["about to expire", 1],
])("a restored machine that has %s says an extension keeps it, and the extension can be requested", async (_name, expiryOffset) => {
  await renderCard({
    expiry_date: isoDate(expiryOffset),
    scheduled_deletion_at: new Date(Date.now() + 7 * DAY).toISOString(),
  });

  expect(host.textContent).toContain("LifecycleCard.deletionUpcomingHint");
  expect(host.textContent).not.toContain("LifecycleCard.deletionHint");

  /* 提示叫人延期，按鈕就要按得了、送得出去 */
  const request = button("LifecycleCard.requestExtension");
  expect(request.disabled).toBe(false);
  await act(async () => { request.click(); });
  const reason = document.body.querySelector("#ext-reason");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(reason, "專題還要繼續使用這台機器");
    reason.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => { button("LifecycleCard.submitRequest").click(); });
  await flush();

  expect(specs.create).toHaveBeenCalledTimes(1);
  const body = specs.create.mock.calls[0][0];
  expect(body).toMatchObject({ vmid: 132, change_type: "expiry" });
  /* 後端要求晚於今天、也晚於原本的到期日 */
  expect(body.requested_expiry_date > isoDate(0)).toBe(true);
  expect(body.requested_expiry_date > isoDate(expiryOffset)).toBe(true);
});

it("a machine already queued for deletion keeps the unrecoverable wording", async () => {
  await renderCard({
    expiry_date: isoDate(-15),
    scheduled_deletion_at: new Date(Date.now() - 60_000).toISOString(),
  });

  expect(host.textContent).toContain("LifecycleCard.deletionHint");
  expect(host.textContent).not.toContain("LifecycleCard.deletionUpcomingHint");
});

it("no scheduled deletion shows neither line", async () => {
  await renderCard({ expiry_date: isoDate(30), scheduled_deletion_at: null });

  expect(host.textContent).not.toContain("LifecycleCard.deletionHint");
  expect(host.textContent).not.toContain("LifecycleCard.deletionUpcomingHint");
});
