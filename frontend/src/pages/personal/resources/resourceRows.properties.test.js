// @vitest-environment happy-dom
import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { LIVE_STATUSES, isRowBackgroundClick, machineSpecLabel, resourceRowKey, statusAfterAction } from "./resourceRows";

const MIB = 1024 ** 2;
const GIB = 1024 ** 3;

/* 標籤裡寫的記憶體換回 bytes */
function labelBytes(label) {
  const match = /(\d+(?:\.\d+)?) (GB|MB)$/.exec(label);
  return match ? Number(match[1]) * (match[2] === "GB" ? GIB : MIB) : null;
}

describe("machineSpecLabel properties", () => {
  // Regression: be5ffa30 記憶體四捨五入成整數 GB，512 MB 寫成 1 GB、256 MB 寫成 0 GB
  it("never shows zero memory and stays within rounding distance of the real size", async () => {
    await fc.assert(
      fc.property(fc.integer({ min: MIB, max: 2048 * GIB }), (memoryBytes) => {
        const label = machineSpecLabel({ memoryBytes });
        expect(label).not.toMatch(/^0(\.0)? [GM]B$/);
        const shown = labelBytes(label);
        // GB 一位小數最多差 0.05 GB；MB 取整數最多差 0.5 MB
        const tolerance = memoryBytes >= GIB ? 0.05 * GIB : 0.5 * MIB;
        expect(Math.abs(shown - memoryBytes)).toBeLessThanOrEqual(tolerance + 1);
      }),
    );
  });

  it("never shows a larger machine as having less memory", async () => {
    await fc.assert(
      fc.property(fc.integer({ min: MIB, max: 2048 * GIB }), fc.integer({ min: MIB, max: 2048 * GIB }), (a, b) => {
        const [low, high] = a <= b ? [a, b] : [b, a];
        expect(labelBytes(machineSpecLabel({ memoryBytes: high }))).toBeGreaterThanOrEqual(labelBytes(machineSpecLabel({ memoryBytes: low })));
      }),
    );
  });

  it("writes MB below 1 GB, GB from 1 GB, and joins CPU and memory with a dot", async () => {
    await fc.assert(
      fc.property(fc.option(fc.integer({ min: 1, max: 128 }), { nil: undefined }), fc.option(fc.integer({ min: MIB, max: 64 * GIB }), { nil: undefined }), (cpu, memoryBytes) => {
        const label = machineSpecLabel({ cpu, memoryBytes });
        const parts = label ? label.split(" · ") : [];
        expect(parts).toHaveLength((cpu ? 1 : 0) + (memoryBytes ? 1 : 0));
        if (cpu) expect(parts[0]).toBe(`${cpu} CPU`);
        if (memoryBytes) expect(parts.at(-1).endsWith(memoryBytes >= GIB ? " GB" : " MB")).toBe(true);
      }),
    );
  });
});

describe("resourceRowKey properties", () => {
  const vmid = fc.integer({ min: 100, max: 999_999_999 });
  const resource = fc.oneof(
    fc.record({ kind: fc.constant("vm"), vmid, node: fc.constantFrom("pve1", "pve2"), type: fc.constantFrom("qemu", "lxc"), name: fc.string({ maxLength: 8 }) }),
    fc.record({ kind: fc.constant("placeholder"), vmid: fc.constantFrom(null, 0, undefined), request_id: fc.integer({ min: 1, max: 1_000_000 }), name: fc.string({ maxLength: 8 }) }),
    fc.record({ kind: fc.constant("anon"), type: fc.option(fc.constantFrom("qemu", "lxc", "vm", "req"), { nil: undefined }), node: fc.option(fc.string({ maxLength: 6 }), { nil: undefined }), name: fc.option(fc.string({ maxLength: 6 }), { nil: undefined }) }),
  );
  const identity = (item) => (item.kind === "vm" ? `vm${item.vmid}` : item.kind === "placeholder" ? `req${item.request_id}` : null);

  /* 列的 key 一變整列重掛，開著的 VNC／終端機就會斷線：有身分的列換位置、換節點都要同一把 key */
  it("keeps the same key for a machine or placeholder wherever it sits in the list and whichever node it is on", async () => {
    await fc.assert(
      fc.property(resource, fc.nat({ max: 500 }), fc.nat({ max: 500 }), fc.constantFrom("pve1", "pve3"), (item, i, j, node) => {
        if (identity(item) === null) return;
        expect(resourceRowKey({ ...item, node }, i)).toBe(resourceRowKey(item, j));
      }),
    );
  });

  it("gives every row of a list its own key", async () => {
    await fc.assert(
      fc.property(fc.uniqueArray(resource, { maxLength: 20, selector: (item) => identity(item) ?? Symbol("anon") }), (list) => {
        const keys = list.map((item, index) => resourceRowKey(item, index));
        expect(new Set(keys).size).toBe(keys.length);
      }),
    );
  });
});

describe("statusAfterAction properties", () => {
  it("always predicts a live status and only reports stopped after stop or shutdown", async () => {
    await fc.assert(
      fc.property(fc.oneof(fc.constantFrom("start", "stop", "shutdown", "reboot", "reset", "resume", "suspend"), fc.string()), (action) => {
        const status = statusAfterAction(action);
        expect(LIVE_STATUSES.has(status)).toBe(true);
        expect(status === "stopped").toBe(action === "stop" || action === "shutdown");
      }),
    );
  });
});

describe("isRowBackgroundClick properties", () => {
  const INTERACTIVE = ["button", "a", "input", "select", "label"];
  const plainTag = fc.constantFrom("span", "div", "strong", "em", "td");

  it("ignores clicks inside interactive elements or outside the row, accepts the rest", async () => {
    await fc.assert(
      fc.property(
        fc.array(plainTag, { maxLength: 4 }),
        fc.option(fc.constantFrom(...INTERACTIVE), { nil: null }),
        fc.array(plainTag, { maxLength: 3 }),
        fc.boolean(),
        fc.boolean(),
        (outer, interactive, inner, textTarget, portaled) => {
          const row = document.createElement("tr");
          const portal = document.createElement("div");
          document.body.append(row, portal);
          try {
            let parent = portaled ? portal : row;
            for (const tag of [...outer, ...(interactive ? [interactive] : []), ...inner]) {
              const element = document.createElement(tag);
              parent.append(element);
              parent = element;
            }
            const target = textTarget ? parent.appendChild(document.createTextNode("x")) : parent;
            const expected = !portaled && interactive === null;
            expect(isRowBackgroundClick({ target, currentTarget: row })).toBe(expected);
          } finally {
            row.remove();
            portal.remove();
          }
        },
      ),
      { numRuns: 60 },
    );
  });
});
