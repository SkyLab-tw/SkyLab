// @vitest-environment happy-dom
/**
 * 無期限的機器：
 * - 老師在「申請延長到期日」可以改選「改成無期限」（照樣送審）；學生沒有這個選項。
 * - 管理員沒有申請鈕，改成「調整到期日」：不用審核，可以定日期也可以改成無期限。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { resources, specs, i18n, auth, toast } = vi.hoisted(() => ({
  i18n: { t: (key) => key, i18n: { language: "zh-TW" } },
  resources: { get: vi.fn(), updateExpiryDirect: vi.fn() },
  specs: { listMy: vi.fn(), create: vi.fn(), cancel: vi.fn() },
  auth: { user: { id: "u1", role: "student" } },
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => i18n }));
vi.mock("../../../../../services/resources", () => ({ ResourcesService: resources }));
vi.mock("../../../../../services/specChangeRequests", () => ({ SpecChangeRequestsService: specs }));
vi.mock("../../../../../hooks/useToast", () => ({ useToast: () => toast }));
vi.mock("../../../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => async () => false }));
vi.mock("../../../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: auth.user }) }));
/* 只看生命週期卡，其他卡片換成空殼 */
vi.mock("./FirewallCard", () => ({ default: () => null }));
vi.mock("./BootOptionsCard", () => ({ default: () => null }));
vi.mock("./CredentialsCard", () => ({ default: () => null }));
vi.mock("./SharingCard", () => ({ default: () => null }));

const { default: AdvancedSettingsTab } = await import("../AdvancedSettingsTab");
const { withQueryClient } = await import("../../../../../queries/testing");

const REASON = "研究室長期服務，不再設到期日";
/* 管理員調整一律帶瀏覽器時區：選的日期是他當地的那一天 */
const BROWSER_TZ = () => Intl.DateTimeFormat().resolvedOptions().timeZone;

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
  resources.updateExpiryDirect.mockResolvedValue({ vmid: 105, expiry_date: null });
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

const buttonWith = (text) => [...document.querySelectorAll("button")]
  .find((button) => button.textContent.includes(text));
const checkboxWith = (text) => [...document.querySelectorAll("label")]
  .find((label) => label.textContent.includes(text))?.querySelector("input[type=checkbox]");

async function click(element) {
  await act(async () => element.click());
  await flush();
}

async function type(element, value) {
  const proto = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  await act(async () => {
    Object.getOwnPropertyDescriptor(proto, "value").set.call(element, value);
    element.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function submitDialog() {
  await act(async () => document.querySelector("form").requestSubmit());
  await flush();
}

it("a teacher can ask for no expiry in the extension request", async () => {
  await renderTab(machine(), { id: "t1", role: "teacher" });

  await click(buttonWith("LifecycleCard.requestExtension"));
  expect(document.querySelector("#ext-date")).not.toBeNull();

  await click(checkboxWith("LifecycleCard.requestNoExpiry"));
  /* 改成無期限就沒有日期可填 */
  expect(document.querySelector("#ext-date")).toBeNull();
  expect(document.body.textContent).toContain("LifecycleCard.requestNoExpiryHint");

  await type(document.querySelector("#ext-reason"), REASON);
  await submitDialog();

  expect(specs.create).toHaveBeenCalledWith({
    vmid: 105, change_type: "expiry", requested_no_expiry: true, reason: REASON,
    timezone: BROWSER_TZ(),
  });
  expect(toast.success).toHaveBeenCalledWith("LifecycleCard.noExpiryRequestSubmitted");
});

it("a student only gets the date extension", async () => {
  await renderTab(machine(), { id: "u1", role: "student" });

  await click(buttonWith("LifecycleCard.requestExtension"));

  expect(checkboxWith("LifecycleCard.requestNoExpiry")).toBeUndefined();
  expect(buttonWith("LifecycleCard.adjustExpiry")).toBeUndefined();

  await type(document.querySelector("#ext-reason"), REASON);
  await submitDialog();
  const [body] = specs.create.mock.calls[0];
  expect(body.requested_expiry_date).toBe("2099-01-02");
  expect(body.timezone).toBe(BROWSER_TZ());
  expect(body).not.toHaveProperty("requested_no_expiry");
});

it("a pending no-expiry request says what was asked for", async () => {
  specs.listMy.mockResolvedValue({
    data: [{
      id: "s1", vmid: 105, change_type: "expiry", status: "pending",
      current_expiry_date: "2099-01-01", requested_expiry_date: null, requested_no_expiry: true,
    }],
  });

  await renderTab(machine(), { id: "t1", role: "teacher" });

  expect(host.textContent).toContain("LifecycleCard.pendingLineNoExpiry");
  expect(buttonWith("LifecycleCard.requestExtension").disabled).toBe(true);
});

it("an admin changes the expiry directly, to no expiry or to a date", async () => {
  await renderTab(machine(), { id: "a1", role: "admin" });

  /* 管理員不用送申請給自己審 */
  expect(buttonWith("LifecycleCard.requestExtension")).toBeUndefined();

  await click(buttonWith("LifecycleCard.adjustExpiry"));
  expect(document.querySelector("#adj-date").value).toBe("2099-01-01");
  await click(checkboxWith("LifecycleCard.adjustNoExpiry"));
  expect(document.querySelector("#adj-date")).toBeNull();
  const loadsBefore = resources.get.mock.calls.length;
  await submitDialog();

  expect(resources.updateExpiryDirect).toHaveBeenCalledWith(105, { expiry_date: null, timezone: BROWSER_TZ() });
  expect(specs.create).not.toHaveBeenCalled();
  expect(toast.success).toHaveBeenCalledWith("LifecycleCard.expiryRemoved");
  /* 立刻生效：機器資料要重抓 */
  expect(resources.get.mock.calls.length).toBeGreaterThan(loadsBefore);
});

it("an admin can put an expiry date on a machine that has none", async () => {
  await renderTab(machine({ expiry_date: null }), { id: "a1", role: "admin" });

  await click(buttonWith("LifecycleCard.adjustExpiry"));
  /* 原本就無期限：打開時勾著，取消勾選才有日期可填 */
  await click(checkboxWith("LifecycleCard.adjustNoExpiry"));
  await type(document.querySelector("#adj-date"), "2099-06-30");
  await submitDialog();

  expect(resources.updateExpiryDirect).toHaveBeenCalledWith(105, { expiry_date: "2099-06-30", timezone: BROWSER_TZ() });
  expect(toast.success).toHaveBeenCalledWith("LifecycleCard.expiryUpdated");
});

describe("the adjust dialog opens on what the machine has now, and saving nothing changes nothing", () => {
  const saveButton = () => buttonWith("LifecycleCard.save");

  it("a machine with no expiry opens with no expiry ticked", async () => {
    await renderTab(machine({ expiry_date: null }), { id: "a1", role: "admin" });

    await click(buttonWith("LifecycleCard.adjustExpiry"));
    expect(checkboxWith("LifecycleCard.adjustNoExpiry").checked).toBe(true);
    expect(document.querySelector("#adj-date")).toBeNull();
    /* 直接存不能把它改成明天到期 */
    expect(saveButton().disabled).toBe(true);
    await submitDialog();
    expect(resources.updateExpiryDirect).not.toHaveBeenCalled();
  });

  it("a machine with an expiry opens on that day", async () => {
    await renderTab(machine(), { id: "a1", role: "admin" });

    await click(buttonWith("LifecycleCard.adjustExpiry"));
    expect(checkboxWith("LifecycleCard.adjustNoExpiry").checked).toBe(false);
    expect(document.querySelector("#adj-date").value).toBe("2099-01-01");
    expect(saveButton().disabled).toBe(true);

    /* 改了才能存；改回原本那天又不能存 */
    await type(document.querySelector("#adj-date"), "2099-02-01");
    expect(saveButton().disabled).toBe(false);
    await type(document.querySelector("#adj-date"), "2099-01-01");
    expect(saveButton().disabled).toBe(true);

    /* 勾了無期限再取消，回到原本那天，也不算修改 */
    await click(checkboxWith("LifecycleCard.adjustNoExpiry"));
    expect(saveButton().disabled).toBe(false);
    await click(checkboxWith("LifecycleCard.adjustNoExpiry"));
    expect(document.querySelector("#adj-date").value).toBe("2099-01-01");
    expect(saveButton().disabled).toBe(true);
  });

  it("an expired machine still shows its own day instead of quietly moving it to tomorrow", async () => {
    await renderTab(machine({ expiry_date: "2000-01-01" }), { id: "a1", role: "admin" });

    await click(buttonWith("LifecycleCard.adjustExpiry"));
    expect(document.querySelector("#adj-date").value).toBe("2000-01-01");
    expect(saveButton().disabled).toBe(true);
    await submitDialog();
    expect(resources.updateExpiryDirect).not.toHaveBeenCalled();
  });
});

describe("the date an admin picks is a day where the admin is", () => {
  const previousTz = process.env.TZ;
  beforeEach(() => { process.env.TZ = "Asia/Taipei"; });
  afterEach(() => {
    vi.useRealTimers();
    if (previousTz === undefined) delete process.env.TZ;
    else process.env.TZ = previousTz;
  });

  it("in Taiwan a picked date shows as that day and a new pick is sent as that day", async () => {
    /* 上次選 2099-12-20：後端存的是台灣那天的最後一刻（UTC 15:59:59） */
    await renderTab(
      machine({ expiry_date: null, window_end_at: "2099-12-20T15:59:59Z" }),
      { id: "a1", role: "admin" },
    );
    const opts = { year: "numeric", month: "2-digit", day: "2-digit" };
    expect(host.textContent).toContain(new Date(2099, 11, 20).toLocaleDateString("zh-TW", opts));
    expect(host.textContent).not.toContain(new Date(2099, 11, 21).toLocaleDateString("zh-TW", opts));

    await click(buttonWith("LifecycleCard.adjustExpiry"));
    /* 打開時就是台灣的那一天，不是 UTC 的前一天 */
    expect(document.querySelector("#adj-date").value).toBe("2099-12-20");
    await type(document.querySelector("#adj-date"), "2099-12-27");
    await submitDialog();

    /* 帶著時區送出，後端存成台灣那天的最後一刻 */
    expect(resources.updateExpiryDirect).toHaveBeenCalledWith(105, { expiry_date: "2099-12-27", timezone: "Asia/Taipei" });
  });

  it("just after midnight in Taiwan the earliest pick is tomorrow there, not today", async () => {
    /* 台灣 12/20 03:00，UTC 還是 12/19：後端以台灣的今天比較，12/20 已經不能選 */
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2099-12-19T19:00:00Z"));
    await renderTab(machine({ expiry_date: null }), { id: "a1", role: "admin" });

    await click(buttonWith("LifecycleCard.adjustExpiry"));
    /* 原本無期限，取消勾選才有日期欄；預設帶當地的明天 */
    await click(checkboxWith("LifecycleCard.adjustNoExpiry"));
    const input = document.querySelector("#adj-date");
    expect(input.min).toBe("2099-12-21");
    expect(input.value).toBe("2099-12-21");
  });
});

it("class machines follow their class, so nobody adjusts their expiry here", async () => {
  await renderTab(machine({ allocation_scope: "teaching_class" }), { id: "a1", role: "admin" });

  expect(buttonWith("LifecycleCard.adjustExpiry")).toBeUndefined();
  expect(buttonWith("LifecycleCard.requestExtension")).toBeUndefined();
});
