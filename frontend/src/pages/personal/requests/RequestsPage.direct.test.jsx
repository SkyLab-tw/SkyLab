// @vitest-environment happy-dom
/* 「我的申請」的規格調整表：管理員直接調整顯卡的申請（direct）掛在機器擁有者名下。
   擁有者看得到「管理員直接調整」、可以重新套用但不能撤銷（誰能撤銷只看 canCancelSpecRequest）；
   後端寫在 reason 的固定英文句子不出現在畫面上。顯卡申請按「套用」的確認訊息與規格分頁同一套 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listMy: vi.fn(),
  apply: vi.fn(),
  confirm: vi.fn(),
  auth: { user: { role: "student" } },
  /* 回 key；確認訊息要看搬到哪個節點，帶 node 時接在後面 */
  t: (key, params) => (params?.node ? `${key}(${params.node})` : key),
}));

vi.mock("react-i18next", async (original) => ({ ...await original(),
  useTranslation: () => ({ t: mocks.t, i18n: { language: "zh-TW" } }),
}));
vi.mock("../../../services/vmRequests", () => ({
  VmRequestsService: { list: (...args) => mocks.list(...args) },
}));
/* 只換掉打後端的部分，誰能套用／撤銷、變更文字、確認訊息都用正式的 */
vi.mock("../../../services/specChangeRequests", async (original) => ({
  ...await original(),
  SpecChangeRequestsService: {
    listMy: (...args) => mocks.listMy(...args),
    apply: (...args) => mocks.apply(...args),
    cancel: vi.fn(),
  },
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => mocks.auth }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("./RequestFormPage", () => ({ default: () => null }));

const { default: RequestsPage } = await import("./RequestsPage");
const { withQueryClient } = await import("../../../queries/testing");

const DIRECT_REASON = "Direct GPU change by admin";

/* 後端 SpecChangeRequestPublic：顯卡申請，管理員直接調整時 status=approved、direct=true */
const gpuRequest = (overrides = {}) => ({
  id: "g1", vmid: 321, resource_name: "train-01", change_type: "gpu",
  status: "approved", apply_status: "ready", apply_error: null, direct: false,
  reason: "要跑模型訓練", review_comment: null, reviewer_name: "admin",
  current_gpus: [], requested_gpus: [{ mapping_id: "rtx-4090", mdev_profile: null, label: "RTX 4090" }],
  current_node: "pve-a", target_node: null,
  created_at: "2026-12-10T06:00:00Z", reviewed_at: "2026-12-10T06:00:00Z", applied_at: null,
  ...overrides,
});
const directRequest = (overrides = {}) =>
  gpuRequest({ id: "d1", direct: true, reason: DIRECT_REASON, ...overrides });

const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
let tableWidth;
let host;
let root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage({ specs, width = 1400 }) {
  tableWidth = width;
  mocks.list.mockResolvedValue({ data: [] });
  mocks.listMy.mockResolvedValue({ data: specs });
  await act(async () => root.render(withQueryClient(<MemoryRouter><RequestsPage /></MemoryRouter>)));
  await flush();
}

const rowOf = (name) => [...host.querySelectorAll("tbody tr")].find((tr) => tr.textContent.includes(name));
const buttonsIn = (element) => [...element.querySelectorAll("button")];
const buttonWith = (element, text) => buttonsIn(element).find((button) => button.textContent.includes(text));
const dialog = () => document.body.querySelector("[role='dialog']");
/* 能套用又能撤銷時，撤銷收在列上的 ⋮ */
const moreMenuButton = (row) => row.querySelector("[aria-label='ResourceRow.moreActions']");

async function click(element) {
  await act(async () => element.dispatchEvent(new MouseEvent("click", { bubbles: true })));
  await flush();
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.auth.user = { role: "student" };
  mocks.confirm.mockResolvedValue(false);
  /* happy-dom 沒有版面：表格外框（直接包著 <table> 的那層）的寬度由測試指定 */
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return this.firstElementChild?.tagName === "TABLE" ? tableWidth : 0; },
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
});

describe("管理員直接調整的申請", () => {
  test("direct 的列標明管理員直接調整，沒有撤銷鈕", async () => {
    await renderPage({ specs: [directRequest()] });
    const row = rowOf("train-01");
    /* 「變更」欄後面的徽章 */
    const change = row.children[1];
    const badge = [...change.querySelectorAll("span")].find((span) => span.textContent === "SpecRequest.directByAdmin");
    expect(badge).toBeTruthy();
    /* 套用是主要動作；撤銷不在列上、也沒有收撤銷的 ⋮ */
    expect(buttonWith(row, "SpecRequestRow.apply")).toBeTruthy();
    expect(buttonWith(row, "SpecRequestRow.cancel")).toBeUndefined();
    expect(moreMenuButton(row)).toBeNull();
  });

  test("套用失敗的 direct 列有「重新套用」、仍不能撤銷", async () => {
    await renderPage({ specs: [directRequest({ apply_status: "failed", apply_error: "boom" })] });
    const row = rowOf("train-01");
    expect(buttonWith(row, "SpecRequestRow.reapply")).toBeTruthy();
    expect(buttonWith(row, "SpecRequestRow.cancel")).toBeUndefined();
    expect(moreMenuButton(row)).toBeNull();
  });

  test("管理員看自己名下 direct 的申請照樣可以撤銷", async () => {
    mocks.auth.user = { role: "admin" };
    await renderPage({ specs: [directRequest({ apply_status: "failed", apply_error: "boom" })] });
    const row = rowOf("train-01");
    expect(buttonWith(row, "SpecRequestRow.reapply")).toBeTruthy();
    expect(moreMenuButton(row)).not.toBeNull();
  });

  test("一般的顯卡申請擁有者照樣可以撤銷", async () => {
    await renderPage({ specs: [gpuRequest({ status: "pending", apply_status: null, reviewed_at: null })] });
    const row = rowOf("train-01");
    expect(buttonWith(row, "SpecRequestRow.cancel")).toBeTruthy();
    expect(row.textContent).not.toContain("SpecRequest.directByAdmin");
  });

  test.each([
    ["全部欄位", 1400],
    ["收起申請原因", 995],
    ["1440 開著 AI 助手", 567],
    ["手機卡片", 325],
  ])("direct 的列畫面上沒有後端那句英文（%s）", async (_label, width) => {
    await renderPage({ specs: [directRequest()], width });
    expect(host.textContent).not.toContain(DIRECT_REASON);
    expect(host.textContent).toContain("SpecRequest.directByAdmin");
  });

  test("direct 申請的詳情把申請原因寫成管理員直接調整", async () => {
    await renderPage({ specs: [directRequest()] });
    await click(rowOf("train-01").querySelector("td:last-child"));
    const open = dialog();
    expect(open).not.toBeNull();
    expect(open.textContent).not.toContain(DIRECT_REASON);
    expect(open.textContent).toContain("SpecRequest.directByAdmin");
  });

  test("direct 申請的詳情不顯示審核時間（沒有審核過程）", async () => {
    await renderPage({ specs: [directRequest()] });
    await click(rowOf("train-01").querySelector("td:last-child"));
    const open = dialog();
    expect(open).not.toBeNull();
    expect(open.textContent).not.toContain("RequestDetail.reviewedAt");
    /* 其他欄位照舊 */
    expect(open.textContent).toContain("RequestsPage.colRequestedAt");
  });

  test("一般已核准的申請詳情照舊有審核時間", async () => {
    await renderPage({ specs: [gpuRequest()] });
    await click(rowOf("train-01").querySelector("td:last-child"));
    expect(dialog().textContent).toContain("RequestDetail.reviewedAt");
  });

  test("一般申請的原因照原樣顯示", async () => {
    await renderPage({ specs: [gpuRequest()] });
    expect(rowOf("train-01").textContent).toContain("要跑模型訓練");
  });
});

test("管理員撤銷 direct 申請時使用 direct-specific confirmation", async () => {
  mocks.auth.user = { role: "admin" };
  await renderPage({ specs: [directRequest({ apply_status: "failed", apply_error: "boom" })] });
  const row = rowOf("train-01");

  await click(moreMenuButton(row));
  await click(document.body.querySelector("[role='menuitem']"));

  expect(mocks.confirm.mock.calls[0][0].message).toBe("SpecificationsTab.adminConfirmCancelDirectMessage");
});

describe("按「套用」的確認訊息", () => {
  test("顯卡申請要搬移時說搬到哪個節點，不用寫了約 1～3 分鐘的那句", async () => {
    await renderPage({ specs: [gpuRequest({ target_node: "pve-b" })] });
    await click(buttonWith(rowOf("train-01"), "SpecRequestRow.apply"));
    expect(mocks.confirm).toHaveBeenCalledTimes(1);
    expect(mocks.confirm.mock.calls[0][0].message).toBe("SpecificationsTab.confirmApplyGpuMoveMessage(pve-b)");
  });

  test("顯卡申請不用搬移時用顯卡的確認訊息", async () => {
    await renderPage({ specs: [gpuRequest({ target_node: "pve-a" })] });
    await click(buttonWith(rowOf("train-01"), "SpecRequestRow.apply"));
    expect(mocks.confirm.mock.calls[0][0].message).toBe("SpecificationsTab.confirmApplyGpuMessage");
  });

  test("CPU／記憶體的申請沿用原本的確認訊息", async () => {
    await renderPage({
      specs: [{
        id: "c1", vmid: 322, resource_name: "web-01", change_type: "combined",
        status: "approved", apply_status: "ready", direct: false, reason: "記憶體不夠",
        current_cpu: 2, requested_cpu: 4, current_memory: 2048, requested_memory: 4096,
        created_at: "2026-12-10T06:00:00Z", reviewed_at: "2026-12-10T06:05:00Z", applied_at: null,
      }],
    });
    await click(buttonWith(rowOf("web-01"), "SpecRequestRow.apply"));
    expect(mocks.confirm.mock.calls[0][0].message).toBe("SpecRequestRow.confirmApplyDesc");
  });
});
