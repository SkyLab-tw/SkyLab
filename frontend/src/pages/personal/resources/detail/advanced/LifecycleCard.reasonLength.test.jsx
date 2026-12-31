// @vitest-environment happy-dom
/*
 * 延期原因的 10 字下限以 code point 計（後端一樣）：表情符號一個算一字，
 * 不是 UTF-16 的兩個單位。9 個表情符號要在前端就擋下，10 個才送得出去。
 * 延長的日期下限同時晚於當地與 UTC 的今天：台灣清晨開出來的預設
 * 不能是當地今天（核准時已過期）。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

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

async function renderTab(resource) {
  auth.user = { id: "u1", role: "student" };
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

async function openExtend(resource) {
  await renderTab(resource);
  await click(buttonWith("LifecycleCard.requestExtension"));
}

it("nine emoji are nine characters, not eighteen: the reason is flagged and not sent", async () => {
  await openExtend(machine());

  await type(document.querySelector("#ext-reason"), "😀".repeat(9));
  await submitDialog();

  expect(specs.create).not.toHaveBeenCalled();
  expect(document.querySelector("#ext-reason").getAttribute("aria-invalid")).toBe("true");
});

it("ten emoji reach the minimum and are sent", async () => {
  await openExtend(machine());

  await type(document.querySelector("#ext-reason"), "😀".repeat(10));
  await submitDialog();

  expect(specs.create).toHaveBeenCalledWith(expect.objectContaining({ reason: "😀".repeat(10) }));
});

it("just after midnight in Taiwan the earliest pick is tomorrow there, not today", async () => {
  const previousTz = process.env.TZ;
  process.env.TZ = "Asia/Taipei";
  try {
    /* 台灣 12/21 03:00，UTC 還是 12/20：預設與下限都要是當地明天 12/22，
       不是算 UTC 的 12/21（那天在台灣已經是今天） */
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-20T19:00:00Z"));
    await openExtend(machine({ expiry_date: "2000-01-01" }));

    const input = document.querySelector("#ext-date");
    expect(input.min).toBe("2026-12-22");
    expect(input.value).toBe("2026-12-22");
  } finally {
    vi.useRealTimers();
    if (previousTz === undefined) delete process.env.TZ;
    else process.env.TZ = previousTz;
  }
});
