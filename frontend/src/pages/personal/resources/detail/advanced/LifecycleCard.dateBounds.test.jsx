// @vitest-environment happy-dom
/*
 * 延期申請日期欄的上限：後端以送出的瀏覽器時區今天比較，超過今天起 366 天
 * 就退回，欄位要先用 max 擋下。目前到期已超過上限時，任何晚於它的日期都
 * 會被退回，此時不設 max，避免 min 晚於 max 讓欄位不能用。管理員直接調整
 * 不受一年上限限制，不套 max。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { resources, specs, i18n, auth } = vi.hoisted(() => ({
  i18n: { t: (key) => key, i18n: { language: "zh-TW" } },
  resources: { get: vi.fn(), updateExpiryDirect: vi.fn() },
  specs: { listMy: vi.fn(), create: vi.fn(), cancel: vi.fn() },
  auth: { user: { id: "u1", role: "student" } },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => i18n }));
vi.mock("../../../../../services/resources", () => ({ ResourcesService: resources }));
vi.mock("../../../../../services/specChangeRequests", () => ({ SpecChangeRequestsService: specs }));
vi.mock("../../../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => async () => false }));
vi.mock("../../../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: auth.user }) }));
vi.mock("./FirewallCard", () => ({ default: () => null }));
vi.mock("./BootOptionsCard", () => ({ default: () => null }));
vi.mock("./CredentialsCard", () => ({ default: () => null }));
vi.mock("./SharingCard", () => ({ default: () => null }));

const { default: AdvancedSettingsTab } = await import("../AdvancedSettingsTab");
const { withQueryClient } = await import("../../../../../queries/testing");

let host, root;
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  specs.listMy.mockResolvedValue({ data: [] });
  specs.create.mockResolvedValue({ id: "s9" });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

const machine = (extra = {}) => ({
  vmid: 105, name: "lab-01", type: "lxc", status: "stopped", access_role: "owner", can_manage: true,
  expiry_date: "2099-01-01", public_urls: [], ...extra,
});

async function renderTab(resource, user) {
  auth.user = user;
  resources.get.mockResolvedValue(resource);
  await act(async () => root.render(withQueryClient(<AdvancedSettingsTab vmid={105} backTo="/my-resources" />)));
  await flush();
  await flush();
}

const buttonWith = (text) => [...document.querySelectorAll("button")].find((b) => b.textContent.includes(text));

async function click(element) {
  await act(async () => element.click());
  await flush();
}

async function setDateInput(input, value) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await flush();
}

describe("the extension date input is capped at today plus 366 days", () => {
  const previousTz = process.env.TZ;
  beforeEach(() => { process.env.TZ = "Asia/Taipei"; });
  afterEach(() => {
    vi.useRealTimers();
    if (previousTz === undefined) delete process.env.TZ;
    else process.env.TZ = previousTz;
  });

  it("just after midnight in Taiwan the cap is the earlier of the UTC and local plus-366 dates", async () => {
    /* 台灣 12/21 03:00，UTC 還是 12/20：UTC 的今天加 366 天是 12/21（2027），
       當地的今天加 366 天是 12/22（2027），取較早的 12/21 */
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-20T19:00:00Z"));
    await renderTab(machine({ expiry_date: "2000-01-01" }), { id: "u1", role: "student" });

    await click(buttonWith("LifecycleCard.requestExtension"));
    const input = document.querySelector("#ext-date");
    expect(input.min).toBe("2026-12-22");
    expect(input.max).toBe("2027-12-21");
  });

  it("an expiry already beyond the cap drops the cap instead of leaving min after max", async () => {
    await renderTab(machine(), { id: "u1", role: "student" });

    await click(buttonWith("LifecycleCard.requestExtension"));
    const input = document.querySelector("#ext-date");
    expect(input.min).toBe("2099-01-02");
    expect(input.max).toBe("");
    expect(input.getAttribute("max")).toBeNull();
  });

  it("the admin adjust input has no 366-day cap", async () => {
    await renderTab(machine(), { id: "a1", role: "admin" });

    await click(buttonWith("LifecycleCard.adjustExpiry"));
    expect(document.querySelector("#adj-date").max).toBe("");
  });
});

describe("the expiry date fields state the actual cutoff time", () => {
  const previousTz = process.env.TZ;
  beforeEach(() => { process.env.TZ = "Asia/Taipei"; });
  afterEach(() => {
    if (previousTz === undefined) delete process.env.TZ;
    else process.env.TZ = previousTz;
  });

  /* Intl 的日期與時間之間可能是不可換行空格，先正規化再比對 */
  const bodyText = () => document.body.textContent.replace(/\s+/g, " ");

  it("the extension field shows the 00:00 UTC cutoff in local time and follows the selected date", async () => {
    await renderTab(machine(), { id: "u1", role: "student" });

    await click(buttonWith("LifecycleCard.requestExtension"));
    const input = document.querySelector("#ext-date");
    expect(bodyText()).toContain("2099/01/02 08:00");

    await setDateInput(input, "2099-01-10");
    expect(bodyText()).toContain("2099/01/10 08:00");
    expect(bodyText()).not.toContain("2099/01/02 08:00");

    await setDateInput(input, "");
    expect(document.body.textContent).not.toContain("實際到期時間");
  });

  it("the extension field omits the cutoff when the expiry comes from an approved window", async () => {
    await renderTab(
      machine({ expiry_date: null, window_end_at: "2099-06-01T00:00:00Z" }),
      { id: "u1", role: "student" },
    );

    await click(buttonWith("LifecycleCard.requestExtension"));
    expect(document.querySelector("#ext-date").value).toBe("2099-06-02");
    expect(document.body.textContent).not.toContain("實際到期時間");
  });

  it("the admin adjust field shows the cutoff and hides it when the date is cleared", async () => {
    await renderTab(machine(), { id: "a1", role: "admin" });

    await click(buttonWith("LifecycleCard.adjustExpiry"));
    const input = document.querySelector("#adj-date");
    expect(bodyText()).toContain("2099/01/01 08:00");

    await setDateInput(input, "");
    expect(document.body.textContent).not.toContain("實際到期時間");

    await setDateInput(input, "2099-02-03");
    expect(bodyText()).toContain("2099/02/03 08:00");
  });

  it("the admin adjust field omits the cutoff when the expiry comes from an approved window", async () => {
    await renderTab(
      machine({ expiry_date: null, window_end_at: "2099-06-01T00:00:00Z" }),
      { id: "a1", role: "admin" },
    );

    await click(buttonWith("LifecycleCard.adjustExpiry"));
    expect(document.querySelector("#adj-date").value).toBe("2099-06-01");
    expect(document.body.textContent).not.toContain("實際到期時間");
  });
});
