// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import { afterEach, beforeEach, describe, expect, test } from "vitest";

import DataTable from "./DataTable";
import { baseFeatures } from "./features";

const columnHelper = createColumnHelper();

/* 欄位定義放模組層級：v9 的 FlexRender 把函式型的 cell 當元件掛載，render 裡新建會讓整格重新掛載 */
const columns = columnHelper.columns([
  columnHelper.accessor("name", {
    header: "Name",
    cell: ({ row }) => <strong>{row.original.name}</strong>,
    meta: { thClassName: "th", tdClassName: "td" },
  }),
  columnHelper.accessor("size", {
    header: () => <span>Size</span>,
    cell: (info) => info.getValue(),
    meta: {
      thClassName: "th thRight",
      tdClassName: (row) => (row.original.size > 10 ? "td big" : "td"),
      tdProps: (row) => ({ title: `size ${row.original.size}` }),
    },
  }),
  columnHelper.display({
    id: "actions",
    header: "",
    cell: ({ row, table, rowState }) => (
      <button type="button" onClick={() => table.options.meta?.onPick(row.original)}>
        {rowState?.busy ? "busy" : "pick"}
      </button>
    ),
    meta: { align: "end" },
  }),
]);

const ITEMS = [
  { id: 1, name: "alpha", size: 5 },
  { id: 2, name: "beta", size: 20 },
];

let host;
let root;
let picked;

function SimpleTable({ items = ITEMS, ...props }) {
  const table = useTable({
    features: baseFeatures,
    columns,
    data: items,
    getRowId: (item) => String(item.id),
    meta: { onPick: (item) => { picked = item; } },
  });
  return <DataTable table={table} className="table" {...props} />;
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  picked = null;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("DataTable", () => {
  test("renders the same markup as a hand-written table: thead/th classes, rows, td classes", async () => {
    await act(async () => { root.render(<SimpleTable />); });

    const table = host.querySelector("table.table");
    expect(table).not.toBeNull();
    const ths = [...table.querySelectorAll("thead th")];
    expect(ths.map((th) => th.className)).toEqual(["th", "th thRight", ""]);
    expect(ths.map((th) => th.textContent)).toEqual(["Name", "Size", ""]);

    const rows = [...table.querySelectorAll("tbody tr")];
    expect(rows).toHaveLength(2);
    expect(rows[0].querySelector("td strong").textContent).toBe("alpha");
    expect([...rows[1].querySelectorAll("td")].map((td) => td.className)).toEqual(["td", "td big", ""]);
    expect(rows[1].querySelectorAll("td")[1].getAttribute("title")).toBe("size 20");
  });
});
