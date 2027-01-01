/**
 * buildFlow 的性質測試（fast-check）：對任意拓撲都該成立的規則。
 * 範例測試在 buildFlow.test.js；這裡只放「對所有輸入」的版本。
 */

import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  GATEWAY_KEY,
  buildFlow,
  describePort,
  edgeLabel,
  focusEdges,
  isOutboundEdge,
  pickHandles,
  portLabel,
  portMode,
  PORT_MODE,
  routeEdges,
  withPortIndexing,
} from "./buildFlow";

/* ── 產生器 ── */

const PROTOCOLS = ["tcp", "udp", "icmp", "icmpv6", "esp"];

const portArb = fc.record(
  {
    port: fc.integer({ min: 0, max: 65535 }),
    protocol: fc.constantFrom(...PROTOCOLS),
    external_port: fc.option(fc.integer({ min: 1, max: 65535 }), { nil: undefined }),
    domain: fc.option(fc.constantFrom("lab.example.edu", "n8n.example.com", ""), { nil: undefined }),
  },
  { requiredKeys: ["port", "protocol"] },
);

const portsArb = fc.array(portArb, { maxLength: 5 });

/* 一份拓撲：網關＋幾台不重複 vmid 的機器，邊的兩端從 null（網際網路）與這些 vmid 裡挑，
   不收兩端都是網際網路或自己連自己的（後端不會給） */
function topologyArb({ uniquePairs = false, maxEdges = 14 } = {}) {
  return fc.uniqueArray(fc.integer({ min: 100, max: 99999 }), { maxLength: 7 }).chain((vmids) => {
    const endpoint = fc.constantFrom(null, ...vmids);
    const edge = fc.record({ source_vmid: endpoint, target_vmid: endpoint, ports: portsArb });
    const edges = uniquePairs
      ? fc.uniqueArray(edge, {
        maxLength: maxEdges,
        selector: (e) => `${e.source_vmid}>${e.target_vmid}`,
      })
      : fc.array(edge, { maxLength: maxEdges });
    const position = fc.record({
      position_x: fc.integer({ min: -2000, max: 2000 }),
      position_y: fc.integer({ min: -2000, max: 2000 }),
    });
    return fc.tuple(
      fc.array(position, { minLength: vmids.length + 1, maxLength: vmids.length + 1 }),
      edges,
    ).map(([positions, rawEdges]) => ({
      nodes: [
        { node_type: "gateway", vmid: null, name: "Internet", ...positions[0] },
        ...vmids.map((vmid, i) => ({ node_type: "vm", vmid, name: `vm-${vmid}`, ...positions[i + 1] })),
      ],
      edges: rawEdges.filter((e) => !(e.source_vmid === null && e.target_vmid === null)
        && e.source_vmid !== e.target_vmid),
    }));
  });
}

const keyOf = (vmid) => (vmid === null ? GATEWAY_KEY : String(vmid));

describe("isOutboundEdge / showInternet", () => {
  // Regression: afe6d3ce 任一端接網際網路的線都被當成上網線，入站的「對外開放」也跟著被藏掉
  it("hides exactly the machine-to-internet edges and never an inbound (exposure) edge", async () => {
    await fc.assert(
      fc.property(topologyArb(), (topology) => {
        const hidden = buildFlow(topology, { showInternet: false });
        const shown = buildFlow(topology, { showInternet: true });
        hidden.edges.forEach((edge, i) => {
          const raw = topology.edges[i];
          /* 網際網路 → 機器是暴露面，一律照畫 */
          if (raw.source_vmid === null) expect(edge.hidden).toBe(false);
          /* 機器 → 機器也照畫 */
          if (raw.source_vmid !== null && raw.target_vmid !== null) expect(edge.hidden).toBe(false);
          /* 機器 → 網際網路才藏 */
          if (raw.source_vmid !== null && raw.target_vmid === null) expect(edge.hidden).toBe(true);
        });
        expect(shown.edges.every((edge) => edge.hidden === false)).toBe(true);
        /* 開關只改 hidden：id 與原始資料不變，開回來選取狀態才接得上 */
        expect(hidden.edges.map((e) => e.id)).toEqual(shown.edges.map((e) => e.id));
        expect(hidden.edges.map((e) => e.data.edge)).toEqual(shown.edges.map((e) => e.data.edge));
      }),
    );
  });

  // Regression: afe6d3ce 欄位缺漏時不可誤判成上網線
  it("never treats an edge with a missing or null source, or a non-null target, as outbound", async () => {
    const vmidish = fc.oneof(fc.constant(null), fc.constant(undefined), fc.integer(), fc.string());
    await fc.assert(
      fc.property(
        fc.option(fc.record({ source_vmid: vmidish, target_vmid: vmidish }, { requiredKeys: [] }), { nil: undefined }),
        (edge) => {
          const outbound = isOutboundEdge(edge);
          expect(typeof outbound).toBe("boolean");
          if (edge?.source_vmid === null || edge?.source_vmid === undefined) expect(outbound).toBe(false);
          if (edge?.target_vmid !== null) expect(outbound).toBe(false);
        },
      ),
    );
  });
});

describe("parallel lanes", () => {
  // Regression: fb12193a 同一對節點之間的入站與出站共用同一組 handle、路徑完全重合，看起來只有一條
  it("numbers every edge between the same unordered pair 0..count-1 with laneCount = count", async () => {
    await fc.assert(
      fc.property(topologyArb(), (topology) => {
        const { edges } = buildFlow(topology);
        const byPair = new Map();
        for (const edge of edges) {
          const pair = [edge.source, edge.target].sort().join("|");
          if (!byPair.has(pair)) byPair.set(pair, []);
          byPair.get(pair).push(edge.data);
        }
        for (const lanes of byPair.values()) {
          expect(lanes.every((d) => d.laneCount === lanes.length)).toBe(true);
          expect(lanes.map((d) => d.laneIndex).sort((a, b) => a - b)).toEqual([...lanes.keys()]);
        }
      }),
    );
  });

  // Regression: fb12193a 一台機器同時有入站與出站時兩條邊要分到不同側
  it("puts the inbound and outbound edges of the same machine on different lanes", async () => {
    await fc.assert(
      fc.property(fc.integer({ min: 1, max: 99999 }), portsArb, portsArb, fc.boolean(), (vmid, a, b, inboundFirst) => {
        const inbound = { source_vmid: null, target_vmid: vmid, ports: a };
        const outbound = { source_vmid: vmid, target_vmid: null, ports: b };
        const { edges } = buildFlow({
          nodes: [{ node_type: "gateway", vmid: null }, { node_type: "vm", vmid }],
          edges: inboundFirst ? [inbound, outbound] : [outbound, inbound],
        });
        expect(edges[0].data.laneIndex).not.toBe(edges[1].data.laneIndex);
        expect(edges.map((e) => e.data.laneCount)).toEqual([2, 2]);
      }),
    );
  });
});

describe("edge ids", () => {
  // Regression: 3c4c25ac 邊 id 原本含陣列索引，前面的連線增刪後其他連線的 id 跟著位移、開著的連線面板被關掉
  it("keeps the id of every remaining edge when other connections are removed", async () => {
    await fc.assert(
      fc.property(
        topologyArb({ uniquePairs: true }).chain((topology) => fc.tuple(
          fc.constant(topology),
          fc.array(fc.boolean(), { minLength: topology.edges.length, maxLength: topology.edges.length }),
        )),
        ([topology, keep]) => {
          const before = buildFlow(topology).edges;
          const remaining = topology.edges.filter((_, i) => keep[i]);
          const after = buildFlow({ ...topology, edges: remaining }).edges;
          const expected = before.filter((_, i) => keep[i]).map((e) => e.id);
          expect(after.map((e) => e.id)).toEqual(expected);
        },
      ),
    );
  });

  // Regression: 3c4c25ac 同一組來源→目標重複出現時 id 仍要唯一（React key 與 marker id 都靠它）
  it("produces unique ids even when the same source/target pair repeats", async () => {
    await fc.assert(
      fc.property(topologyArb({ maxEdges: 20 }), (topology) => {
        const { edges } = buildFlow(topology);
        expect(new Set(edges.map((e) => e.id)).size).toBe(edges.length);
        edges.forEach((edge, i) => {
          expect(edge.source).toBe(keyOf(topology.edges[i].source_vmid));
          expect(edge.target).toBe(keyOf(topology.edges[i].target_vmid));
        });
      }),
    );
  });
});

describe("exposure count", () => {
  it("counts only internet-to-machine edges, regardless of outbound/peer edges and the internet toggle", async () => {
    await fc.assert(
      fc.property(topologyArb(), fc.boolean(), (topology, showInternet) => {
        const full = buildFlow(topology, { showInternet });
        const inboundOnly = buildFlow({
          ...topology,
          edges: topology.edges.filter((e) => e.source_vmid === null),
        });
        expect(full.nodes.map((n) => n.data.exposed_count))
          .toEqual(inboundOnly.nodes.map((n) => n.data.exposed_count));
        for (const node of full.nodes) {
          const hasInbound = topology.edges.some((e) => e.source_vmid === null && e.target_vmid === node.data.vmid);
          /* 無埠協定的邊沒有 ports，仍算一條暴露面 */
          expect(node.data.exposed_count > 0).toBe(node.type === "vm" && hasInbound);
        }
      }),
    );
  });
});

describe("pickHandles / routeEdges", () => {
  const nodeArb = fc.record({
    type: fc.constantFrom("vm", "gateway", "vmGroup"),
    position: fc.record({ x: fc.integer({ min: -3000, max: 3000 }), y: fc.integer({ min: -3000, max: 3000 }) }),
    style: fc.record({ width: fc.integer({ min: 100, max: 900 }), height: fc.integer({ min: 60, max: 600 }) }),
  });
  const center = (n) => {
    const size = { vm: [180, 60], gateway: [90, 90] }[n.type] ?? [n.style.width, n.style.height];
    return { x: n.position.x + size[0] / 2, y: n.position.y + size[1] / 2 };
  };
  const side = (handle) => handle.split("-")[1];
  const OPPOSITE = { left: "right", right: "left", top: "bottom", bottom: "top" };

  it("leaves from the side facing the other node and mirrors when the ends are swapped", async () => {
    await fc.assert(
      fc.property(nodeArb, nodeArb, (a, b) => {
        const ca = center(a);
        const cb = center(b);
        fc.pre(ca.x !== cb.x || ca.y !== cb.y);
        const [s, t] = pickHandles(a, b);
        const [s2, t2] = pickHandles(b, a);
        expect(side(t)).toBe(OPPOSITE[side(s)]);
        /* 反過來拉，出口與入口剛好對調 */
        expect(side(s2)).toBe(side(t));
        expect(side(t2)).toBe(side(s));
        /* 出口朝向對方 */
        const facing = { right: cb.x >= ca.x, left: cb.x <= ca.x, bottom: cb.y >= ca.y, top: cb.y <= ca.y };
        expect(facing[side(s)]).toBe(true);
      }),
    );
  });

  /* 群組框裡的機器 position 是相對於框的：換成畫布座標後再選側邊，結果要跟直接給絕對座標一樣 */
  it("routes a child node by its canvas position, the same as an equivalent top-level node", async () => {
    await fc.assert(
      fc.property(nodeArb, nodeArb, nodeArb, (parentSpec, childSpec, otherSpec) => {
        const parent = { ...parentSpec, id: "group:p", type: "vmGroup" };
        const child = { ...childSpec, id: "101", type: "vm", parentId: "group:p" };
        const other = { ...otherSpec, id: "202" };
        const absolute = {
          ...child,
          parentId: undefined,
          position: { x: parent.position.x + child.position.x, y: parent.position.y + child.position.y },
        };
        const edges = [{ id: "e1", source: "101", target: "202" }, { id: "e2", source: "202", target: "101" }];
        const viaParent = routeEdges(edges, [parent, child, other]);
        const flat = routeEdges(edges, [absolute, other]);
        expect(viaParent.map((e) => [e.sourceHandle, e.targetHandle]))
          .toEqual(flat.map((e) => [e.sourceHandle, e.targetHandle]));
      }),
    );
  });

  it("is idempotent and returns the same edge objects when nothing changes", async () => {
    await fc.assert(
      fc.property(topologyArb(), (topology) => {
        const { nodes, edges } = buildFlow(topology);
        const once = routeEdges(edges, nodes);
        const twice = routeEdges(once, nodes);
        twice.forEach((edge, i) => expect(edge).toBe(once[i]));
      }),
    );
  });
});

describe("focusEdges", () => {
  it("never unhides an edge, keeps edges touching the node as-is and is idempotent", async () => {
    await fc.assert(
      fc.property(
        topologyArb(),
        fc.boolean(),
        fc.option(fc.oneof(fc.constant(GATEWAY_KEY), fc.integer({ min: 100, max: 99999 }).map(String)), { nil: null }),
        (topology, showInternet, nodeId) => {
          const { edges } = buildFlow(topology, { showInternet });
          const focused = focusEdges(edges, nodeId);
          focused.forEach((edge, i) => {
            if (edges[i].hidden) expect(edge.hidden).toBe(true);
            if (!nodeId || edges[i].source === nodeId || edges[i].target === nodeId) expect(edge).toBe(edges[i]);
            else expect(edge.hidden).toBe(true);
          });
          expect(focusEdges(focused, nodeId)).toEqual(focused);
        },
      ),
    );
  });
});

describe("labels", () => {
  it("edgeLabel agrees with portLabel when nothing is cut, and the +N suffix counts the rest", async () => {
    await fc.assert(
      fc.property(portsArb, fc.integer({ min: 1, max: 6 }), (ports, maxItems) => {
        const label = edgeLabel(ports, maxItems);
        if (ports.length <= maxItems) {
          expect(label).toBe(portLabel(ports));
        } else {
          expect(label).toBe(`${portLabel(ports.slice(0, maxItems))} +${ports.length - maxItems}`);
        }
      }),
    );
  });

  it("describePort never throws and agrees with portMode on what kind of publish it is", async () => {
    await fc.assert(
      fc.property(
        fc.option(portArb, { nil: undefined }),
        (port) => {
          const text = describePort(port);
          expect(typeof text).toBe("string");
          if (!port) return;
          const mode = portMode(port);
          /* 網址模式一律顯示網域；port 轉發顯示「對外 → 內部」；僅防火牆不會有箭頭 */
          if (mode === PORT_MODE.DOMAIN) expect(text).toBe(port.domain);
          if (mode === PORT_MODE.FORWARD && port.port) {
            const proto = port.protocol ?? "tcp";
            const suffix = proto.toLowerCase() === "tcp" ? "" : `/${proto}`;
            expect(text).toBe(`${port.external_port} → ${port.port}${suffix}`);
          }
          if (mode === PORT_MODE.FIREWALL) expect(text).not.toContain("→");
        },
      ),
    );
  });
});

describe("withPortIndexing", () => {
  it("only flips the tcp domain entries of the chosen port, never mutates its input and is idempotent", async () => {
    await fc.assert(
      fc.property(portsArb, portArb, fc.boolean(), (ports, target, allow) => {
        const edge = { source_vmid: null, target_vmid: 101, ports };
        const snapshot = structuredClone(edge);
        const next = withPortIndexing(edge, target, allow);
        expect(edge).toEqual(snapshot);
        expect(next.ports).toHaveLength(ports.length);
        next.ports.forEach((port, i) => {
          const hit = ports[i].port === target.port && ports[i].protocol === "tcp" && ports[i].domain;
          if (hit) expect(port).toEqual({ ...ports[i], allow_indexing: allow });
          else expect(port).toBe(ports[i]);
        });
        expect(withPortIndexing(next, target, allow)).toEqual(next);
      }),
    );
  });
});
