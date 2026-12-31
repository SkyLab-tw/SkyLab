/**
 * grouping.test.js
 * 拓撲分組、收合、篩選：
 *   - 班級機依班級、其他依機器類型分組，摘要（台數／開機／對外開放）正確
 *   - 收合後群組內往外的線併成一條、記條數；群組內部的線不畫
 *   - 搜尋時命中所在的群組強制展開；篩選回報看得到幾台
 *   - 不分組時只拿掉被篩掉的機器與它們的線
 */

import { describe, expect, test, vi } from "vitest";
import { GATEWAY_KEY, buildFlow } from "./buildFlow";
import {
  applyGroupRefits,
  applyView,
  buildGroups,
  defaultCollapsed,
  filterVmNodes,
  groupKeyOf,
  groupKeyOfId,
  groupLabelOf,
  groupNodeId,
  listGroupKeys,
  placeGroupMembers,
  refitGroup,
  vmidsWithRules,
  COLLAPSE_THRESHOLD,
} from "./grouping";

const vm = (vmid, extra = {}) => ({
  vmid,
  name: `vm-${vmid}`,
  node_type: "vm",
  status: "running",
  ip_address: `10.0.0.${vmid}`,
  machine_kind: "personal",
  ...extra,
});

const TOPOLOGY = {
  nodes: [
    { vmid: null, name: "gateway", node_type: "gateway" },
    vm(101, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: "資二甲" }),
    vm(102, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: "資二甲", status: "stopped" }),
    vm(103, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: "資二甲" }),
    vm(201),
    vm(202),
  ],
  edges: [
    { source_vmid: null, target_vmid: 101, ports: [{ port: 80, protocol: "tcp" }] }, // 對外開放
    { source_vmid: 102, target_vmid: null, ports: [] }, // 上網線
    { source_vmid: 103, target_vmid: null, ports: [] }, // 上網線
    { source_vmid: 101, target_vmid: 102, ports: [{ port: 22, protocol: "tcp" }] }, // 同班內部
    { source_vmid: 201, target_vmid: 101, ports: [{ port: 5432, protocol: "tcp" }] }, // 跨群組
  ],
};

const flow = () => buildFlow(TOPOLOGY, { showLabel: true, showInternet: true });
const CLASS_KEY = "class:資二甲";
const PERSONAL_KEY = "kind:personal";

describe("分組", () => {
  test("班級機依班級，其他依機器類型", () => {
    expect(groupKeyOf(TOPOLOGY.nodes[1])).toBe(CLASS_KEY);
    expect(groupKeyOf(TOPOLOGY.nodes[4])).toBe(PERSONAL_KEY);
    expect(listGroupKeys(TOPOLOGY.nodes)).toEqual([CLASS_KEY, PERSONAL_KEY]);
  });

  test("摘要：台數、開機數、對外開放數", () => {
    const groups = buildGroups(flow().nodes.filter((n) => n.type === "vm"));
    const cls = groups.find((g) => g.key === CLASS_KEY);
    expect(cls).toMatchObject({ total: 3, running: 2, exposed: 1 });
  });

  test("有規則＝扣掉上網線後還有連線", () => {
    expect([...vmidsWithRules(TOPOLOGY.edges)].sort()).toEqual(["101", "102", "201"]);
  });

  test("預設收合：機器多且沒有對外開放才收", () => {
    expect(defaultCollapsed({ exposed: 0 }, COLLAPSE_THRESHOLD + 1)).toBe(true);
    expect(defaultCollapsed({ exposed: 2 }, COLLAPSE_THRESHOLD + 1)).toBe(false);
    expect(defaultCollapsed({ exposed: 0 }, COLLAPSE_THRESHOLD)).toBe(false);
  });
});

describe("班級分組以 id 為準", () => {
  const sameName = (vmid, id, code, term) => vm(vmid, {
    machine_kind: "teaching_class",
    class_relation: "teacher",
    teaching_class_name: "網路安全",
    teaching_class_id: id,
    teaching_class_code: code,
    teaching_class_term: term,
  });

  test("同名不同班級分到不同群組，標籤附上代碼與學期消歧", () => {
    const nodes = [
      sameName(501, "class-a", "SEC101", "113-1"),
      sameName(502, "class-a", "SEC101", "113-1"),
      sameName(601, "class-b", "SEC202", "114-1"),
    ];
    const keys = nodes.map((node) => groupKeyOf(node));
    expect(keys[0]).toBe(keys[1]);
    expect(keys[0]).not.toBe(keys[2]);
    expect(listGroupKeys(nodes)).toHaveLength(2);
    expect(groupLabelOf(keys[0]).name).toBe("網路安全 (SEC101 · 113-1)");
    expect(groupLabelOf(keys[2]).name).toBe("網路安全 (SEC202 · 114-1)");
    /* 群組 id 還原出來的 key 仍要能分得出兩班 */
    expect(groupKeyOfId(groupNodeId(keys[0]))).toBe(keys[0]);
    expect(groupKeyOfId(groupNodeId(keys[2]))).toBe(keys[2]);
  });

  test("篩選只留指定 id 的那一班", () => {
    const keyA = groupKeyOf(sameName(501, "class-a", "SEC101", "113-1"));
    const keyB = groupKeyOf(sameName(601, "class-b", "SEC202", "114-1"));
    const flowNodes = [
      { id: "501", data: sameName(501, "class-a", "SEC101", "113-1") },
      { id: "601", data: sameName(601, "class-b", "SEC202", "114-1") },
    ];
    expect(filterVmNodes(flowNodes, [], { groupKey: keyA }).map((n) => n.id)).toEqual(["501"]);
    expect(filterVmNodes(flowNodes, [], { groupKey: keyB }).map((n) => n.id)).toEqual(["601"]);
  });

  test("沒有 id 時退回用名稱（舊資料）", () => {
    expect(groupKeyOf(vm(101, { teaching_class_name: "資二甲" }))).toBe("class:資二甲");
    expect(groupLabelOf("class:資二甲").name).toBe("資二甲");
  });
});

describe("applyView 分組模式", () => {
  test("展開：群組框在子節點前面，子節點掛在群組底下", () => {
    const view = applyView(flow(), TOPOLOGY.edges, { grouped: true });
    const groupIndex = view.nodes.findIndex((n) => n.id === groupNodeId(CLASS_KEY));
    const childIndex = view.nodes.findIndex((n) => n.id === "101");
    expect(groupIndex).toBeGreaterThanOrEqual(0);
    expect(childIndex).toBeGreaterThan(groupIndex);
    /* 框內機器可拖、可拖出框外（框跟著長大），不再鎖在格子裡 */
    expect(view.nodes[childIndex]).toMatchObject({ parentId: groupNodeId(CLASS_KEY), expandParent: true });
    expect(view.nodes[childIndex].draggable).not.toBe(false);
    expect(view.nodes[childIndex].extent).toBeUndefined();
    expect(view.nodes.some((n) => n.id === GATEWAY_KEY)).toBe(true);
  });

  test("收合：往外的線改接群組並記條數，群組內部的線不畫", () => {
    const onExpandGroup = vi.fn();
    const view = applyView(flow(), TOPOLOGY.edges, {
      grouped: true,
      isCollapsed: (g) => g.key === CLASS_KEY,
      onExpandGroup,
    });
    const groupId = groupNodeId(CLASS_KEY);
    expect(view.nodes.some((n) => n.id === "101")).toBe(false);
    /* 102、103 → 網際網路的兩條上網線併成一條 */
    const outbound = view.edges.find((e) => e.source === groupId && e.target === GATEWAY_KEY);
    expect(outbound.data.aggregateCount).toBe(2);
    /* 101 → 102 是同一個群組內部，不畫 */
    expect(view.edges.some((e) => e.source === groupId && e.target === groupId)).toBe(false);
    /* 跨群組的 201 → 101 改接到群組 */
    expect(view.edges.some((e) => e.source === "201" && e.target === groupId)).toBe(true);
    /* 摘要卡的規則數：對外開放→101、101→102、201→101 共三條（上網線不算） */
    expect(view.nodes.find((n) => n.id === groupId).data.rules).toBe(3);
    /* 點合併線＝展開群組 */
    outbound.data.onSelect();
    expect(onExpandGroup).toHaveBeenCalledWith(CLASS_KEY);
  });

  test("搜尋時命中所在的群組強制展開", () => {
    const view = applyView(flow(), TOPOLOGY.edges, {
      grouped: true,
      isCollapsed: () => true,
      filter: { query: "vm-102" },
    });
    expect(view.visibleVms).toBe(1);
    expect(view.nodes.some((n) => n.id === "102")).toBe(true);
    expect(view.nodes.find((n) => n.id === groupNodeId(CLASS_KEY)).data.collapsed).toBe(false);
  });

  test("只有一台的群組不畫框，那台直接排在堆疊裡；篩選後只剩一台的仍保留框", () => {
    const topology = {
      ...TOPOLOGY,
      nodes: [...TOPOLOGY.nodes, vm(301, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: "獨班" })],
    };
    const view = applyView(buildFlow(topology, { showLabel: true, showInternet: true }), topology.edges, {
      grouped: true,
      isCollapsed: () => true,
    });
    expect(view.nodes.some((n) => n.id === groupNodeId("class:獨班"))).toBe(false);
    expect(view.nodes.find((n) => n.id === "301").draggable).not.toBe(false);
    expect(view.nodes.find((n) => n.id === "301").parentId).toBeUndefined();
    /* 拖過的單機照存的位置放（存在 groups：那台就是這個群組） */
    const moved = applyView(buildFlow(topology, { showLabel: true, showInternet: true }), topology.edges, {
      grouped: true,
      isCollapsed: () => true,
      positions: { groups: { "class:獨班": { x: 700, y: 30 } } },
    });
    expect(moved.nodes.find((n) => n.id === "301").position).toEqual({ x: 700, y: 30 });
    /* 資二甲有三台，搜尋只命中一台：框還在，才看得出它是哪一班的 */
    const searched = applyView(flow(), TOPOLOGY.edges, { grouped: true, filter: { query: "vm-102" } });
    expect(searched.nodes.some((n) => n.id === groupNodeId(CLASS_KEY))).toBe(true);
  });

  test("拖曳過的群組位置優先於自動排列", () => {
    const view = applyView(flow(), TOPOLOGY.edges, {
      grouped: true,
      positions: { groups: { [PERSONAL_KEY]: { x: 999, y: 888 } } },
    });
    expect(view.nodes.find((n) => n.id === groupNodeId(PERSONAL_KEY)).position).toEqual({ x: 999, y: 888 });
  });
});

describe("群組框內的機器拖曳", () => {
  const frameOf = (view) => view.nodes.find((n) => n.id === groupNodeId(CLASS_KEY));
  const at = (view, id) => view.nodes.find((n) => n.id === id).position;
  const grouped = (positions) => applyView(flow(), TOPOLOGY.edges, { grouped: true, positions });

  test("沒拖過：框內格狀排列，框的大小跟原本一樣", () => {
    const view = grouped({});
    expect([at(view, "101"), at(view, "102"), at(view, "103")]).toEqual([
      { x: 16, y: 58 }, { x: 226, y: 58 }, { x: 436, y: 58 },
    ]);
    expect(frameOf(view).style).toEqual({ width: 662, height: 162 });
  });

  test("拖過的機器照存的位置放，沒拖過的補進沒被佔走的格子", () => {
    const view = grouped({ members: { [CLASS_KEY]: { 102: { x: 16, y: 58 } } } });
    expect(at(view, "102")).toEqual({ x: 16, y: 58 });
    expect(at(view, "101")).toEqual({ x: 226, y: 58 });
    expect(at(view, "103")).toEqual({ x: 436, y: 58 });
  });

  test("框貼著機器外圍：拖遠了框跟著長大", () => {
    const view = grouped({ members: { [CLASS_KEY]: {
      101: { x: 16, y: 58 }, 102: { x: 16, y: 300 }, 103: { x: 500, y: 58 },
    } } });
    /* 右邊留 46、下面留 36（跟格狀版面最後一欄／列外的留白一樣） */
    expect(frameOf(view).style).toEqual({ width: 500 + 180 + 46, height: 300 + 68 + 36 });
  });

  test("拖到框的左上方：框往左上長，機器在畫面上不動", () => {
    const view = grouped({
      groups: { [CLASS_KEY]: { x: 100, y: 100 } },
      members: { [CLASS_KEY]: { 101: { x: -84, y: 18 }, 102: { x: 16, y: 58 }, 103: { x: 226, y: 58 } } },
    });
    const frame = frameOf(view);
    expect(frame.position).toEqual({ x: 0, y: 60 });
    expect(frame.data.memberShift).toEqual({ x: -100, y: -40 });
    /* 畫布上的絕對位置＝框＋相對位置，跟存的一樣 */
    expect(at(view, "101")).toEqual({ x: 16, y: 58 });
    expect(at(view, "102")).toEqual({ x: 116, y: 98 });
  });
});

describe("拖完框內機器後重新貼合群組框", () => {
  const frame = (extra = {}) => ({
    id: "g", type: "vmGroup", position: { x: 100, y: 100 },
    data: { groupKey: CLASS_KEY, memberShift: { x: 0, y: 0 } }, style: { width: 662, height: 162 }, ...extra,
  });
  const child = (id, x, y) => ({ id, type: "vm", parentId: "g", position: { x, y } });

  test("拖到框外：框長大、位置不變；框內每台的位置都回報（沒拖的也釘住）", () => {
    const refit = refitGroup([frame(), child("a", 16, 58), child("b", 300, 200)], "g");
    expect(refit).toMatchObject({ id: "g", groupKey: CLASS_KEY, position: { x: 100, y: 100 }, width: 526, height: 304 });
    expect(Object.fromEntries(refit.members)).toEqual({ a: { x: 16, y: 58 }, b: { x: 300, y: 200 } });
  });

  test("拖到框的左上方：框往左上挪，機器換算成新框的相對位置", () => {
    const refit = refitGroup([frame({ data: { groupKey: CLASS_KEY, memberShift: { x: 5, y: 0 } } }),
      child("a", 16, 58), child("b", -50, 10)], "g");
    expect(refit.position).toEqual({ x: 34, y: 52 });
    expect(Object.fromEntries(refit.members)).toEqual({ a: { x: 82, y: 106 }, b: { x: 16, y: 58 } });
    /* 篩掉沒畫出來的機器：存的位置要減掉畫出來時的位移（memberShift）加上這次的 */
    expect(refit.savedOffset).toEqual({ x: -61, y: -48 });
  });

  test("套到畫布：框的位置、大小（含 expandParent 寫進去的 width／height）與機器位置一起換", () => {
    const nodes = [frame({ width: 900, height: 500 }), child("a", 16, 58), child("b", 300, 200), { id: "other", position: { x: 1, y: 1 } }];
    const next = applyGroupRefits(nodes, [refitGroup(nodes, "g")]);
    expect(next[0]).toMatchObject({ width: 526, height: 304, style: { width: 526, height: 304 } });
    expect(next[3]).toBe(nodes[3]);
    expect(applyGroupRefits(nodes, [])).toBe(nodes);
  });
});

describe("applyView 不分組", () => {
  test("只看對外開放：只留有暴露面的機器與它們的線，並回報台數", () => {
    const view = applyView(flow(), TOPOLOGY.edges, { filter: { onlyExposed: true } });
    expect(view.totalVms).toBe(5);
    /* 只有 101 被網際網路開放 80 port */
    expect(view.visibleVms).toBe(1);
    expect(view.nodes.map((n) => n.id).sort()).toEqual(["101", GATEWAY_KEY].sort());
    expect(view.edges.some((e) => e.source === "103" || e.source === "201")).toBe(false);
  });

  test("篩光了：網際網路節點也不畫，畫布留給空狀態", () => {
    const view = applyView(flow(), TOPOLOGY.edges, { filter: { query: "沒有這台" } });
    expect(view.visibleVms).toBe(0);
    expect(view.nodes).toEqual([]);
    expect(view.edges).toEqual([]);
  });

  test("群組篩選只留該群組", () => {
    const view = applyView(flow(), TOPOLOGY.edges, { filter: { groupKey: PERSONAL_KEY } });
    expect(view.nodes.filter((n) => n.type === "vm").map((n) => n.id).sort()).toEqual(["201", "202"]);
  });
});

describe("群組 id 與搜尋中的收合", () => {
  test("群組 id 不含空白、引號、括號（會進 marker 的 url(#…)），且能還原成 key", () => {
    const key = "class:Network Security (A) 'B'";
    const id = groupNodeId(key);
    expect(id).not.toMatch(/[\s"'()]/);
    expect(groupKeyOfId(id)).toBe(key);
  });

  test("班級名稱含空白：合併邊點下去展開的仍是原本的群組 key", () => {
    const name = "網路 安全";
    const topology = {
      nodes: [
        { vmid: null, name: "gateway", node_type: "gateway" },
        vm(401, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: name }),
        vm(402, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: name }),
      ],
      edges: [{ source_vmid: null, target_vmid: 401, ports: [{ port: 80, protocol: "tcp" }] }],
    };
    const onExpandGroup = vi.fn();
    const view = applyView(buildFlow(topology, { showLabel: true, showInternet: true }), topology.edges, {
      grouped: true,
      isCollapsed: () => true,
      onExpandGroup,
    });
    const agg = view.edges.find((e) => e.data.aggregateCount >= 1);
    expect(agg.id).not.toMatch(/[\s"'()]/);
    agg.data.onSelect();
    expect(onExpandGroup).toHaveBeenCalledWith(`class:${name}`);
  });

  test("搜尋中群組被強制展開，標題不給切收合；沒搜尋時照常", () => {
    const onToggleGroup = vi.fn();
    const searched = applyView(flow(), TOPOLOGY.edges, { grouped: true, filter: { query: "vm-102" }, onToggleGroup });
    expect(searched.nodes.find((n) => n.id === groupNodeId(CLASS_KEY)).data.onToggle).toBeUndefined();
    const plain = applyView(flow(), TOPOLOGY.edges, { grouped: true, onToggleGroup });
    expect(plain.nodes.find((n) => n.id === groupNodeId(CLASS_KEY)).data.onToggle).toBe(onToggleGroup);
  });
});

describe("群組 id 編碼", () => {
  test("id 不含百分號（Chrome 會先解碼 url(#…) 的片段），且能還原成 key", () => {
    for (const key of ["class:資二甲", "kind:personal", "class:50% \"quoted\"", "class:a_b:c", "class:Network Security (A) 'B'", "class:😀班", "class:%E8%B3%87"]) {
      const id = groupNodeId(key);
      expect(id).not.toContain("%");
      expect(id).not.toMatch(/[\s"'()]/);
      expect(groupKeyOfId(id)).toBe(key);
    }
    /* 合併邊 id 由群組 id 組成，也進 marker 的 url(#…)，同樣不能有 % */
    const view = applyView(flow(), TOPOLOGY.edges, { grouped: true, isCollapsed: () => true });
    for (const edge of view.edges) expect(edge.id).not.toContain("%");
  });
});

describe("搜尋比對擁有者姓名與班級名稱", () => {
  const nodes = [
    { id: "101", data: { name: "cls-xxxx-1-1", ip_address: "10.0.0.1", vmid: 101, owner_name: "王小明", teaching_class_name: "網路安全" } },
    { id: "102", data: { name: "cls-xxxx-1-2", ip_address: "10.0.0.2", vmid: 102, owner_name: "李小華", teaching_class_name: "網路安全" } },
  ];

  test("輸入卡片上顯示的學生姓名找得到", () => {
    expect(filterVmNodes(nodes, [], { query: "王小明" }).map((n) => n.id)).toEqual(["101"]);
    expect(filterVmNodes(nodes, [], { query: "李小華" }).map((n) => n.id)).toEqual(["102"]);
  });

  test("輸入班級名稱也找得到", () => {
    expect(filterVmNodes(nodes, [], { query: "網路安全" }).map((n) => n.id)).toEqual(["101", "102"]);
  });
});

describe("placeGroupMembers 補位避開被篩掉的機器", () => {
  test("隱藏機器的存檔位置不被補位佔用", () => {
    /* A 已存 (16,58)，篩選後只畫 B：B 不該補進 A 的格子 */
    const placed = placeGroupMembers([{ id: "B" }], { A: { x: 16, y: 58 } });
    expect(placed.get("B")).toEqual({ x: 226, y: 58 });
  });

  test("已刪除的機器（不在 existingIds 裡）不擋格子", () => {
    const placed = placeGroupMembers([{ id: "B" }], { gone: { x: 16, y: 58 } }, new Set(["B"]));
    expect(placed.get("B")).toEqual({ x: 16, y: 58 });
  });
});

describe("applyView 篩選時補位避開被篩掉的機器", () => {
  test("只有 B 命中搜尋時，B 仍避開 A 的存檔位置", () => {
    const view = applyView(flow(), TOPOLOGY.edges, {
      grouped: true,
      filter: { query: "vm-102" },
      positions: {
        groups: { [CLASS_KEY]: { x: 160, y: 80 } },
        members: { [CLASS_KEY]: { 101: { x: 16, y: 58 } } },
      },
    });
    const frame = view.nodes.find((n) => n.id === groupNodeId(CLASS_KEY));
    const b = view.nodes.find((n) => n.id === "102");
    /* 節點位置是相對於框的，換算回存檔座標要加上框的 memberShift */
    expect({
      x: b.position.x + frame.data.memberShift.x,
      y: b.position.y + frame.data.memberShift.y,
    }).toEqual({ x: 226, y: 58 });
  });
});

describe("applyGroupRefits 重設 memberShift", () => {
  test("套用後 memberShift 歸零，連續拖第二次不會再減一次同樣的位移", () => {
    const frameNode = {
      id: "g", type: "vmGroup", position: { x: 160, y: 80 },
      data: { groupKey: CLASS_KEY, memberShift: { x: 210, y: 0 } },
      style: { width: 662, height: 162 },
    };
    const child = (id, x, y) => ({ id, type: "vm", parentId: "g", position: { x, y } });
    /* 畫出來時 child 位置已減過 memberShift（210）：a 在 16、b 在 210 */
    const nodes = [frameNode, child("a", 16, 58), child("b", 210, 58)];
    const first = applyGroupRefits(nodes, [refitGroup(nodes, "g")]);
    expect(first[0].data.memberShift).toEqual({ x: 0, y: 0 });
    /* 沒動就再貼合一次：savedOffset 應該是 0，不是再減 210 */
    expect(refitGroup(first, "g").savedOffset).toEqual({ x: 0, y: 0 });
  });
});

describe("展開群組讓位", () => {
  const twoClasses = () => ({
    nodes: [
      { vmid: null, name: "gateway", node_type: "gateway" },
      vm(11, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: "A班" }),
      vm(12, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: "A班" }),
      vm(13, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: "A班" }),
      vm(21, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: "B班" }),
      vm(22, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: "B班" }),
      vm(23, { machine_kind: "teaching_class", class_relation: "teacher", teaching_class_name: "B班" }),
    ],
    edges: [],
  });
  const KEY_A = "class:A班";
  const KEY_B = "class:B班";
  const twoClassView = (positions) => applyView(
    buildFlow(twoClasses(), { showLabel: true, showInternet: true }),
    [],
    { grouped: true, positions },
  );

  test("存檔位置與展開框只隔 30px、不重疊時，照存的位置畫", () => {
    const view = twoClassView({ groups: { [KEY_B]: { x: 160, y: 272 } } });
    expect(view.nodes.find((n) => n.id === groupNodeId(KEY_A)).position).toEqual({ x: 160, y: 80 });
    expect(view.nodes.find((n) => n.id === groupNodeId(KEY_B)).position).toEqual({ x: 160, y: 272 });
  });

  test("第一個框存檔位置往下移 30px、自動堆疊的第二個框不重疊時不推", () => {
    const view = twoClassView({ groups: { [KEY_A]: { x: 160, y: 110 } } });
    expect(view.nodes.find((n) => n.id === groupNodeId(KEY_A)).position).toEqual({ x: 160, y: 110 });
    expect(view.nodes.find((n) => n.id === groupNodeId(KEY_B)).position).toEqual({ x: 160, y: 282 });
  });

  test("網際網路節點存檔位置離展開框右緣 25px、不重疊時照存的位置畫", () => {
    const view = applyView(flow(), TOPOLOGY.edges, {
      grouped: true,
      positions: { gateway: { x: 847, y: 100 } },
    });
    expect(view.nodes.find((n) => n.id === GATEWAY_KEY).position).toEqual({ x: 847, y: 100 });
  });

  test("網際網路節點存檔位置落在展開框裡時，畫出來要推開", () => {
    const view = applyView(flow(), TOPOLOGY.edges, {
      grouped: true,
      positions: { gateway: { x: 300, y: 120 } },
    });
    const frame = view.nodes.find((n) => n.id === groupNodeId(CLASS_KEY));
    const gatewayNode = view.nodes.find((n) => n.id === GATEWAY_KEY);
    expect(frame.data.collapsed).toBe(false);
    /* 框（160,80）662×162 與網際網路節點（90×90）之間至少留 gap 40 */
    const tooClose = gatewayNode.position.x < frame.position.x + frame.style.width + 40
      && frame.position.x - 40 < gatewayNode.position.x + 90
      && gatewayNode.position.y < frame.position.y + frame.style.height + 40
      && frame.position.y - 40 < gatewayNode.position.y + 90;
    expect(tooClose).toBe(false);
    expect(gatewayNode.position).not.toEqual({ x: 300, y: 120 });
  });
});
