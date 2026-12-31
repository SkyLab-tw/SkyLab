// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listExemptions: vi.fn(),
  setExemption: vi.fn(),
  ban: vi.fn(),
  confirm: vi.fn(),
  t: (key, params) => [key, params?.vmid ?? params?.count ?? params?.message].filter((part) => part !== undefined).join(":"),
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

vi.mock("../../../services/miningIncidents", () => ({
  MiningIncidentsService: {
    list: mocks.list,
    listExemptions: mocks.listExemptions,
    setExemption: mocks.setExemption,
    ban: mocks.ban,
    dismiss: vi.fn(),
  },
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const { default: MiningIncidentsPanel } = await import("./MiningIncidentsPanel");

const BASE = {
  avg_cpu: 96.8,
  window_hours: 6,
  snapshot_name: "mining-202610160412",
  status: "suspended",
  review_note: null,
  detected_at: "2026-10-15T20:12:00Z",
};

let host;
let root;

beforeEach(() => {
  vi.resetAllMocks();
  mocks.listExemptions.mockResolvedValue([]);
  mocks.setExemption.mockResolvedValue({ vmid: 10388, exempt: false });
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPanel(props = {}) {
  await act(async () => root.render(withQueryClient(
    <MemoryRouter>
      <MiningIncidentsPanel {...props} />
    </MemoryRouter>,
  )));
  await flush();
}

test("顯示擁有者並把 VMID 連到資源詳情", async () => {
  mocks.list.mockResolvedValue([
    { ...BASE, id: "i1", vmid: 10388, owner_email: "s1110001@example.edu", owner_full_name: "王小明" },
    { ...BASE, id: "i2", vmid: 30215, owner_email: "s1120001@example.edu", owner_full_name: null },
    { ...BASE, id: "i3", vmid: 20419, owner_email: null, owner_full_name: null },
  ]);
  await renderPanel();

  const rows = [...host.querySelectorAll("tbody tr")];
  const link = rows[0].querySelector("a");
  expect(link.getAttribute("href")).toBe("/resource-mgmt/10388");
  expect(link.getAttribute("title")).toBe("MiningIncidentsPanel.openResourceDetail:10388");

  // 有姓名：姓名＋email；只有 email：只顯示 email 一次；查不到：未知使用者
  const ownerCell = (row) => row.querySelectorAll("td")[1].textContent;
  expect(ownerCell(rows[0])).toBe("王小明s1110001@example.edu");
  expect(ownerCell(rows[1])).toBe("s1120001@example.edu");
  expect(ownerCell(rows[2])).toBe("MiningIncidentsPanel.ownerUnknown");
});

test("首次就抓不到事件時顯示錯誤狀態並回報未知筆數", async () => {
  mocks.list.mockRejectedValue(new Error("503"));
  const onCountChange = vi.fn();
  await renderPanel({ onCountChange });

  expect(host.textContent).toContain("Error.retry");
  expect(host.textContent).not.toContain("MiningIncidentsPanel.emptyNone");
  expect(onCountChange).toHaveBeenLastCalledWith(null);
});

test("首次讀取失敗後按重試成功，顯示事件清單", async () => {
  let failing = true;
  mocks.list.mockImplementation(() => (failing
    ? Promise.reject(new Error("503"))
    : Promise.resolve([{ ...BASE, id: "i1", vmid: 10388, owner_email: null, owner_full_name: null }])));
  await renderPanel();
  expect(host.textContent).toContain("Error.retry");

  failing = false;
  const retry = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("Error.retry"));
  await act(async () => { retry.click(); });
  await flush();

  expect(host.textContent).not.toContain("Error.retry");
  expect(host.querySelector("tbody tr")).not.toBeNull();
  expect(host.textContent).toContain("10388");
});

test("沒有存證快照時顯示中性的沒有存證快照", async () => {
  mocks.list.mockResolvedValue([
    { ...BASE, id: "i1", vmid: 10388, snapshot_name: null, owner_email: null, owner_full_name: null },
  ]);
  await renderPanel();

  expect(host.textContent).toContain("MiningIncidentsPanel.snapshotNone");
  expect(host.textContent).not.toContain("MiningIncidentsPanel.snapshotFailed");
});

test("待處理事件不會被大量已結案事件擠出清單", async () => {
  const closed = Array.from({ length: 250 }, (_, i) => ({
    ...BASE, id: `closed-${i}`, vmid: 20000 + i, status: "banned", owner_email: null, owner_full_name: null,
  }));
  mocks.list.mockImplementation((params) => Promise.resolve(
    params?.status === "detected"
      ? [{ ...BASE, id: "old-pending", vmid: 10388, status: "detected", owner_email: null, owner_full_name: null }]
      : params?.status === "banned" ? closed : [],
  ));
  const onCountChange = vi.fn();
  await renderPanel({ onCountChange });

  expect(host.textContent).toContain("10388");
  expect(onCountChange).toHaveBeenLastCalledWith(1);
});

test("清單依偵測時間由新到舊，待處理在前、已結案在後", async () => {
  mocks.list.mockImplementation((params) => Promise.resolve(
    params?.status === "banned"
      ? [{ ...BASE, id: "b1", vmid: 111, status: "banned", detected_at: "2026-01-01T00:00:00Z", owner_email: null, owner_full_name: null }]
      : params?.status === "dismissed"
        ? [{ ...BASE, id: "d1", vmid: 222, status: "dismissed", detected_at: "2026-10-01T00:00:00Z", owner_email: null, owner_full_name: null }]
        : params?.status === "detected"
          ? [{ ...BASE, id: "det1", vmid: 333, status: "detected", detected_at: "2026-02-01T00:00:00Z", owner_email: null, owner_full_name: null }]
          : params?.status === "suspended"
            ? [{ ...BASE, id: "s1", vmid: 444, status: "suspended", detected_at: "2026-09-01T00:00:00Z", owner_email: null, owner_full_name: null }]
            : [],
  ));
  await renderPanel();

  const vmids = [...host.querySelectorAll("tbody tr")].map(
    (row) => row.querySelector("a")?.getAttribute("href")?.split("/").pop(),
  );
  expect(vmids).toEqual(["444", "333", "222", "111"]);
  /* 已結案的查詢上限是 200，待處理維持 1000 */
  expect(mocks.list).toHaveBeenCalledWith(expect.objectContaining({ status: "banned", limit: 200 }));
  expect(mocks.list).toHaveBeenCalledWith(expect.objectContaining({ status: "dismissed", limit: 200 }));
  expect(mocks.list).toHaveBeenCalledWith(expect.objectContaining({ status: "detected", limit: 1000 }));
  expect(mocks.list).toHaveBeenCalledWith(expect.objectContaining({ status: "suspended", limit: 1000 }));
});

test("已結案只保留最新的 200 筆", async () => {
  const closed = Array.from({ length: 250 }, (_, i) => ({
    ...BASE,
    id: `closed-${i}`,
    vmid: 20000 + i,
    status: "banned",
    /* 第 0 筆最新，其餘依序變舊 */
    detected_at: new Date(Date.UTC(2026, 9, 15) - i * 86400000).toISOString(),
    owner_email: null,
    owner_full_name: null,
  }));
  mocks.list.mockImplementation((params) => Promise.resolve(
    params?.status === "detected"
      ? [{ ...BASE, id: "old-pending", vmid: 10388, status: "detected", owner_email: null, owner_full_name: null }]
      : params?.status === "banned" ? closed : [],
  ));
  await renderPanel();

  const vmids = [...host.querySelectorAll("tbody tr")].map(
    (row) => row.querySelector("a")?.getAttribute("href")?.split("/").pop(),
  );
  expect(vmids).toHaveLength(201);
  expect(vmids[0]).toBe("10388");
  expect(vmids).toContain("20000");
  expect(vmids).not.toContain("20249");
});

test("停權後重抓清單，待處理數跟著更新", async () => {
  let banned = false;
  mocks.list.mockImplementation((params) => Promise.resolve(
    banned
      ? params?.status === "banned"
        ? [{ ...BASE, id: "i1", vmid: 10388, status: "banned", owner_email: null, owner_full_name: null }]
        : []
      : params?.status === "suspended"
        ? [{ ...BASE, id: "i1", vmid: 10388, owner_email: null, owner_full_name: null }]
        : [],
  ));
  mocks.confirm.mockResolvedValue(true);
  mocks.ban.mockImplementation(async () => { banned = true; return { status: "banned" }; });
  const onCountChange = vi.fn();
  await renderPanel({ onCountChange });
  expect(onCountChange).toHaveBeenLastCalledWith(1);
  expect(mocks.list).toHaveBeenCalledTimes(4);

  const banButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("MiningIncidentsPanel.ban"));
  await act(async () => banButton.click());
  await flush();

  expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({
    message: "MiningIncidentsPanel.banConfirmMessage:10388",
  }));
  expect(mocks.ban).toHaveBeenCalledWith("i1");
  expect(mocks.list).toHaveBeenCalledTimes(8);
  expect(onCountChange).toHaveBeenLastCalledWith(0);
  expect(host.textContent).toContain("MiningIncidentsPanel.statusBanned");
});

test("對未暫停的事件停權時確認文案不宣稱 VM 維持暫停，暫停失敗時報警告", async () => {
  mocks.list.mockImplementation((params) => Promise.resolve(
    params?.status === "detected"
      ? [{ ...BASE, id: "i1", vmid: 10388, status: "detected", owner_email: null, owner_full_name: null }]
      : [],
  ));
  mocks.confirm.mockResolvedValue(true);
  mocks.ban.mockResolvedValue({ status: "banned" });
  await renderPanel();

  const banButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("MiningIncidentsPanel.ban"));
  await act(async () => banButton.click());
  await flush();

  expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({
    message: "MiningIncidentsPanel.banConfirmMessageDetected:10388",
  }));
  expect(mocks.toast.warning).toHaveBeenCalledWith("MiningIncidentsPanel.toastBanSuccessStillRunning");
  expect(mocks.toast.success).not.toHaveBeenCalled();
});

test("對未暫停的事件停權時若已暫停，報成功", async () => {
  mocks.list.mockImplementation((params) => Promise.resolve(
    params?.status === "detected"
      ? [{ ...BASE, id: "i1", vmid: 10388, status: "detected", owner_email: null, owner_full_name: null }]
      : [],
  ));
  mocks.confirm.mockResolvedValue(true);
  mocks.ban.mockResolvedValue({ status: "banned", suspended_at: "2026-10-16T00:00:00Z" });
  await renderPanel();

  const banButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("MiningIncidentsPanel.ban"));
  await act(async () => banButton.click());
  await flush();

  expect(mocks.toast.success).toHaveBeenCalledWith("MiningIncidentsPanel.toastBanSuccess");
  expect(mocks.toast.warning).not.toHaveBeenCalled();
});

test("對未暫停的事件停權時，後端有備註就報警告並帶出原因", async () => {
  mocks.list.mockImplementation((params) => Promise.resolve(
    params?.status === "detected"
      ? [{ ...BASE, id: "i1", vmid: 10388, status: "detected", owner_email: null, owner_full_name: null }]
      : [],
  ));
  mocks.confirm.mockResolvedValue(true);
  mocks.ban.mockResolvedValue({
    status: "banned",
    suspended_at: null,
    review_note: "停權時無法確認機器已經停住",
  });
  await renderPanel();

  const banButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("MiningIncidentsPanel.ban"));
  await act(async () => banButton.click());
  await flush();

  expect(mocks.toast.warning).toHaveBeenCalledWith(
    "MiningIncidentsPanel.toastBanSuccessWithWarnings:停權時無法確認機器已經停住",
  );
  expect(mocks.toast.success).not.toHaveBeenCalled();
});

test("已暫停的事件停權時，後端無法確認機器停著就報警告並帶出原因", async () => {
  mocks.list.mockImplementation((params) => Promise.resolve(
    params?.status === "suspended"
      ? [{ ...BASE, id: "i1", vmid: 10388, owner_email: null, owner_full_name: null }]
      : [],
  ));
  mocks.confirm.mockResolvedValue(true);
  mocks.ban.mockResolvedValue({
    status: "banned",
    suspended_at: "2026-10-16T00:00:00Z",
    review_note: "停權時無法確認機器仍然停著",
  });
  await renderPanel();

  const banButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("MiningIncidentsPanel.ban"));
  await act(async () => banButton.click());
  await flush();

  expect(mocks.toast.warning).toHaveBeenCalledWith(
    "MiningIncidentsPanel.toastBanSuccessWithWarnings:停權時無法確認機器仍然停著",
  );
  expect(mocks.toast.success).not.toHaveBeenCalled();
});

test("誤判解除備註有長度上限並顯示字數", async () => {
  mocks.list.mockResolvedValue([
    { ...BASE, id: "i1", vmid: 10388, owner_email: null, owner_full_name: null },
  ]);
  await renderPanel();

  const dismissButton = [...host.querySelectorAll("button")]
    .find((b) => b.textContent.includes("MiningIncidentsPanel.dismissMisjudged"));
  await act(async () => dismissButton.click());
  await flush();

  const textarea = document.querySelector("#mining-note");
  expect(textarea.getAttribute("maxLength")).toBe("1024");
  expect(document.body.textContent).toContain("MiningIncidentsPanel.noteCount:0");

  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(textarea, "abc");
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await flush();
  expect(document.body.textContent).toContain("MiningIncidentsPanel.noteCount:3");
});

test("豁免中的機器在事件列與豁免清單顯示徽章，確認後解除豁免", async () => {
  mocks.list.mockResolvedValue([
    { ...BASE, id: "i1", vmid: 10388, status: "dismissed", owner_email: null, owner_full_name: null },
  ]);
  mocks.listExemptions.mockResolvedValue([{ vmid: 10388, exempt: true }]);
  mocks.confirm.mockResolvedValue(true);
  await renderPanel();

  expect(host.textContent).toContain("MiningIncidentsPanel.exemptionsTitle");
  expect(host.textContent).toContain("MiningIncidentsPanel.exemptBadge");
  expect([...host.querySelectorAll("a")].map((a) => a.getAttribute("href"))).toContain("/resource-mgmt/10388");

  const removeButton = [...host.querySelectorAll("button")]
    .find((b) => b.textContent.includes("MiningIncidentsPanel.removeExemption"));
  await act(async () => removeButton.click());
  await flush();

  expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({
    message: "MiningIncidentsPanel.removeExemptionConfirmMessage:10388",
  }));
  expect(mocks.setExemption).toHaveBeenCalledWith(10388, false);
  expect(mocks.toast.success).toHaveBeenCalledWith("MiningIncidentsPanel.toastExemptionRemoved");
});

test("解除豁免取消確認時不呼叫後端", async () => {
  mocks.list.mockResolvedValue([
    { ...BASE, id: "i1", vmid: 10388, status: "dismissed", owner_email: null, owner_full_name: null },
  ]);
  mocks.listExemptions.mockResolvedValue([{ vmid: 10388, exempt: true }]);
  mocks.confirm.mockResolvedValue(false);
  await renderPanel();

  const removeButton = [...host.querySelectorAll("button")]
    .find((b) => b.textContent.includes("MiningIncidentsPanel.removeExemption"));
  await act(async () => removeButton.click());
  await flush();

  expect(mocks.setExemption).not.toHaveBeenCalled();
});

test("手機（表格區約 325px）：一筆事件一張卡片，停權＋⋮（誤判解除），偵測證據點卡片展開", async () => {
  /* happy-dom 沒有版面：量的是包著表格的那一層（.tableScroll） */
  const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return this.firstElementChild?.tagName === "TABLE" ? 325 : 0; },
  });
  try {
    mocks.list.mockResolvedValue([
      { ...BASE, id: "i1", vmid: 10388, owner_email: "s1110001@example.edu", owner_full_name: "王小明" },
      { ...BASE, id: "i2", vmid: 30215, status: "dismissed", review_note: "VM 恢復失敗，請手動開機", owner_email: null, owner_full_name: null },
    ]);
    await renderPanel();

    expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");
    const [openCard, closedCard] = [...host.querySelectorAll("tbody tr")];
    const cardCells = (row) => [...row.children].filter((td) => !td.hasAttribute("data-card-part"));
    const [vmid, status, actions] = cardCells(openCard);
    expect(cardCells(openCard)).toHaveLength(3);
    expect(vmid.querySelector("a").getAttribute("href")).toBe("/resource-mgmt/10388");
    expect(vmid.textContent).toContain("王小明 · ");
    /* 偵測證據不擠在卡片上 */
    expect(vmid.textContent).not.toContain("96.8%");
    expect(status.textContent).toBe("MiningIncidentsPanel.statusSuspended");

    /* 一顆主要處置＋⋮：誤判解除在選單裡 */
    const buttons = [...actions.querySelectorAll("button")];
    expect(buttons.map((button) => button.textContent)).toEqual(["blockMiningIncidentsPanel.ban", "more_vert"]);
    await act(async () => buttons[1].click());
    expect([...document.querySelectorAll("[role='menuitem']")].map((item) => item.textContent)).toContain("undoMiningIncidentsPanel.dismissMisjudged");

    /* 已結案：沒有處置，結案備註接在 VMID 底下 */
    expect(cardCells(closedCard)[0].textContent).toContain("VM 恢復失敗，請手動開機");
    expect(cardCells(closedCard)[2].textContent).toBe("");

    await act(async () => vmid.click());
    const details = openCard.querySelector("[data-card-part='details']");
    expect([...details.querySelectorAll("dt")].map((dt) => dt.textContent)).toEqual([
      "MiningIncidentsPanel.colAvgCpu",
      "MiningIncidentsPanel.colWindow",
      "MiningIncidentsPanel.colSnapshot",
    ]);
    expect([...details.querySelectorAll("dd")].map((dd) => dd.textContent)).toEqual([
      "96.8%",
      "MiningIncidentsPanel.hoursValue",
      "photo_cameramining-202610160412",
    ]);
  } finally {
    if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
    else delete HTMLElement.prototype.clientWidth;
  }
});
