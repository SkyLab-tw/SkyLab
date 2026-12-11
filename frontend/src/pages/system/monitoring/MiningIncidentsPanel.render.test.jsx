// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  ban: vi.fn(),
  confirm: vi.fn(),
  t: (key, params) => (params?.vmid ? `${key}:${params.vmid}` : key),
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

vi.mock("../../../services/miningIncidents", () => ({
  MiningIncidentsService: { list: mocks.list, ban: mocks.ban, dismiss: vi.fn() },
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

test("首次就抓不到事件時顯示空狀態並回報 0 筆待處理", async () => {
  mocks.list.mockRejectedValue(new Error("503"));
  const onCountChange = vi.fn();
  await renderPanel({ onCountChange });

  expect(host.textContent).toContain("MiningIncidentsPanel.emptyNone");
  expect(onCountChange).toHaveBeenLastCalledWith(0);
});

test("停權後重抓清單，待處理數跟著更新", async () => {
  mocks.list
    .mockResolvedValueOnce([{ ...BASE, id: "i1", vmid: 10388, owner_email: null, owner_full_name: null }])
    .mockResolvedValueOnce([{ ...BASE, id: "i1", vmid: 10388, status: "banned", owner_email: null, owner_full_name: null }]);
  mocks.confirm.mockResolvedValue(true);
  mocks.ban.mockResolvedValue({});
  const onCountChange = vi.fn();
  await renderPanel({ onCountChange });
  expect(onCountChange).toHaveBeenLastCalledWith(1);

  const banButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("MiningIncidentsPanel.ban"));
  await act(async () => banButton.click());
  await flush();

  expect(mocks.ban).toHaveBeenCalledWith("i1");
  expect(mocks.list).toHaveBeenCalledTimes(2);
  expect(onCountChange).toHaveBeenLastCalledWith(0);
  expect(host.textContent).toContain("MiningIncidentsPanel.statusBanned");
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
