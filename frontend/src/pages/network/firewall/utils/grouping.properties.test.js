/**
 * grouping 的性質測試（fast-check）：分組、收合、篩選、框內拖曳對任意拓撲都該成立的規則。
 * 範例測試在 grouping.test.js。
 */

import * as fc from "fast-check";
import { describe, expect, it, vi } from "vitest";
import { GATEWAY_KEY, buildFlow } from "./buildFlow";
import {
  GROUP_LAYOUT,
  applyView,
  buildGroups,
  defaultCollapsed,
  filterVmNodes,
  fitGroupFrame,
  groupKeyOf,
  groupKeyOfId,
  groupNodeId,
  isGroupNodeId,
  listGroupKeys,
  placeGroupMembers,
  refitGroup,
  vmidsWithRules,
} from "./grouping";
import { NODE_GAP } from "./nodeSpacing";

const L = GROUP_LAYOUT;

/* 會讓 CSS url(#…) 解析失敗的字元（空白、引號、括號）都不能出現在 id 裡，
   百分號也不能：Chrome 會先把片段百分號解碼再找元素 id，id 裡的 % 會對不上。
   群組 id 編碼後只剩英數字元與底線（冒號來自 "group:" 前綴） */
const MARKER_SAFE = /^[A-Za-z0-9_.~:-]+$/;

/* ── 產生器 ── */

const TRICKY_NAMES = [
  "資二甲",
  "Network Security (A) 'B'",
  "網路 安全",
  "50% \"quoted\"",
  "a/b#c?d",
  "x)y(z*!",
  "%E8%B3%87",
  "tab\tand\nnewline",
];

const classNameArb = fc.oneof(
  fc.constantFrom(...TRICKY_NAMES),
  fc.string({ unit: "binary", minLength: 1, maxLength: 10 }),
);

const KINDS = ["personal", "shared", "teaching_class", "quick_practice", "course", undefined];

/* 拓撲：幾台機器分在少數幾個班級／類型裡（同一個名稱池才組得成群組），邊不重複方向 */
const topologyArb = fc.record({
  vmids: fc.uniqueArray(fc.integer({ min: 100, max: 9999 }), { minLength: 1, maxLength: 12 }),
  classPool: fc.uniqueArray(classNameArb, { minLength: 1, maxLength: 3 }),
}).chain(({ vmids, classPool }) => {
  const vmArb = fc.record({
    classIndex: fc.integer({ min: -1, max: classPool.length - 1 }),
    kind: fc.constantFrom(...KINDS),
    relation: fc.constantFrom("teacher", "student", null),
    status: fc.constantFrom("running", "stopped"),
  });
  const endpoint = fc.constantFrom(null, ...vmids);
  const edgeArb = fc.record({
    source_vmid: endpoint,
    target_vmid: endpoint,
    ports: fc.array(fc.record({ port: fc.integer({ min: 0, max: 65535 }), protocol: fc.constantFrom("tcp", "udp", "icmp") }), { maxLength: 3 }),
  });
  return fc.tuple(
    fc.array(vmArb, { minLength: vmids.length, maxLength: vmids.length }),
    fc.uniqueArray(edgeArb, { maxLength: 16, selector: (e) => `${e.source_vmid}>${e.target_vmid}` }),
  ).map(([specs, edges]) => ({
    nodes: [
      { vmid: null, name: "gateway", node_type: "gateway", position_x: 0, position_y: 0 },
      ...vmids.map((vmid, i) => {
        const spec = specs[i];
        const className = spec.classIndex >= 0 ? classPool[spec.classIndex] : null;
        return {
          vmid,
          name: `vm-${vmid}`,
          node_type: "vm",
          status: spec.status,
          ip_address: `10.0.${Math.floor(vmid / 256)}.${vmid % 256}`,
          machine_kind: className ? "teaching_class" : spec.kind,
          class_relation: className ? spec.relation : null,
          teaching_class_name: className,
          position_x: i * 10,
          position_y: i * 20,
        };
      }),
    ],
    edges: edges.filter((e) => !(e.source_vmid === null && e.target_vmid === null) && e.source_vmid !== e.target_vmid),
  }));
});

/* 字串雜湊：用來從 seed 決定哪些群組收合，同一個 key 每次都得到同一個答案 */
const hash = (text) => [...text].reduce((h, ch) => (h * 31 + ch.codePointAt(0)) >>> 0, 7);

/* 篩選偏向不篩：篩得太兇時畫布多半是空的，收合與合併邊的情境就測不到 */
const rarely = fc.constantFrom(false, false, false, true);
const viewOptionsArb = fc.record({
  grouped: fc.boolean(),
  collapseSeed: fc.nat(),
  query: fc.oneof(
    { weight: 3, arbitrary: fc.constant("") },
    { weight: 2, arbitrary: fc.constantFrom("   ", "vm-1", "VM-", "10.0.", "  vm  ", "zzz-none") },
  ),
  useGroupKey: rarely,
  onlyExposed: rarely,
  showInternet: fc.boolean(),
});

function makeView(topology, opts, extra = {}) {
  const flow = buildFlow(topology, { showLabel: true, showInternet: opts.showInternet });
  const keys = listGroupKeys(topology.nodes);
  const filter = {
    query: opts.query,
    groupKey: opts.useGroupKey ? keys[opts.collapseSeed % keys.length] : "",
    onlyExposed: opts.onlyExposed,
  };
  const onExpandGroup = vi.fn();
  const onToggleGroup = vi.fn();
  const view = applyView(flow, topology.edges, {
    grouped: opts.grouped,
    isCollapsed: (group) => hash(group.key + opts.collapseSeed) % 2 === 0,
    filter,
    onExpandGroup,
    onToggleGroup,
    ...extra,
  });
  return { flow, view, filter, onExpandGroup, onToggleGroup };
}

describe("group node ids", () => {
  // Regression: a41717c7 群組 id 直接接班級名稱，名稱含空白、引號、括號時箭頭 marker 的 url(#…) 失效
  it("encodes any key into marker-safe characters (no %) and decodes back to the same key", async () => {
    await fc.assert(
      fc.property(fc.string({ unit: "binary", maxLength: 40 }), (name) => {
        for (const key of [name, `class:${name}`, `kind:${name}`]) {
          const id = groupNodeId(key);
          expect(id).toMatch(MARKER_SAFE);
          expect(isGroupNodeId(id)).toBe(true);
          expect(groupKeyOfId(id)).toBe(key);
        }
      }),
    );
  });

  it("never mistakes a machine or gateway id for a group id", async () => {
    await fc.assert(
      fc.property(fc.integer({ min: 0, max: 10 ** 9 }), (vmid) => {
        expect(isGroupNodeId(String(vmid))).toBe(false);
        expect(isGroupNodeId(GATEWAY_KEY)).toBe(false);
      }),
    );
  });
});

describe("applyView invariants", () => {
  // Regression: a41717c7 合併邊的 id 由群組 id 組成，也會進 marker 的 url(#…)
  it("only produces marker-safe, unique node and edge ids", async () => {
    await fc.assert(
      fc.property(topologyArb, viewOptionsArb, (topology, opts) => {
        const { view } = makeView(topology, opts);
        for (const item of [...view.nodes, ...view.edges]) expect(item.id).toMatch(MARKER_SAFE);
        expect(new Set(view.nodes.map((n) => n.id)).size).toBe(view.nodes.length);
        expect(new Set(view.edges.map((e) => e.id)).size).toBe(view.edges.length);
      }),
    );
  });

  // Regression: a41717c7 點合併邊展開群組時要還原成原本的群組 key（舊版直接切字串，編碼後就對不上）
  it("expands exactly the collapsed group an aggregate edge belongs to", async () => {
    await fc.assert(
      fc.property(topologyArb, viewOptionsArb, (topology, opts) => {
        const { view, onExpandGroup } = makeView(topology, { ...opts, grouped: true });
        const groupNodes = new Map(view.nodes.filter((n) => n.type === "vmGroup").map((n) => [n.id, n]));
        for (const edge of view.edges.filter((e) => e.data.aggregateCount)) {
          const groupId = isGroupNodeId(edge.source) ? edge.source : edge.target;
          onExpandGroup.mockClear();
          edge.data.onSelect();
          expect(onExpandGroup).toHaveBeenCalledWith(groupNodes.get(groupId).data.groupKey);
        }
      }),
      { numRuns: 300 },
    );
  });

  // Regression: a41717c7 搜尋中群組被強制展開，這時還能切收合，清掉搜尋後才突然收起
  it("forces every group open and disables the toggle while a non-blank search is active", async () => {
    await fc.assert(
      fc.property(topologyArb, viewOptionsArb, (topology, opts) => {
        const { view, onToggleGroup } = makeView(topology, { ...opts, grouped: true });
        const searching = opts.query.trim() !== "";
        for (const node of view.nodes.filter((n) => n.type === "vmGroup")) {
          if (searching) {
            expect(node.data.collapsed).toBe(false);
            expect(node.data.onToggle).toBeUndefined();
          } else {
            expect(node.data.onToggle).toBe(onToggleGroup);
          }
        }
      }),
    );
  });

  it("puts every parent before its children and connects edges only to drawn nodes", async () => {
    await fc.assert(
      fc.property(topologyArb, viewOptionsArb, (topology, opts) => {
        const { view } = makeView(topology, opts);
        const seen = new Map();
        for (const node of view.nodes) {
          if (node.parentId) {
            /* ReactFlow 規定父節點要排在子節點前面 */
            expect(seen.get(node.parentId)?.type).toBe("vmGroup");
            expect(seen.get(node.parentId).data.collapsed).toBe(false);
          }
          seen.set(node.id, node);
        }
        for (const edge of view.edges) {
          expect(seen.has(edge.source)).toBe(true);
          expect(seen.has(edge.target)).toBe(true);
          expect(edge.source).not.toBe(edge.target);
        }
      }),
    );
  });

  it("represents each visible machine exactly once and reports the filtered count", async () => {
    await fc.assert(
      fc.property(topologyArb, viewOptionsArb, (topology, opts) => {
        const { flow, view } = makeView(topology, opts);
        const vmCount = flow.nodes.filter((n) => n.type === "vm").length;
        expect(view.totalVms).toBe(vmCount);
        expect(view.visibleVms).toBeLessThanOrEqual(vmCount);
        const drawnVms = view.nodes.filter((n) => n.type === "vm");
        const collapsed = view.nodes.filter((n) => n.type === "vmGroup" && n.data.collapsed);
        expect(new Set(drawnVms.map((n) => n.id)).size).toBe(drawnVms.length);
        expect(drawnVms.length + collapsed.reduce((sum, g) => sum + g.data.total, 0)).toBe(view.visibleVms);
        /* 篩光了：網際網路節點也收掉 */
        if (vmCount > 0 && view.visibleVms === 0) expect(view.nodes).toEqual([]);
      }),
    );
  });

  it("keeps every rule edge between visible ends, merging only edges that leave a collapsed group", async () => {
    await fc.assert(
      fc.property(topologyArb, viewOptionsArb, (topology, opts) => {
        const { flow, view, filter } = makeView(topology, opts);
        if (view.visibleVms === 0) return;
        const drawn = new Set(view.nodes.map((n) => n.id));
        const vmNodes = flow.nodes.filter((n) => n.type === "vm");
        const vmById = new Map(vmNodes.map((n) => [n.id, n]));
        const visible = new Set(filterVmNodes(vmNodes, topology.edges, filter).map((n) => n.id));
        /* 收合群組裡的機器：通過篩選（visible）但沒畫成節點 */
        const collapsedKeys = new Set(view.nodes.filter((n) => n.type === "vmGroup" && n.data.collapsed)
          .map((n) => n.data.groupKey));
        const hiddenInGroup = (id) => {
          const vm = vmById.get(id);
          return vm && visible.has(id) && !drawn.has(id) && collapsedKeys.has(groupKeyOf(vm.data))
            ? groupKeyOf(vm.data)
            : null;
        };
        const visibleEnd = (id) => id === GATEWAY_KEY || drawn.has(id) || hiddenInGroup(id) !== null;
        const expected = flow.edges.filter((e) => {
          if (!visibleEnd(e.source) || !visibleEnd(e.target)) return false;
          const a = hiddenInGroup(e.source);
          return !(a !== null && a === hiddenInGroup(e.target));
        }).length;
        const actual = view.edges.reduce((sum, e) => sum + (e.data.aggregateCount ?? 1), 0);
        expect(actual).toBe(expected);
      }),
      { numRuns: 300 },
    );
  });

  /* 合併線只有在每一條都是上網線時才跟著上網線開關藏起來；收合群組 → 網際網路的合併線全是上網線 */
  it("hides an aggregate edge exactly when it is a collapsed group's outbound line and the internet toggle is off", async () => {
    await fc.assert(
      fc.property(topologyArb, viewOptionsArb, (topology, opts) => {
        const { view } = makeView(topology, { ...opts, grouped: true });
        for (const edge of view.edges.filter((e) => e.data.aggregateCount)) {
          const outboundLine = isGroupNodeId(edge.source) && edge.target === GATEWAY_KEY;
          expect(edge.hidden).toBe(!opts.showInternet && outboundLine);
        }
      }),
      { numRuns: 300 },
    );
  });

  it("numbers the edges of each node pair 0..count-1 after grouping", async () => {
    await fc.assert(
      fc.property(topologyArb, viewOptionsArb, (topology, opts) => {
        const { view } = makeView(topology, opts);
        const byPair = new Map();
        for (const edge of view.edges) {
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

  it("ungrouped: draws the gateway plus the visible machines and only edges between them, in order", async () => {
    await fc.assert(
      fc.property(topologyArb, viewOptionsArb, (topology, opts) => {
        const { flow, view } = makeView(topology, { ...opts, grouped: false });
        if (view.visibleVms === 0) return;
        const vmNodes = view.nodes.filter((n) => n.type === "vm");
        expect(view.nodes[0].id).toBe(GATEWAY_KEY);
        expect(vmNodes.length).toBe(view.visibleVms);
        const kept = new Set([GATEWAY_KEY, ...vmNodes.map((n) => n.id)]);
        expect(view.edges).toEqual(flow.edges.filter((e) => kept.has(e.source) && kept.has(e.target)));
      }),
    );
  });
});

describe("buildGroups / listGroupKeys / vmidsWithRules", () => {
  it("partitions the machines by group key, in the same order as the filter dropdown", async () => {
    await fc.assert(
      fc.property(topologyArb, (topology) => {
        const vmNodes = buildFlow(topology).nodes.filter((n) => n.type === "vm");
        const groups = buildGroups(vmNodes, topology.edges);
        expect(groups.map((g) => g.key)).toEqual(listGroupKeys(topology.nodes));
        expect(groups.reduce((sum, g) => sum + g.total, 0)).toBe(vmNodes.length);
        /* 班級在前、類型在後 */
        const firstKind = groups.findIndex((g) => g.key.startsWith("kind:"));
        if (firstKind >= 0) expect(groups.slice(firstKind).every((g) => g.key.startsWith("kind:"))).toBe(true);
        for (const group of groups) {
          expect(group.vmNodes.every((n) => groupKeyOf(n.data) === group.key)).toBe(true);
          expect(group.total).toBe(group.vmNodes.length);
          expect(group.running).toBeLessThanOrEqual(group.total);
          expect(group.exposed).toBe(group.vmNodes.reduce((sum, n) => sum + n.data.exposed_count, 0));
        }
      }),
    );
  });

  /* 群組卡的規則數與「只看有規則」是同一套定義（扣掉上網線），兩邊對同一份資料要說一樣的話 */
  it("gives a group a rule count exactly when one of its machines is in vmidsWithRules", async () => {
    await fc.assert(
      fc.property(topologyArb, (topology) => {
        const vmNodes = buildFlow(topology).nodes.filter((n) => n.type === "vm");
        const withRules = vmidsWithRules(topology.edges);
        for (const group of buildGroups(vmNodes, topology.edges)) {
          expect(group.rules > 0).toBe(group.vmNodes.some((n) => withRules.has(n.id)));
        }
      }),
    );
  });

  /* 搜尋比對名稱、IP、vmid，不分大小寫、不管前後空白 */
  it("matches a search regardless of letter case and surrounding spaces", async () => {
    await fc.assert(
      fc.property(
        topologyArb,
        fc.string({ unit: fc.constantFrom(..."vmVM-0123456789.x"), maxLength: 6 }),
        fc.constantFrom("", " ", "\t "),
        (topology, query, pad) => {
          const vmNodes = buildFlow(topology).nodes.filter((n) => n.type === "vm");
          const ids = (q) => filterVmNodes(vmNodes, topology.edges, { query: q }).map((n) => n.id);
          expect(ids(`${pad}${query.toUpperCase()}${pad}`)).toEqual(ids(query.toLowerCase()));
          for (const node of vmNodes) {
            if (node.data.name.toLowerCase().includes(query.toLowerCase())) expect(ids(query)).toContain(node.id);
          }
        },
      ),
    );
  });

  it("never collapses a group that is exposed to the internet, and only collapses above the threshold", async () => {
    await fc.assert(
      fc.property(fc.nat({ max: 50 }), fc.nat({ max: 200 }), (exposed, total) => {
        const collapsed = defaultCollapsed({ exposed }, total);
        if (exposed > 0) expect(collapsed).toBe(false);
        if (collapsed) expect(defaultCollapsed({ exposed }, total + 1)).toBe(true);
      }),
    );
  });
});

/* ── 框內機器的位置 ── */

const posArb = fc.record({ x: fc.integer({ min: -600, max: 1600 }), y: fc.integer({ min: -400, max: 1200 }) });

describe("placeGroupMembers / fitGroupFrame", () => {
  const blockedBy = (slot, p) => (
    slot.x < p.x + L.cardW + NODE_GAP && p.x - NODE_GAP < slot.x + L.cardW
    && slot.y < p.y + L.cardH + NODE_GAP && p.y - NODE_GAP < slot.y + L.cardH
  );

  it("keeps dragged machines where they were put and fills the others into free, distinct grid slots", async () => {
    await fc.assert(
      fc.property(
        fc.integer({ min: 1, max: 14 }).chain((n) => fc.tuple(
          fc.constant(n),
          fc.array(fc.option(posArb, { nil: undefined }), { minLength: n, maxLength: n }),
        )),
        ([n, savedList]) => {
          const vms = Array.from({ length: n }, (_, i) => ({ id: String(100 + i) }));
          const saved = Object.fromEntries(vms.flatMap((vm, i) => (savedList[i] ? [[vm.id, savedList[i]]] : [])));
          const placed = placeGroupMembers(vms, saved);
          expect(placed.size).toBe(n);
          const auto = [];
          for (const vm of vms) {
            const at = placed.get(vm.id);
            if (saved[vm.id]) {
              expect(at).toEqual(saved[vm.id]);
              continue;
            }
            /* 補位的格子：在格線上、不壓到拖過的機器 */
            expect((at.x - L.padX) % L.cellW).toBe(0);
            expect((at.y - L.header) % L.cellH).toBe(0);
            for (const p of Object.values(saved)) expect(blockedBy(at, p)).toBe(false);
            auto.push(`${at.x},${at.y}`);
          }
          expect(new Set(auto).size).toBe(auto.length);
          /* 都沒拖過＝原本的格狀排列 */
          if (Object.keys(saved).length === 0) {
            vms.forEach((vm, i) => expect(placed.get(vm.id)).toEqual({
              x: L.padX + (i % L.cols) * L.cellW,
              y: L.header + Math.floor(i / L.cols) * L.cellH,
            }));
          }
        },
      ),
    );
  });

  it("wraps the frame around every member card and moves with them (translation)", async () => {
    await fc.assert(
      fc.property(
        fc.array(posArb, { minLength: 1, maxLength: 10 }),
        fc.integer({ min: -500, max: 500 }),
        fc.integer({ min: -500, max: 500 }),
        (positions, dx, dy) => {
          const frame = fitGroupFrame(positions);
          const local = positions.map((p) => ({ x: p.x - frame.shift.x, y: p.y - frame.shift.y }));
          expect(Math.min(...local.map((p) => p.x))).toBe(L.padX);
          expect(Math.min(...local.map((p) => p.y))).toBe(L.header);
          for (const p of local) {
            expect(p.x + L.cardW).toBeLessThanOrEqual(frame.width);
            expect(p.y + L.cardH).toBeLessThanOrEqual(frame.height);
          }
          expect(frame.width).toBeGreaterThanOrEqual(L.padX * 2 + L.cellW);
          const moved = fitGroupFrame(positions.map((p) => ({ x: p.x + dx, y: p.y + dy })));
          expect(moved).toEqual({
            shift: { x: frame.shift.x + dx, y: frame.shift.y + dy },
            width: frame.width,
            height: frame.height,
          });
        },
      ),
    );
  });
});

/* ── 存下來的位置 → 畫布 → 拖曳 → 存檔 → 再畫 ── */

/* 一個至少兩台的班級（才會畫框），所有成員與框都有存下來的位置；部分成員有入站邊（可用「只看對外開放」篩掉其他人） */
const framedGroupArb = fc.integer({ min: 2, max: 7 }).chain((n) => fc.record({
  n: fc.constant(n),
  className: classNameArb,
  exposed: fc.array(fc.boolean(), { minLength: n, maxLength: n }),
  groupPos: posArb,
  memberPos: fc.uniqueArray(posArb, { minLength: n, maxLength: n, selector: (p) => `${p.x},${p.y}` }),
  filtered: fc.boolean(),
  dragIndex: fc.nat({ max: n - 1 }),
  dragTo: posArb,
}));

function framedSetup({ n, className, exposed, groupPos, memberPos }) {
  const vmids = Array.from({ length: n }, (_, i) => 500 + i);
  const topology = {
    nodes: [
      { vmid: null, name: "gateway", node_type: "gateway" },
      ...vmids.map((vmid) => ({
        vmid,
        name: `vm-${vmid}`,
        node_type: "vm",
        status: "running",
        machine_kind: "teaching_class",
        class_relation: "teacher",
        teaching_class_name: className,
      })),
    ],
    edges: vmids.flatMap((vmid, i) => (exposed[i] ? [{ source_vmid: null, target_vmid: vmid, ports: [{ port: 80, protocol: "tcp" }] }] : [])),
  };
  const key = `class:${className}`;
  const layout = {
    groups: { [key]: { ...groupPos } },
    gateway: null,
    members: { [key]: Object.fromEntries(vmids.map((vmid, i) => [String(vmid), { ...memberPos[i] }])) },
  };
  return { topology, key, vmids, layout };
}

const absoluteOf = (view, id) => {
  const node = view.nodes.find((n) => n.id === id);
  if (!node) return null;
  const parent = node.parentId ? view.nodes.find((n) => n.id === node.parentId) : null;
  return parent
    ? { x: parent.position.x + node.position.x, y: parent.position.y + node.position.y }
    : node.position;
};

describe("saved layout round trip", () => {
  /* 框的位置存的是「拖過的框」，機器存的是相對於框的位置；畫出來時框與機器各自加減同一個位移，
     所以畫布上的絕對位置一定是兩者相加，跟篩掉了誰無關 */
  it("draws each framed machine at saved frame + saved member position, whatever is filtered", async () => {
    await fc.assert(
      fc.property(framedGroupArb, (spec) => {
        const { topology, key, vmids, layout } = framedSetup(spec);
        const onlyExposed = spec.filtered && spec.exposed.some(Boolean);
        const view = applyView(buildFlow(topology), topology.edges, {
          grouped: true, filter: { onlyExposed }, positions: layout,
        });
        for (const vmid of vmids) {
          const at = absoluteOf(view, String(vmid));
          if (!at) continue;
          const saved = layout.members[key][String(vmid)];
          expect(at).toEqual({ x: layout.groups[key].x + saved.x, y: layout.groups[key].y + saved.y });
        }
      }),
    );
  });

  /* 頁面 onNodeDragStop 的存檔流程：refitGroup → 框存 position、看得到的機器存 members、
     篩掉的機器存的位置減掉 savedOffset。存完再畫，每一台都要留在原地（拖的那台在放開的地方） */
  it("keeps every machine in place after dropping one inside a frame, saving and redrawing", async () => {
    await fc.assert(
      fc.property(framedGroupArb, (spec) => {
        const { topology, key, vmids, layout } = framedSetup(spec);
        const onlyExposed = spec.filtered && spec.exposed.some(Boolean);
        const flow = buildFlow(topology);
        const options = { grouped: true, filter: { onlyExposed } };
        const before = applyView(flow, topology.edges, { ...options, positions: layout });
        const frameId = groupNodeId(key);
        const children = before.nodes.filter((n) => n.parentId === frameId);
        const dragged = children[spec.dragIndex % children.length];
        const settled = before.nodes.map((n) => (n.id === dragged.id ? { ...n, position: { ...spec.dragTo } } : n));

        /* 存檔前每一台在畫布上的絕對位置 */
        const expected = new Map(vmids.map((vmid) => {
          const id = String(vmid);
          const node = settled.find((n) => n.id === id);
          const frame = settled.find((n) => n.id === frameId);
          const saved = layout.members[key][id];
          return [id, node
            ? { x: frame.position.x + node.position.x, y: frame.position.y + node.position.y }
            : { x: layout.groups[key].x + saved.x, y: layout.groups[key].y + saved.y }];
        }));

        const refit = refitGroup(settled, frameId);
        const next = {
          groups: { [key]: refit.position },
          gateway: null,
          members: {
            [key]: {
              ...Object.fromEntries(Object.entries(layout.members[key]).map(([id, p]) => (
                [id, { x: p.x - refit.savedOffset.x, y: p.y - refit.savedOffset.y }]
              ))),
              ...Object.fromEntries(refit.members),
            },
          },
        };

        const sameFilter = applyView(flow, topology.edges, { ...options, positions: next });
        const unfiltered = applyView(flow, topology.edges, { grouped: true, positions: next });
        for (const vmid of vmids) {
          const id = String(vmid);
          const drawn = absoluteOf(sameFilter, id);
          if (drawn) expect(drawn).toEqual(expected.get(id));
          expect(absoluteOf(unfiltered, id)).toEqual(expected.get(id));
        }
        /* 放開後的框剛好貼著框內機器：再貼合一次什麼都不變 */
        const again = refitGroup(sameFilter.nodes, frameId);
        const frame = sameFilter.nodes.find((n) => n.id === frameId);
        expect(again.position).toEqual(frame.position);
        expect({ width: again.width, height: again.height }).toEqual(frame.style);
      }),
    );
  });

  /* 實際拖曳的座標是小數（框本身拖過後存的也是小數），refitGroup 會四捨五入：最多差 1px，不會越存越偏 */
  it("moves a machine by at most one pixel of rounding when positions are fractional", async () => {
    const frac = fc.double({ min: -500, max: 1500, noNaN: true, noDefaultInfinity: true });
    await fc.assert(
      fc.property(framedGroupArb, fc.record({ x: frac, y: frac }), fc.record({ x: frac, y: frac }), (spec, groupPos, dragTo) => {
        const { topology, key, vmids, layout } = framedSetup({ ...spec, groupPos });
        const flow = buildFlow(topology);
        const before = applyView(flow, topology.edges, { grouped: true, positions: layout });
        const frameId = groupNodeId(key);
        const children = before.nodes.filter((n) => n.parentId === frameId);
        const dragged = children[spec.dragIndex % children.length];
        const settled = before.nodes.map((n) => (n.id === dragged.id ? { ...n, position: dragTo } : n));
        const frame = settled.find((n) => n.id === frameId);
        const refit = refitGroup(settled, frameId);
        const next = { groups: { [key]: refit.position }, gateway: null, members: { [key]: Object.fromEntries(refit.members) } };
        const after = applyView(flow, topology.edges, { grouped: true, positions: next });
        for (const vmid of vmids) {
          const id = String(vmid);
          const node = settled.find((n) => n.id === id);
          const was = { x: frame.position.x + node.position.x, y: frame.position.y + node.position.y };
          const now = absoluteOf(after, id);
          expect(Math.abs(now.x - was.x)).toBeLessThanOrEqual(1);
          expect(Math.abs(now.y - was.y)).toBeLessThanOrEqual(1);
          /* 再畫一次、再存一次，不會繼續偏移 */
          const again = refitGroup(after.nodes, frameId);
          expect(again.position).toEqual(after.nodes.find((n) => n.id === frameId).position);
        }
      }),
    );
  });
});
