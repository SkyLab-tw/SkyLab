/**
 * topologyNodes 的性質測試（fast-check）：拓撲節點進連線對話框前的過濾與命名。
 * 範例測試在 topologyNodes.test.js。
 */

import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { KIND_META } from "../MachineKindBadge/machineKind";
import { canManageNode, nodeKindLabelKey, nodeLabel, readOnlyNodeMessageKey, readOnlyNodeReason, toDialogNodes } from "./topologyNodes";

/* 後端 services/resource/kind.py 的 MachineKind 五種，再加上舊資料沒有這個欄位、或未來新增的種類 */
const machineKindArb = fc.constantFrom("personal", "shared", "teaching_class", "quick_practice", "course", undefined, null, "lab");

const nodeArb = fc.record({
  node_type: fc.constantFrom("vm", "vm", "vm", "gateway"),
  vmid: fc.oneof(fc.integer({ min: 100, max: 999999 }), fc.constant(null), fc.constant(undefined)),
  name: fc.string({ maxLength: 12 }),
  owner_name: fc.option(fc.constantFrom("王小明", "Alice", ""), { nil: undefined }),
  can_manage: fc.constantFrom(true, false, undefined, null),
  machine_kind: machineKindArb,
  class_relation: fc.constantFrom("teacher", "student", null, undefined),
  teaching_class_name: fc.option(fc.constantFrom("網路概論", "資二甲", ""), { nil: undefined }),
}, { requiredKeys: ["node_type", "vmid", "name"] });

const LABEL_KEYS = new Set(Object.values(KIND_META).map((meta) => meta.labelKey));

describe("toDialogNodes", () => {
  it("keeps exactly the manageable machines, in order, each labelled with a known kind", async () => {
    await fc.assert(
      fc.property(fc.array(nodeArb, { maxLength: 12 }), (nodes) => {
        const list = toDialogNodes(nodes);
        const expected = nodes.filter((n) => n.node_type !== "gateway" && n.vmid != null && n.can_manage !== false);
        expect(list.map((item) => item.vmid)).toEqual(expected.map((n) => n.vmid));
        list.forEach((item, i) => {
          expect(item.key).toBe(String(expected[i].vmid));
          expect(item.name).toBe(nodeLabel(expected[i]));
          expect(LABEL_KEYS.has(item.kindLabelKey)).toBe(true);
        });
      }),
    );
  });

  it("returns an empty list for a missing topology", async () => {
    await fc.assert(
      fc.property(fc.constantFrom(null, undefined), (missing) => {
        expect(toDialogNodes(missing)).toEqual([]);
      }),
    );
  });
});

describe("node naming and read-only reasons", () => {
  /* 同一班學生的機器常常同名（web-01 × 30），別人的機器要帶擁有者才分得出來 */
  it("appends the owner only when there is one", async () => {
    await fc.assert(
      fc.property(nodeArb, (node) => {
        const label = nodeLabel(node);
        expect(label.startsWith(node.name)).toBe(true);
        expect(label).toBe(node.owner_name ? `${node.name} · ${node.owner_name}` : node.name);
      }),
    );
  });

  it("always explains a read-only machine with one of the three messages and a known kind", async () => {
    await fc.assert(
      fc.property(fc.option(nodeArb, { nil: undefined }), (node) => {
        const reason = readOnlyNodeReason(node);
        expect(["quick_practice", "class", "no_permission"]).toContain(reason);
        expect(readOnlyNodeMessageKey(node)).toMatch(/^FirewallPage\.readOnlyNode/);
        /* 快速練習機誰都不能改，即使它帶著班級名稱也講快速練習 */
        if (node?.machine_kind === "quick_practice") expect(reason).toBe("quick_practice");
        expect(LABEL_KEYS.has(nodeKindLabelKey(node))).toBe(true);
        /* 舊格式沒帶 can_manage 視為可管理 */
        expect(canManageNode(node)).toBe(node?.can_manage !== false);
      }),
    );
  });
});
