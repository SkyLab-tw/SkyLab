/**
 * pageState 的性質測試（fast-check）：拓撲內容區狀態與待存佈局。
 * 範例測試在 pageState.test.js。
 */

import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { mergePendingLayout, toLayoutEntry, topologyView } from "./pageState";

const GATEWAY = "gateway";

const nodeArb = fc.record({
  id: fc.oneof(fc.constant(GATEWAY), fc.integer({ min: 100, max: 999999 }).map(String)),
  position: fc.record({
    x: fc.double({ min: -1e5, max: 1e5, noNaN: true, noDefaultInfinity: true }),
    y: fc.double({ min: -1e5, max: 1e5, noNaN: true, noDefaultInfinity: true }),
  }),
});

describe("topologyView", () => {
  // Regression: 3c4c25ac 新增／刪除連線後重新整理時整張圖與開著的規則面板被卸載（重新載入中改顯示轉圈）
  it("keeps the graph mounted while reloading, and an error always wins", async () => {
    await fc.assert(
      fc.property(
        fc.boolean(),
        fc.oneof(fc.constant(""), fc.constant(null), fc.constant(undefined), fc.string({ minLength: 1 })),
        fc.option(fc.record({ nodes: fc.array(fc.anything(), { maxLength: 2 }), edges: fc.constant([]) }), { nil: null }),
        (loading, error, topology) => {
          const view = topologyView({ loading, error, topology });
          if (error) expect(view).toBe("error");
          else if (topology) expect(view).toBe("graph");
          else expect(view).toBe(loading ? "spinner" : null);
          /* 已經有圖（或已經出錯）時，loading 怎麼變都不影響畫面 */
          if (topology || error) expect(topologyView({ loading: !loading, error, topology })).toBe(view);
        },
      ),
    );
  });
});

describe("toLayoutEntry", () => {
  it("rounds positions to the nearest integer and marks only the gateway as having no vmid", async () => {
    await fc.assert(
      fc.property(nodeArb, (node) => {
        const entry = toLayoutEntry(node, GATEWAY);
        expect(Number.isInteger(entry.position_x)).toBe(true);
        expect(Number.isInteger(entry.position_y)).toBe(true);
        expect(Math.abs(entry.position_x - node.position.x)).toBeLessThanOrEqual(0.5);
        expect(Math.abs(entry.position_y - node.position.y)).toBeLessThanOrEqual(0.5);
        if (node.id === GATEWAY) expect(entry).toMatchObject({ vmid: null, node_type: "gateway" });
        else expect(entry).toMatchObject({ vmid: Number(node.id), node_type: "vm" });
      }),
    );
  });
});

describe("mergePendingLayout", () => {
  // Regression: 3c4c25ac debounce 期間連續拖了不同節點時只送出最後一次，前一次的位置被丟掉
  it("keeps every node dragged during the debounce window, each at its latest position", async () => {
    await fc.assert(
      fc.property(fc.array(fc.array(nodeArb, { maxLength: 4 }), { maxLength: 6 }), (batches) => {
        const pending = new Map();
        for (const batch of batches) mergePendingLayout(pending, batch, GATEWAY);
        const all = batches.flat();
        expect(new Set(pending.keys())).toEqual(new Set(all.map((n) => n.id)));
        for (const [id, entry] of pending) {
          const latest = all.filter((n) => n.id === id).at(-1);
          expect(entry).toEqual(toLayoutEntry(latest, GATEWAY));
        }
        /* 分批併與一次併完全一樣 */
        expect([...mergePendingLayout(new Map(), all, GATEWAY)]).toEqual([...pending]);
      }),
    );
  });

  it("tolerates a missing batch", async () => {
    await fc.assert(
      fc.property(fc.array(nodeArb, { maxLength: 4 }), fc.constantFrom(null, undefined), (seed, missing) => {
        const pending = mergePendingLayout(new Map(), seed, GATEWAY);
        const before = [...pending];
        expect(mergePendingLayout(pending, missing, GATEWAY)).toBe(pending);
        expect([...pending]).toEqual(before);
      }),
    );
  });
});
