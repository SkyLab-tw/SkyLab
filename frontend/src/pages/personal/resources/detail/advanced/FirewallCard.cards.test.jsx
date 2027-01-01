// @vitest-environment happy-dom
/*
 * 防火牆規則表的窄版收欄與卡片（樣式規範表格規則四）：
 * 依序收起備註、順序、協定、來源／目的，收起的內容改寫在 Port 那一欄；手機寬度改成卡片，
 * 啟用開關與刪除鈕留在卡片上，順序與備註點卡片展開。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const fw = vi.hoisted(() => ({
  getVmRules: vi.fn(),
  getVmOptions: vi.fn(),
  getVmTopology: vi.fn(),
  deleteVmRule: vi.fn(),
  updateVmRule: vi.fn(),
  deleteConnection: vi.fn(),
}));
const toast = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }));
/* 帶 value 的字串把值接在後面，才驗得到「來源 10.0.0.0/24」 */
const i18n = vi.hoisted(() => ({
  t: (key, options) => (options?.value != null ? `${key}:${options.value}` : key),
  i18n: { language: "zh-TW" },
}));
vi.mock("react-i18next", async (importOriginal) => ({ ...await importOriginal(), useTranslation: () => i18n }));
vi.mock("../../../../../services/firewall", () => fw);
vi.mock("../../../../../components/ConnectionDialog/ConnectionDialog", () => ({ default: () => null }));
vi.mock("../../../../../hooks/useToast", () => ({ useToast: () => toast }));
vi.mock("../../../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => () => Promise.resolve(true) }));
vi.mock("./MiniTopology", () => ({ default: () => <div data-testid="mini-topology" /> }));

import { createTestQueryClient, withQueryClient } from "../../../../../queries/testing";
import FirewallCard from "./FirewallCard";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const MANAGED = { pos: 0, type: "out", action: "ACCEPT", proto: "tcp", dport: "5432", dest: "10.30.7.19", comment: "SkyLab: → db", enable: 1, is_managed: true };
const WEB = { pos: 1, type: "in", action: "ACCEPT", proto: "tcp", dport: "80,443", source: "140.131.0.0/16", comment: "校內網路", enable: 1 };
const ALL_OUT = { pos: 2, type: "out", action: "DROP", proto: null, dport: null, dest: null, comment: null, enable: 0 };
/* 用 macro 的規則沒有 proto／dport，介面限定在 iface */
const MACRO_SSH = { pos: 0, type: "in", action: "ACCEPT", enable: 1, macro: "SSH", iface: "net0" };
/* proto、dport、macro、sport、iface 五個欄位全空 */
const NO_SELECTORS = { pos: 1, type: "in", action: "ACCEPT", enable: 1, proto: null, dport: null, macro: null, sport: null, iface: null };
const SPORT_ONLY = { pos: 2, type: "in", action: "ACCEPT", enable: 1, sport: "1024:2048" };

let host;
let root;
let tableWidth;
const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");

beforeEach(() => {
  Object.values(fw).forEach((fn) => fn.mockReset());
  fw.getVmOptions.mockResolvedValue({ enable: 1, policy_in: "DROP", policy_out: "ACCEPT" });
  fw.getVmRules.mockResolvedValue([MANAGED, WEB, ALL_OUT]);
  fw.getVmTopology.mockResolvedValue({ nodes: [{ vmid: 101, name: "web-01", node_type: "vm", can_manage: true }], edges: [] });
  /* happy-dom 沒有版面：表格區（.tableFit）的寬度由測試指定 */
  tableWidth = 0;
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return String(this.className).includes("tableFit") ? tableWidth : 0; },
  });
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  document.body.innerHTML = "";
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
});

async function renderAt(width) {
  tableWidth = width;
  await act(async () => root.render(withQueryClient(<FirewallCard vmid={101} canManage />, createTestQueryClient())));
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
const rows = () => [...host.querySelectorAll("tbody tr")];

test("筆電寬度八欄都在，Port 欄只寫 Port", async () => {
  await renderAt(897);
  expect(headers()).toEqual([
    "#", "FirewallCard.direction", "FirewallCard.protocol", "FirewallCard.port", "FirewallCard.sourceCol",
    "FirewallCard.action", "FirewallCard.noteCol", "FirewallCard.actionsCol",
  ]);
  expect(rows()[1].cells[3].textContent).toBe("80, 443");
});

test("筆電寬度備註欄換行顯示全文：受管規則用換行的提示樣式、一般備註用換行的文字樣式", async () => {
  await renderAt(897);
  const managedNote = rows()[0].cells[6];
  const userNote = rows()[1].cells[6];
  expect(managedNote.className).toContain("noteCell");
  expect(managedNote.className).not.toContain("detailCell");
  expect(managedNote.textContent).toContain("FirewallCard.managedByService");
  expect(managedNote.querySelector("[class*='noteHint']")).not.toBeNull();
  expect(userNote.className).toContain("noteCell");
  expect(userNote.textContent).toBe("校內網路");
  expect(userNote.querySelector("[class*='noteText']")).not.toBeNull();
});

test("開著 AI 助手時只留方向、Port、動作、操作；協定、來源／目的、備註寫進 Port 欄，不橫捲", async () => {
  await renderAt(520);
  expect(headers()).toEqual([
    "FirewallCard.direction", "FirewallCard.port", "FirewallCard.action", "FirewallCard.actionsCol",
  ]);
  expect(host.querySelector("table").dataset.layout).toBeUndefined();
  const port = rows()[1].cells[1];
  expect(port.textContent).toBe("TCP 80, 443FirewallCard.peerSource:140.131.0.0/16校內網路");
  /* 鎖定規則的備註寫「由連線管理」；出站規則看目的 */
  expect(rows()[0].cells[1].textContent).toBe("TCP 5432FirewallCard.peerDest:10.30.7.19lockFirewallCard.managedByService");
  /* 沒寫備註的規則不多一行 */
  expect(rows()[2].cells[1].textContent).toBe("FirewallCard.anyFirewallCard.peerDest:FirewallCard.any");
});

test("手機寬度改成卡片：方向＋協定 Port、來源／目的、動作徽章；啟用開關與刪除鈕照樣能按，順序與備註點卡片展開", async () => {
  fw.updateVmRule.mockResolvedValue({});
  await renderAt(278);
  expect(host.querySelector("table").dataset.layout).toBe("cards");
  const card = rows()[1];
  /* 方向那一格在卡片上不畫，由 Port 那一格畫成標題 */
  const [main, action, actions] = [...card.cells].filter((cell) => !cell.dataset.cardPart);
  expect(main.textContent).toBe("FirewallCard.directionInTCP 80, 443FirewallCard.peerSource:140.131.0.0/16");
  expect(action.textContent).toBe("FirewallCard.policyAccept");
  expect(actions.dataset.align).toBe("end");
  expect(actions.querySelector('[role="switch"]')).not.toBeNull();
  expect(actions.querySelector('button[title="FirewallCard.deleteRule"]')).not.toBeNull();

  /* 協定與 Port 都沒指定的規則寫「所有流量」；鎖定規則沒有開關，卡片上標「由連線管理」 */
  expect(rows()[2].cells[0].textContent).toContain("FirewallCard.allTraffic");
  expect(rows()[0].textContent).toContain("FirewallCard.managedByService");
  expect(rows()[0].querySelector('[role="switch"]')).toBeNull();

  await act(async () => card.querySelector('[data-card-part="toggle"] button').click());
  const expanded = card.querySelector('[data-card-part="details"]');
  expect([...expanded.querySelectorAll("dt")].map((el) => el.textContent)).toEqual([
    "FirewallCard.orderCol", "FirewallCard.noteCol",
  ]);
  expect([...expanded.querySelectorAll("dd")].map((el) => el.textContent)).toEqual(["2", "校內網路"]);

  /* 開關在卡片上直接生效（送出停用） */
  fw.getVmRules.mockResolvedValue([MANAGED, WEB, ALL_OUT]);
  await act(async () => actions.querySelector('[role="switch"]').click());
  await act(async () => { for (let i = 0; i < 10; i += 1) await Promise.resolve(); });
  expect(fw.updateVmRule).toHaveBeenCalledTimes(1);
});

test("卡片版：用 macro 的規則顯示 macro 與介面，不寫所有流量；只有五個欄位全空才寫所有流量", async () => {
  fw.getVmRules.mockResolvedValue([MACRO_SSH, NO_SELECTORS, SPORT_ONLY]);
  await renderAt(278);
  expect(host.querySelector("table").dataset.layout).toBe("cards");
  const macroRow = rows()[0];
  expect(macroRow.textContent).toContain("SSH");
  expect(macroRow.textContent).toContain("FirewallCard.interface:net0");
  expect(macroRow.textContent).not.toContain("FirewallCard.allTraffic");
  /* 只有 sport 的規則也有限定，不可寫成所有流量 */
  expect(rows()[2].textContent).toContain("FirewallCard.sourcePort:1024:2048");
  expect(rows()[2].textContent).not.toContain("FirewallCard.allTraffic");
  expect(rows()[1].textContent).toContain("FirewallCard.allTraffic");
});

test("表格版：用 macro 的規則的 Port 欄顯示 macro 與介面，協定欄不寫任意", async () => {
  fw.getVmRules.mockResolvedValue([MACRO_SSH, NO_SELECTORS, SPORT_ONLY]);
  await renderAt(897);
  const macroRow = rows()[0];
  expect(macroRow.cells[2].textContent).toBe("—");
  expect(macroRow.cells[3].textContent).toContain("SSH");
  expect(macroRow.cells[3].textContent).toContain("FirewallCard.interface:net0");
  expect(macroRow.cells[3].textContent).not.toContain("FirewallCard.allTraffic");
  expect(rows()[2].cells[3].textContent).toContain("FirewallCard.sourcePort:1024:2048");
});
