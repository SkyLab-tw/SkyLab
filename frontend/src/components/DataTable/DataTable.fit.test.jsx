// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import { afterEach, beforeEach, describe, expect, test } from "vitest";

import DataTable, { DataTableCells } from "./DataTable";
import { baseFeatures } from "./features";
import { useTableFitContext } from "./TableFitContext";
import useTableFit, { fitColumns } from "../../hooks/useTableFit";

/*
 * 表格窄版收欄（樣式規範「表格」規則四）：表格區不夠寬時依 fold 順序收起次要欄位，
 * 收到底仍放不下就改成卡片（data-layout="cards"），全站不橫捲；沒有詳情頁的表點卡片原地展開（cardDetails）。
 */

const FIT_COLUMNS = Object.freeze([
  { id: "name", width: 200 },
  { id: "node", width: 100, fold: 1 },
  { id: "status", width: 150 },
  { id: "ip", width: 150, fold: 2 },
  { id: "actions", width: 100 },
]);

const columnHelper = createColumnHelper();

function NameCell({ row }) {
  const fit = useTableFitContext();
  return <>{row.original.name}{fit.isFolded("node") && <small> · {row.original.node}</small>}</>;
}

const columns = columnHelper.columns([
  columnHelper.display({ id: "name", header: "Name", cell: NameCell }),
  columnHelper.display({ id: "node", header: "Node", cell: ({ row }) => row.original.node }),
  columnHelper.display({ id: "status", header: "Status", cell: () => "running" }),
  columnHelper.display({ id: "ip", header: "IP", cell: () => "10.0.0.1" }),
  columnHelper.display({ id: "actions", header: "", cell: () => <button type="button">open</button> }),
]);

const ITEMS = [{ id: "a", name: "web", node: "pve-01" }];

/* 自己畫 <td> 的列（像群組列）也要跟著跳過收起的欄 */
function HandWrittenRow() {
  const fit = useTableFitContext();
  return (
    <tr data-hand>
      <td>group</td>
      {!fit.isFolded("node") && <td>pve-02</td>}
      <td>ok</td>
      {!fit.isFolded("ip") && <td>2/3</td>}
      <td />
    </tr>
  );
}

/* 名稱欄吸收多出來的寬度（grow）：其他欄固定 */
const GROW_FIT_COLUMNS = Object.freeze(FIT_COLUMNS.map((column) => (column.id === "name" ? { ...column, grow: true } : column)));

function FitTable({ fitColumns = FIT_COLUMNS }) {
  const fit = useTableFit(fitColumns);
  const table = useTable({ features: baseFeatures, columns, data: ITEMS, getRowId: (item) => item.id });
  return (
    <div ref={fit.ref} data-wrap>
      <DataTable
        table={table}
        fit={fit}
        renderRow={(row) => <tr key={row.id} data-row><DataTableCells row={row} /></tr>}
      >
        <HandWrittenRow />
      </DataTable>
    </div>
  );
}

let host;
let root;
let wrapWidth;
let resizeCallbacks;
const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
const originalResizeObserver = globalThis.ResizeObserver;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  wrapWidth = 0;
  resizeCallbacks = [];
  /* happy-dom 沒有版面，表格區寬度由測試指定；ResizeObserver 換成手動觸發 */
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return this.hasAttribute("data-wrap") ? wrapWidth : 0; },
  });
  globalThis.ResizeObserver = class {
    constructor(callback) { this.callback = callback; }
    observe() { resizeCallbacks.push(this.callback); }
    disconnect() { resizeCallbacks = resizeCallbacks.filter((callback) => callback !== this.callback); }
  };
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
  globalThis.ResizeObserver = originalResizeObserver;
});

const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
const colWidths = () => [...host.querySelectorAll("colgroup col")].map((col) => col.style.width);
const handCells = () => [...host.querySelectorAll("tr[data-hand] td")].map((td) => td.textContent);

describe("fitColumns", () => {
  test("folds columns in fold order only until the rest fits", () => {
    expect(fitColumns(FIT_COLUMNS, 800)).toMatchObject({ minWidth: 700, cards: false });
    expect([...fitColumns(FIT_COLUMNS, 800).folded]).toEqual([]);

    const narrow = fitColumns(FIT_COLUMNS, 650);
    expect([...narrow.folded]).toEqual(["node"]);
    expect(narrow).toMatchObject({ minWidth: 600, cards: false });

    const narrower = fitColumns(FIT_COLUMNS, 500);
    expect([...narrower.folded]).toEqual(["node", "ip"]);
    expect(narrower).toMatchObject({ minWidth: 450, cards: false });
  });

  test("still too narrow after every fold: cards instead of scrolling (no min-width)", () => {
    const tight = fitColumns(FIT_COLUMNS, 400);
    expect([...tight.folded]).toEqual(["node", "ip"]);
    expect(tight).toMatchObject({ minWidth: 0, cards: true });
  });

  test("cardFold columns stay in the table and fold only in cards", () => {
    /* 監控頁 VM 名稱這類：表格模式照樣顯示，卡片模式才收（內容已畫進主欄） */
    const withCardFold = [{ id: "vmid", width: 80 }, { id: "name", width: 170, cardFold: true }, { id: "metric", width: 100 }];
    expect([...fitColumns(withCardFold, 400).folded]).toEqual([]);
    expect(fitColumns(withCardFold, 300)).toMatchObject({ cards: true });
    expect([...fitColumns(withCardFold, 300).folded]).toEqual(["name"]);
  });

  test("no width measured yet (not mounted, tests): nothing folds, never cards", () => {
    expect(fitColumns(FIT_COLUMNS, 0)).toMatchObject({ minWidth: 700, cards: false });
    expect([...fitColumns(FIT_COLUMNS, 0).folded]).toEqual([]);
  });
});

const SELECT_FIT_COLUMNS = Object.freeze([{ id: "select", width: 40, select: true }, ...FIT_COLUMNS]);

const selectColumns = columnHelper.columns([
  columnHelper.display({ id: "select", header: "", cell: () => <input type="checkbox" aria-label="pick" /> }),
  ...columns,
]);

function CardsTable({ cardDetails = null, onRowClick }) {
  const fit = useTableFit(SELECT_FIT_COLUMNS);
  const table = useTable({ features: baseFeatures, columns: selectColumns, data: ITEMS, getRowId: (item) => item.id });
  return (
    <div ref={fit.ref} data-wrap>
      <DataTable
        table={table}
        fit={fit}
        cardDetails={cardDetails}
        renderRow={(row) => <tr key={row.id} data-row onClick={onRowClick}><DataTableCells row={row} /></tr>}
      />
    </div>
  );
}

describe("DataTable fit", () => {
  test("wide enough: every column, colgroup from the fit widths, min-width is the total", async () => {
    wrapWidth = 900;
    await act(async () => { root.render(<FitTable />); });

    expect(headers()).toEqual(["Name", "Node", "Status", "IP", ""]);
    expect(colWidths()).toEqual(["200px", "100px", "150px", "150px", "100px"]);
    const table = host.querySelector("table");
    expect(table.style.minWidth).toBe("700px");
    expect(table.hasAttribute("data-layout")).toBe(false);
    expect(handCells()).toEqual(["group", "pve-02", "ok", "2/3", ""]);
  });

  test("grow: that column's <col> has no width so it takes the extra space; its width still counts for min-width and folding", async () => {
    wrapWidth = 900;
    await act(async () => { root.render(<FitTable fitColumns={GROW_FIT_COLUMNS} />); });
    expect(colWidths()).toEqual(["", "100px", "150px", "150px", "100px"]);
    expect(host.querySelector("table").style.minWidth).toBe("700px");

    wrapWidth = 500;
    await act(async () => { resizeCallbacks.forEach((callback) => callback()); });
    expect(colWidths()).toEqual(["", "150px", "100px"]);
    expect(host.querySelector("table").style.minWidth).toBe("450px");
  });

  test("narrow: folded columns drop out of header, colgroup, data rows and hand-written rows; the main cell shows the folded value", async () => {
    wrapWidth = 500;
    await act(async () => { root.render(<FitTable />); });

    expect(headers()).toEqual(["Name", "Status", ""]);
    expect(colWidths()).toEqual(["200px", "150px", "100px"]);
    expect(host.querySelector("table").style.minWidth).toBe("450px");
    const dataCells = [...host.querySelectorAll("tr[data-row] td")].map((td) => td.textContent);
    expect(dataCells).toEqual(["web · pve-01", "running", "open"]);
    expect(handCells()).toEqual(["group", "ok", ""]);
  });

  test("follows the container when it is resized; turns into cards once even the folded table does not fit", async () => {
    wrapWidth = 900;
    await act(async () => { root.render(<FitTable />); });
    expect(headers()).toHaveLength(5);

    wrapWidth = 650;
    await act(async () => { resizeCallbacks.forEach((callback) => callback()); });
    expect(headers()).toEqual(["Name", "Status", "IP", ""]);

    wrapWidth = 400;
    await act(async () => { resizeCallbacks.forEach((callback) => callback()); });
    const table = host.querySelector("table");
    expect(table.getAttribute("data-layout")).toBe("cards");
    expect(table.getAttribute("data-folded")).toBe("node ip");
    expect(table.style.minWidth).toBe("");
    expect(host.querySelector("colgroup")).toBeNull();

    wrapWidth = 500;
    await act(async () => { resizeCallbacks.forEach((callback) => callback()); });
    expect(table.hasAttribute("data-layout")).toBe(false);
    expect(colWidths()).toEqual(["200px", "150px", "100px"]);
  });

  test("cards: the checkbox cell is marked as the select part; no cardDetails means no toggle or details", async () => {
    wrapWidth = 400;
    await act(async () => { root.render(<CardsTable />); });
    const cells = [...host.querySelectorAll("tr[data-row] td")];
    expect(cells.map((td) => td.getAttribute("data-card-part"))).toEqual(["select", null, null, null]);
    expect(cells.map((td) => td.textContent)).toEqual(["", "web · pve-01", "running", "open"]);
    expect(host.querySelector("[data-card-part='toggle']")).toBeNull();
  });

  test("switching column sets in cards mode updates selectId even when folded/minWidth/cards are the same", async () => {
    /* 只量 fit 的探針：兩組欄位表卡片模式下收起的欄與 minWidth 都相同，只差有沒有勾選欄 */
    let latestFit;
    function FitProbe({ fitColumns }) {
      const fit = useTableFit(fitColumns);
      latestFit = fit;
      return <div ref={fit.ref} data-wrap />;
    }

    wrapWidth = 400;
    await act(async () => { root.render(<FitProbe fitColumns={FIT_COLUMNS} />); });
    expect(latestFit.cards).toBe(true);
    expect(latestFit.selectId).toBeNull();

    await act(async () => { root.render(<FitProbe fitColumns={SELECT_FIT_COLUMNS} />); });
    expect(latestFit.cards).toBe(true);
    expect(latestFit.selectId).toBe("select");
  });

  test("cardDetails: a toggle and a details part per card; clicking the card (not its buttons) opens the listed columns", async () => {
    wrapWidth = 400;
    let rowClicks = 0;
    await act(async () => { root.render(<CardsTable cardDetails={["ip", "node"]} onRowClick={() => { rowClicks += 1; }} />); });
    const toggle = host.querySelector("[data-card-part='toggle'] button");
    const details = host.querySelector("[data-card-part='details']");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.getAttribute("aria-controls")).toBe(details.id);
    /* 沒展開過不畫明細 */
    expect(details.querySelector("dl")).toBeNull();

    /* 點卡片上的按鈕、勾選框：不開合 */
    const openButton = [...host.querySelectorAll("tr[data-row] button")].find((button) => button.textContent === "open");
    await act(async () => { openButton.click(); });
    await act(async () => { host.querySelector("tr[data-row] input[type='checkbox']").click(); });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");

    /* 點卡片空白處（名稱）：展開，依 cardDetails 的順序列出「表頭：值」；列自己的 onClick 照樣收得到 */
    await act(async () => { host.querySelectorAll("tr[data-row] td")[1].click(); });
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect([...details.querySelectorAll("dt")].map((dt) => dt.textContent)).toEqual(["IP", "Node"]);
    expect([...details.querySelectorAll("dd")].map((dd) => dd.textContent)).toEqual(["10.0.0.1", "pve-01"]);
    expect(rowClicks).toBe(3);

    /* 點展開區不收合（裡面的字要能選取）；按開合鈕收合，內容留著給收合動畫 */
    await act(async () => { details.querySelector("dd").click(); });
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    await act(async () => { toggle.click(); });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(details.querySelector("dl")).not.toBeNull();
  });

  test("cardDetails items that are not columns: their own label and render; empty values are skipped", async () => {
    wrapWidth = 400;
    const note = { id: "note", label: "Note", render: ({ row }) => `${row.original.name} server` };
    const empty = { id: "empty", label: "Empty", render: () => null };
    await act(async () => { root.render(<CardsTable cardDetails={["ip", note, empty]} />); });
    await act(async () => { host.querySelector("[data-card-part='toggle'] button").click(); });
    const details = host.querySelector("[data-card-part='details']");
    expect([...details.querySelectorAll("dt")].map((dt) => dt.textContent)).toEqual(["IP", "Note"]);
    expect([...details.querySelectorAll("dd")].map((dd) => dd.textContent)).toEqual(["10.0.0.1", "web server"]);
  });

  test("cardDetails only applies to cards: a table that fits has no toggle or details", async () => {
    wrapWidth = 900;
    await act(async () => { root.render(<CardsTable cardDetails={["ip"]} />); });
    expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
    expect(host.querySelector("[data-card-part='toggle'], [data-card-part='details']")).toBeNull();
  });
});
