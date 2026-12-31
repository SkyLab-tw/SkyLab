// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  getConfig: vi.fn(),
  listZones: vi.fn(),
  listDnsRecords: vi.fn(),
  deleteDnsRecord: vi.fn(),
  confirm: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/cloudflare", () => ({
  CloudflareService: {
    getConfig: mocks.getConfig,
    listZones: mocks.listZones,
    listDnsRecords: mocks.listDnsRecords,
    deleteDnsRecord: mocks.deleteDnsRecord,
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: ({ children }) => <div>{children}</div> }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));

const { default: DomainPage } = await import("./DomainPage");
const { withQueryClient } = await import("../../../queries/testing");

let root;
let host;

/* TanStack Query 以 macrotask 批次通知；zone 清單回來後紀錄才開始抓，所以多等兩輪 */
async function flush() {
  for (let round = 0; round < 3; round += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
  }
}

function deferred() {
  let resolve;
  const promise = new Promise((res) => { resolve = res; });
  return { promise, resolve };
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

const record = (id, name) => ({ id, name, type: "A", content: "10.0.0.1", ttl: 1, proxied: false, managed_by_system: false });

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.getConfig.mockResolvedValue({ is_configured: true, account_id: "acc" });
  mocks.listZones.mockResolvedValue({
    items: [
      { id: "z1", name: "a.example.edu", status: "active" },
      { id: "z2", name: "b.example.edu", status: "active" },
    ],
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("DomainPage DNS records", () => {
  test("switching zones shows loading instead of the previous zone's records", async () => {
    const zoneB = deferred();
    mocks.listDnsRecords.mockImplementation((zoneId) => (
      zoneId === "z1" ? Promise.resolve({ items: [record("r1", "www.a.example.edu")] }) : zoneB.promise
    ));

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();
    expect(host.textContent).toContain("www.a.example.edu");

    await act(async () => { buttonByText("b.example.edu").click(); });
    await flush();
    /* 這時若還顯示 A 的紀錄，按刪除會拿 A 的 record id 打到 B 的 zone */
    expect(host.textContent).not.toContain("www.a.example.edu");
    expect(host.querySelector('[data-testid="loading"]')).toBeTruthy();

    await act(async () => { zoneB.resolve({ items: [record("r2", "www.b.example.edu")] }); });
    await flush();
    expect(host.textContent).toContain("www.b.example.edu");
    expect(mocks.listDnsRecords).toHaveBeenLastCalledWith("z2", { per_page: 100, search: undefined });
  });

  test("the search box only queries on Enter, and deleting a record re-queries with the typed keyword", async () => {
    mocks.listDnsRecords.mockResolvedValue({ items: [record("r1", "www.a.example.edu")] });
    mocks.confirm.mockResolvedValue(true);
    mocks.deleteDnsRecord.mockResolvedValue({});

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();
    expect(mocks.listDnsRecords).toHaveBeenCalledTimes(1);

    const search = host.querySelector('input[placeholder="DomainPage.recordSearchPlaceholder"]');
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(search, "www");
      search.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush();
    expect(mocks.listDnsRecords).toHaveBeenCalledTimes(1);

    await act(async () => { search.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })); });
    await flush();
    expect(mocks.listDnsRecords).toHaveBeenLastCalledWith("z1", { per_page: 100, search: "www" });

    /* 刪除前先把輸入框改成別的字但不按 Enter：重查要用的是輸入框目前的字，
       不是上一次按 Enter 送出的 www。只靠 www 的話，refreshRecords 拿掉
       setRecordKeyword(search) 這個測試還是全綠，測不到刪除後的重查行為 */
    const callsBeforeDelete = mocks.listDnsRecords.mock.calls.length;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(search, "api");
      search.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush();
    expect(mocks.listDnsRecords).toHaveBeenCalledTimes(callsBeforeDelete);

    await act(async () => { host.querySelector('button[title="DomainPage.delete"]').click(); });
    await flush();
    expect(mocks.deleteDnsRecord).toHaveBeenCalledWith("z1", "r1");
    expect(mocks.listDnsRecords.mock.calls.length).toBeGreaterThan(callsBeforeDelete);
    expect(mocks.listDnsRecords).toHaveBeenLastCalledWith("z1", { per_page: 100, search: "api" });
  });

  test("deleting in zone A while switching to zone B and searching does not reset B's search", async () => {
    mocks.listDnsRecords.mockImplementation((zoneId, params) => Promise.resolve({
      items: [record(zoneId === "z1" ? "r1" : "r2", zoneId === "z1" ? "www.a.example.edu" : "www.b.example.edu")],
    }));
    mocks.confirm.mockResolvedValue(true);
    const pendingDelete = deferred();
    mocks.deleteDnsRecord.mockReturnValue(pendingDelete.promise);

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();

    const searchBox = () => host.querySelector('input[placeholder="DomainPage.recordSearchPlaceholder"]');
    const typeAndSubmit = async (text) => {
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(searchBox(), text);
        searchBox().dispatchEvent(new Event("input", { bubbles: true }));
      });
      await act(async () => { searchBox().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })); });
      await flush();
    };

    await typeAndSubmit("www");
    expect(mocks.listDnsRecords).toHaveBeenLastCalledWith("z1", { per_page: 100, search: "www" });

    await act(async () => { host.querySelector('button[title="DomainPage.delete"]').click(); });
    await flush();
    expect(mocks.deleteDnsRecord).toHaveBeenCalledWith("z1", "r1");

    /* 刪除還沒回來時換到 zone B 並搜尋 */
    await act(async () => { buttonByText("b.example.edu").click(); });
    await flush();
    await typeAndSubmit("mail");
    expect(mocks.listDnsRecords).toHaveBeenLastCalledWith("z2", { per_page: 100, search: "mail" });

    const callsBeforeDeleteDone = mocks.listDnsRecords.mock.calls.length;
    await act(async () => { pendingDelete.resolve({}); });
    await flush();

    /* A 的刪除完成不該把 B 的關鍵字蓋回空字串：完成後不應再以未篩選的條件查 B */
    expect(mocks.listDnsRecords.mock.calls.slice(callsBeforeDeleteDone)
      .filter(([zoneId, params]) => zoneId === "z2" && !params.search)).toEqual([]);
    expect(mocks.listDnsRecords).toHaveBeenLastCalledWith("z2", { per_page: 100, search: "mail" });
  });

  test("changing the keyword while a delete is pending keeps the new keyword after the delete finishes", async () => {
    mocks.listDnsRecords.mockResolvedValue({ items: [record("r1", "www.a.example.edu")] });
    mocks.confirm.mockResolvedValue(true);
    const pendingDelete = deferred();
    mocks.deleteDnsRecord.mockReturnValue(pendingDelete.promise);

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();

    const searchBox = () => host.querySelector('input[placeholder="DomainPage.recordSearchPlaceholder"]');
    const typeAndSubmit = async (text) => {
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(searchBox(), text);
        searchBox().dispatchEvent(new Event("input", { bubbles: true }));
      });
      await act(async () => { searchBox().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })); });
      await flush();
    };

    await typeAndSubmit("www");
    expect(mocks.listDnsRecords).toHaveBeenLastCalledWith("z1", { per_page: 100, search: "www" });

    await act(async () => { host.querySelector('button[title="DomainPage.delete"]').click(); });
    await flush();
    expect(mocks.deleteDnsRecord).toHaveBeenCalledWith("z1", "r1");

    /* 刪除還沒回來時在同一個 zone 改關鍵字並按 Enter */
    await typeAndSubmit("api");
    expect(mocks.listDnsRecords).toHaveBeenLastCalledWith("z1", { per_page: 100, search: "api" });

    const callsBeforeDeleteDone = mocks.listDnsRecords.mock.calls.length;
    await act(async () => { pendingDelete.resolve({}); });
    await flush();

    /* 刪除完成後不該把按下刪除時的 www 寫回去，搜尋框與實際條件保持一致 */
    expect(mocks.listDnsRecords.mock.calls.slice(callsBeforeDeleteDone)
      .filter(([, params]) => params.search === "www")).toEqual([]);
    expect(mocks.listDnsRecords).toHaveBeenLastCalledWith("z1", { per_page: 100, search: "api" });
  });

  test("the proxied checkbox only appears for proxiable record types", async () => {
    mocks.listDnsRecords.mockResolvedValue({ items: [] });
    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();
    await act(async () => { buttonByText("DomainPage.addRecord").click(); });
    await flush();
    const proxiedBox = () => [...document.querySelectorAll('input[type="checkbox"]')]
      .find((box) => box.closest("label")?.textContent.includes("DomainPage.proxiedLabel"));
    const typeSelect = () => document.querySelector('select');
    expect(proxiedBox()).toBeTruthy();
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(typeSelect(), "MX");
      typeSelect().dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(proxiedBox()).toBeUndefined();
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(typeSelect(), "A");
      typeSelect().dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(proxiedBox()).toBeTruthy();
  });

  test("a proxied record two levels under the zone warns that the free certificate won't cover it", async () => {
    mocks.listDnsRecords.mockResolvedValue({
      items: [{ ...record("r1", "x.y.a.example.edu"), proxied: true }],
    });

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();
    await act(async () => { host.querySelector('button[title="DomainPage.edit"]').click(); });
    await flush();
    const hint = () => document.body.textContent.includes("CloudflareSsl.deepSubdomainHint");
    expect(hint()).toBe(true);

    /* 取消代理就不提醒：只有經代理時才用得到 Cloudflare 的憑證 */
    const proxied = [...document.querySelectorAll('input[type="checkbox"]')]
      .find((box) => box.closest("label")?.textContent.includes("DomainPage.proxiedLabel"));
    await act(async () => { proxied.click(); });
    expect(hint()).toBe(false);
  });

  test("a failed record load shows an error with retry instead of saying the zone has no records", async () => {
    mocks.listDnsRecords
      .mockRejectedValueOnce(new Error("Cloudflare rate limited"))
      .mockResolvedValue({ items: [record("r1", "www.a.example.edu")] });

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();

    expect(host.textContent).toContain("Cloudflare rate limited");
    expect(host.textContent).not.toContain("DomainPage.noRecordsInZone");
    const retry = buttonByText("Error.retry");
    expect(retry).toBeTruthy();

    await act(async () => { retry.click(); });
    await flush();

    expect(mocks.listDnsRecords).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("www.a.example.edu");
  });

  test("closing one record edit and opening another within the closing animation shows the new record", async () => {
    const first = { id: "r1", name: "www.a.example.edu", type: "A", content: "10.0.0.1", ttl: 1, proxied: false, managed_by_system: false };
    const second = { id: "r2", name: "api.a.example.edu", type: "CNAME", content: "target.example.edu", ttl: 1, proxied: true, managed_by_system: false };
    mocks.listDnsRecords.mockResolvedValue({ items: [first, second] });

    await act(async () => { root.render(withQueryClient(<DomainPage />)); });
    await flush();

    const nameInput = () => document.body.querySelector('input[placeholder="DomainPage.recordNamePlaceholder"]');
    const contentInput = () => document.body.querySelector('input[placeholder="DomainPage.recordContentPlaceholder"]');

    await act(async () => { host.querySelector('button[title="DomainPage.edit"]').click(); });
    await flush();
    expect(nameInput().value).toBe("www.a.example.edu");
    expect(contentInput().value).toBe("10.0.0.1");

    /* 取消後不等離場動畫播完（150ms）就開另一筆：表單必須是新的一筆，不能殘留前一筆 */
    const cancel = [...document.body.querySelectorAll("button")].find((b) => b.textContent.includes("DomainPage.cancel"));
    await act(async () => { cancel.click(); });
    await act(async () => { host.querySelectorAll('button[title="DomainPage.edit"]')[1].click(); });
    await flush();

    expect(nameInput().value).toBe("api.a.example.edu");
    expect(contentInput().value).toBe("target.example.edu");
  });
});
