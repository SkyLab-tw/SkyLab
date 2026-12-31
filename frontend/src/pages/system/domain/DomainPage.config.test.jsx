// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  getConfig: vi.fn(),
  listZones: vi.fn(),
  listDnsRecords: vi.fn(),
  updateConfig: vi.fn(),
  apiPost: vi.fn(),
  confirm: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/cloudflare", () => ({
  CloudflareService: {
    getConfig: mocks.getConfig,
    listZones: mocks.listZones,
    listDnsRecords: mocks.listDnsRecords,
    updateConfig: mocks.updateConfig,
    testConfig: vi.fn(),
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../services/api", () => ({ apiPost: mocks.apiPost }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: ({ children }) => <div>{children}</div> }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));

const { default: DomainPage } = await import("./DomainPage");
const { withQueryClient } = await import("../../../queries/testing");

let root;
let host;

async function flush() {
  for (let round = 0; round < 3; round += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
  }
}

function buttonByText(text) {
  return [...document.body.querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

function deferred() {
  let resolve;
  const promise = new Promise((res) => { resolve = res; });
  return { promise, resolve };
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.listZones.mockResolvedValue({ items: [{ id: "z1", name: "a.example.edu", status: "active" }] });
  mocks.listDnsRecords.mockResolvedValue({ items: [] });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("DomainPage 連線設定", () => {
  test("opening connection settings refetches config, so only changing the token does not overwrite the current default target", async () => {
    const stale = { is_configured: true, has_api_token: true, account_id: "acc", default_dns_target_type: "A", default_dns_target_value: "10.0.0.1" };
    const fresh = { ...stale, default_dns_target_value: "10.0.0.2" };
    mocks.getConfig.mockResolvedValueOnce(stale).mockResolvedValue(fresh);
    mocks.updateConfig.mockResolvedValue(fresh);

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();
    expect(mocks.getConfig).toHaveBeenCalledTimes(1);

    await act(async () => { buttonByText("DomainPage.connectionSettings").click(); });
    await flush();
    /* 開窗前先重抓，表單以新的預設目標初始化 */
    expect(mocks.getConfig).toHaveBeenCalledTimes(2);
    const valueInput = [...document.body.querySelectorAll("input")].find((input) => input.value === "10.0.0.2");
    expect(valueInput).toBeTruthy();

    const tokenInput = document.body.querySelector('input[type="password"]');
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(tokenInput, "new-token-value");
      tokenInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { document.body.querySelector('button[type="submit"]').click(); });
    await flush();

    expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
    expect(mocks.updateConfig).toHaveBeenCalledWith({ account_id: "acc", api_token: "new-token-value" });
  });

  test("while the pre-open refetch is pending the button is disabled and an opened record modal is not replaced", async () => {
    const initial = { is_configured: true, has_api_token: true, account_id: "acc" };
    const pending = deferred();
    mocks.getConfig.mockResolvedValueOnce(initial).mockReturnValueOnce(pending.promise);

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();
    expect(buttonByText("DomainPage.connectionSettings").disabled).toBe(false);

    await act(async () => { buttonByText("DomainPage.connectionSettings").click(); });
    /* 重抓還沒回來：按鈕停用，使用者不會誤以為沒反應而連點 */
    expect(buttonByText("DomainPage.connectionSettings").disabled).toBe(true);

    /* 等待期間先開了 DNS 紀錄視窗：重抓完成後不該把連線設定蓋上去 */
    await act(async () => { buttonByText("DomainPage.addRecord").click(); });
    await flush();
    expect(document.body.querySelector('input[placeholder="DomainPage.recordNamePlaceholder"]')).toBeTruthy();

    await act(async () => { pending.resolve(initial); });
    await flush();

    expect(document.body.querySelector('input[type="password"]')).toBeNull();
    expect(document.body.querySelector('input[placeholder="DomainPage.recordNamePlaceholder"]')).toBeTruthy();
    expect(buttonByText("DomainPage.connectionSettings").disabled).toBe(false);
  });

  test("a failed refetch before opening connection settings does not open the modal with stale config", async () => {
    mocks.getConfig
      .mockResolvedValueOnce({ is_configured: true, has_api_token: true, account_id: "acc" })
      .mockRejectedValueOnce(new Error("cfg-down"));

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();

    await act(async () => { buttonByText("DomainPage.connectionSettings").click(); });
    await flush();

    expect(mocks.getConfig).toHaveBeenCalledTimes(2);
    expect(document.body.querySelector('input[type="password"]')).toBeNull();
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    expect(mocks.toast.error).toHaveBeenCalledWith("cfg-down");
  });

  test("changing the default DNS target warns about stale records and can reapply them", async () => {
    const initial = {
      is_configured: true,
      has_api_token: true,
      account_id: "acc",
      default_dns_target_type: "A",
      default_dns_target_value: "10.0.0.1",
    };
    mocks.getConfig.mockResolvedValue(initial);
    mocks.updateConfig.mockResolvedValue({
      ...initial,
      default_dns_target_value: "10.0.0.2",
      stale_dns_record_count: 2,
    });
    mocks.apiPost.mockResolvedValue({ total_count: 2, updated_count: 2, failed_count: 0 });

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();
    await act(async () => { buttonByText("DomainPage.connectionSettings").click(); });
    await flush();

    const valueInput = [...document.body.querySelectorAll("input")].find((input) => input.value === "10.0.0.1");
    expect(valueInput).toBeTruthy();
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(valueInput, "10.0.0.2");
      valueInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { document.body.querySelector('button[type="submit"]').click(); });
    await flush();

    expect(mocks.updateConfig).toHaveBeenCalledWith({
      account_id: "acc",
      default_dns_target_type: "A",
      default_dns_target_value: "10.0.0.2",
    });
    expect(host.textContent).toContain("DomainPage.staleDnsRecordsNotice");

    await act(async () => { buttonByText("DomainPage.reapplyDns").click(); });
    await flush();

    expect(mocks.apiPost).toHaveBeenCalledWith("/api/v1/cloudflare/config/reapply-dns", {});
    expect(host.textContent).not.toContain("DomainPage.staleDnsRecordsNotice");
  });

  test("clearing the default DNS target does not prompt to reapply DNS", async () => {
    const initial = {
      is_configured: true,
      has_api_token: true,
      account_id: "acc",
      default_dns_target_type: "A",
      default_dns_target_value: "10.0.0.1",
    };
    mocks.getConfig.mockResolvedValue(initial);
    mocks.updateConfig.mockResolvedValue({
      ...initial,
      has_default_dns_target: false,
      default_dns_target_type: null,
      default_dns_target_value: null,
      stale_dns_record_count: null,
    });

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();
    await act(async () => { buttonByText("DomainPage.connectionSettings").click(); });
    await flush();

    const typeSelect = document.querySelector("select");
    expect(typeSelect).toBeTruthy();
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(typeSelect, "");
      typeSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    const valueInput = [...document.body.querySelectorAll("input")].find((input) => input.value === "10.0.0.1");
    expect(valueInput).toBeTruthy();
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(valueInput, "");
      valueInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { document.body.querySelector('button[type="submit"]').click(); });
    await flush();

    expect(mocks.updateConfig).toHaveBeenCalledWith({
      account_id: "acc",
      default_dns_target_type: null,
      default_dns_target_value: null,
    });
    expect(host.textContent).not.toContain("DomainPage.staleDnsRecordsNotice");
    expect(host.textContent).not.toContain("DomainPage.staleDnsRecordsUnknownNotice");
    expect(buttonByText("DomainPage.reapplyDns")).toBeUndefined();
  });

  test("a 400 from the zone list is still shown when a connection is configured", async () => {
    mocks.getConfig.mockResolvedValue({ is_configured: true, has_api_token: true, account_id: "acc" });
    mocks.listZones.mockRejectedValue(Object.assign(new Error("Invalid API Token"), { status: 400 }));

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();

    expect(mocks.toast.error).toHaveBeenCalledWith("Invalid API Token");
    expect(host.textContent).toContain("Invalid API Token");
    expect(host.textContent).not.toContain("DomainPage.noZonesFound");
  });

  test("a failed zone load offers a retry that recovers the list", async () => {
    mocks.getConfig.mockResolvedValue({ is_configured: true, has_api_token: true, account_id: "acc" });
    mocks.listZones
      .mockRejectedValueOnce(Object.assign(new Error("Invalid API Token"), { status: 400 }))
      .mockResolvedValue({ items: [{ id: "z1", name: "a.example.edu", status: "active" }] });

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();

    expect(host.textContent).toContain("Invalid API Token");
    const retry = buttonByText("Error.retry");
    expect(retry).toBeTruthy();

    await act(async () => { retry.click(); });
    await flush();

    expect(mocks.listZones).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("a.example.edu");
    expect(host.textContent).not.toContain("Invalid API Token");
  });

  test("a failed config load shows an error with retry instead of the not-connected state", async () => {
    mocks.getConfig
      .mockRejectedValueOnce(new Error("設定服務暫時無法使用"))
      .mockResolvedValue({ is_configured: true, has_api_token: true, account_id: "acc" });

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();

    expect(host.textContent).toContain("設定服務暫時無法使用");
    expect(host.textContent).not.toContain("DomainPage.emptyNotConnected");
    expect(buttonByText("DomainPage.connectionSettings")).toBeUndefined();
    const retry = buttonByText("Error.retry");
    expect(retry).toBeTruthy();

    await act(async () => { retry.click(); });
    await flush();

    expect(mocks.getConfig).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain("設定服務暫時無法使用");
    expect(host.textContent).not.toContain("DomainPage.emptyNotConnected");
  });

  test("saving a token for another account does not refetch the old account's zone records", async () => {
    const oldRecord = { id: "r-old", name: "www.old.example.edu", type: "A", content: "10.0.0.1", ttl: 1, proxied: false, managed_by_system: false };
    const newRecord = { id: "r-new", name: "www.new.example.edu", type: "A", content: "10.0.0.2", ttl: 1, proxied: false, managed_by_system: false };
    mocks.getConfig.mockResolvedValue({
      is_configured: true, has_api_token: true, account_id: "acc-old",
      default_dns_target_type: "A", default_dns_target_value: "10.0.0.1",
    });
    mocks.listZones
      .mockResolvedValueOnce({ items: [{ id: "z-old", name: "old.example.edu", status: "active" }] })
      .mockResolvedValue({ items: [{ id: "z-new", name: "new.example.edu", status: "active" }] });
    mocks.listDnsRecords.mockImplementation((zoneId) => Promise.resolve({
      items: zoneId === "z-old" ? [oldRecord] : [newRecord],
    }));
    mocks.updateConfig.mockResolvedValue({
      is_configured: true, has_api_token: true, account_id: "acc-new",
      default_dns_target_type: "A", default_dns_target_value: "10.0.0.1",
    });

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();
    expect(mocks.listDnsRecords).toHaveBeenCalledTimes(1);
    expect(mocks.listDnsRecords).toHaveBeenCalledWith("z-old", { per_page: 100, search: undefined });
    expect(host.textContent).toContain("www.old.example.edu");

    await act(async () => { buttonByText("DomainPage.connectionSettings").click(); });
    await flush();
    const tokenInput = document.body.querySelector('input[type="password"]');
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(tokenInput, "new-account-token");
      tokenInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { document.body.querySelector('button[type="submit"]').click(); });
    await flush();

    expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
    expect(mocks.listZones).toHaveBeenCalledTimes(2);
    /* 舊 zone 的紀錄只在進頁時抓過一次：存檔後先等新 zone 清單換好，舊 zone 不該再被重抓 */
    expect(mocks.listDnsRecords.mock.calls.filter(([zoneId]) => zoneId === "z-old")).toHaveLength(1);
    expect(host.textContent).toContain("www.new.example.edu");
    expect(mocks.toast.error).not.toHaveBeenCalled();
  });

  test("saving the first Cloudflare config does not show the previous not-configured zone error while zones reload", async () => {
    mocks.getConfig.mockResolvedValue({ is_configured: false, has_api_token: false });
    mocks.listZones
      .mockRejectedValueOnce(Object.assign(new Error("not-configured-400"), { status: 400 }))
      .mockImplementationOnce(() => new Promise(() => {}));
    mocks.updateConfig.mockResolvedValue({ is_configured: true, has_api_token: true, account_id: "acc" });

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();
    expect(host.textContent).toContain("DomainPage.emptyNotConnected");

    await act(async () => { buttonByText("DomainPage.connectionSettings").click(); });
    await flush();

    const tokenInput = document.body.querySelector('input[type="password"]');
    expect(tokenInput).toBeTruthy();
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(tokenInput, "first-token");
      tokenInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    act(() => { document.body.querySelector('button[type="submit"]').click(); });
    await flush();

    expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
    expect(mocks.listZones).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain("not-configured-400");
    expect(host.querySelector('[data-testid="loading"]')).toBeTruthy();
  });
});
