import { describe, it, expect } from "vitest";
import { buildFlow, describePort, edgeLabel, focusEdges, isOutboundEdge, portLabel, withPortIndexing } from "./buildFlow";

/* 三台機器：一條對外開放、一條對外連線、一條內部互通 */
const topology = {
  nodes: [
    { node_type: "gateway", vmid: null, position_x: 0, position_y: 0 },
    { node_type: "vm", vmid: 101, name: "web", position_x: 200, position_y: 0 },
    { node_type: "vm", vmid: 102, name: "db", position_x: 400, position_y: 0 },
  ],
  edges: [
    { source_vmid: null, target_vmid: 101, ports: [{ port: 80, protocol: "tcp" }] },
    { source_vmid: 101, target_vmid: null, ports: [{ port: 443, protocol: "tcp" }] },
    { source_vmid: 101, target_vmid: 102, ports: [{ port: 5432, protocol: "tcp" }] },
  ],
};

describe("isOutboundEdge", () => {
  it("欄位缺漏時不會誤判成上網線", () => {
    expect(isOutboundEdge({})).toBe(false);
    expect(isOutboundEdge(null)).toBe(false);
  });
});

describe("buildFlow 邊 id", () => {
  it("同一組來源→目標重複出現時 id 仍唯一", () => {
    const dup = topology.edges[2];
    const { edges } = buildFlow({ ...topology, edges: [dup, { ...dup }] });
    expect(new Set(edges.map((e) => e.id)).size).toBe(2);
  });

  it("同一對機器同時有受管與手動兩條邊時，順序對調 id 不變", () => {
    const managed = { source_vmid: 100, target_vmid: 200, topology_managed: true, ports: [{ port: 3306, protocol: "tcp" }] };
    const manual = { source_vmid: 100, target_vmid: 200, ports: [{ port: 8080, protocol: "tcp" }] };
    const first = buildFlow({ nodes: topology.nodes, edges: [managed, manual] });
    const swapped = buildFlow({ nodes: topology.nodes, edges: [manual, managed] });
    const idsOf = (flow) => new Map(flow.edges.map((e) => [e.data.edge.ports[0].port, e.id]));
    expect(idsOf(swapped)).toEqual(idsOf(first));
    expect(idsOf(first).get(3306)).toBe("edge-100-200-managed");
    expect(idsOf(first).get(8080)).toBe("edge-100-200");
  });
});

describe("focusEdges 選中機器只看相關連線", () => {
  it("沒選機器時原樣回傳", () => {
    const { edges } = buildFlow(topology);
    expect(focusEdges(edges, null)).toBe(edges);
  });

  it("只留任一端是選中機器的線，其餘藏起來", () => {
    const { edges } = buildFlow(topology);
    const hiddenOf = (id) => focusEdges(edges, id).map((e) => e.hidden);
    /* 101 三條都沾到；102 只有內部互通那條 */
    expect(hiddenOf("101")).toEqual([false, false, false]);
    expect(hiddenOf("102")).toEqual([true, true, false]);
  });

  it("上網線開關藏起來的線，選中它的機器也維持藏著", () => {
    const { edges } = buildFlow(topology, { showInternet: false });
    expect(focusEdges(edges, "101").map((e) => e.hidden)).toEqual([false, true, false]);
  });
});

describe("describePort 依協定區分同一埠號", () => {
  it("沒寫協定時預設 tcp，不加協定後綴", () => {
    expect(describePort({ port: 80 })).toBe("HTTP (80)");
    expect(describePort({ port: 53, external_port: 30053 })).toBe("30053 → 53");
  });

  it("portLabel 與 edgeLabel 讓同號 tcp／udp 並排時看得出差別", () => {
    const ports = [
      { port: 53, protocol: "tcp" },
      { port: 53, protocol: "udp" },
    ];
    expect(portLabel(ports)).toBe("DNS (53), DNS (53)/udp");
    expect(edgeLabel(ports)).toBe("DNS (53), DNS (53)/udp");
  });
});

describe("withPortIndexing 切換後就地更新面板上的那一條", () => {
  const edge = {
    source_vmid: null,
    target_vmid: 150,
    ports: [
      { port: 80, protocol: "tcp", domain: "me.example.com", allow_indexing: false },
      { port: 80, protocol: "udp" },
      { port: 22, protocol: "tcp", external_port: 30022 },
    ],
  };

  it("只改同 port 的 tcp 網址，其他 port 原封不動", () => {
    const next = withPortIndexing(edge, edge.ports[0], true);
    expect(next.ports[0].allow_indexing).toBe(true);
    expect(next.ports[1]).toBe(edge.ports[1]);
    expect(next.ports[2]).toBe(edge.ports[2]);
  });
});
