import { describe, expect, it } from "vitest";
import { mergePendingLayout, topologyView } from "./pageState";

const topology = { nodes: [], edges: [] };

describe("topologyView", () => {
  it("已有拓撲時重新載入仍顯示圖，不卸載", () => {
    expect(topologyView({ loading: true, error: "", topology })).toBe("graph");
  });
});

describe("mergePendingLayout", () => {
  const node = (id, x, y) => ({ id, position: { x, y } });

  it("debounce 期間連續拖曳不同節點，兩個節點都會送出", () => {
    const pending = new Map();
    mergePendingLayout(pending, [node("101", 10.4, 20.6)], "gateway");
    mergePendingLayout(pending, [node("gateway", 300, 40)], "gateway");
    expect([...pending.values()]).toEqual([
      { vmid: 101, node_type: "vm", position_x: 10, position_y: 21 },
      { vmid: null, node_type: "gateway", position_x: 300, position_y: 40 },
    ]);
  });
});
