import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  COURSE_MACHINE_NODE_SIZE,
  LABEL_CLEARANCE_X,
  LABEL_CLEARANCE_Y,
  frozenTopologyLayout,
  spreadForEdgeLabels,
} from "./courseTopology";

/* 課程環境存的位置：整數座標、常常排成列／欄，也有疊在一起的 */
const boxesArb = fc
  .array(
    fc.record({
      x: fc.oneof(fc.constantFrom(0, 50, 100, 300), fc.integer({ min: -200, max: 1200 })),
      y: fc.oneof(fc.constantFrom(0, 40, 95, 200), fc.integer({ min: -200, max: 800 })),
      width: fc.integer({ min: 20, max: 260 }),
      height: fc.integer({ min: 20, max: 120 }),
    }),
    { maxLength: 9 },
  )
  .map((boxes) => boxes.map(({ x, y, width, height }, index) => ({ id: `m${index}`, position: { x, y }, width, height })));

const gapsArb = fc.record({ gapX: fc.integer({ min: 0, max: 300 }), gapY: fc.integer({ min: 0, max: 150 }) });

/* 兩個區間（[start, start + size)）有沒有重疊 */
const overlaps = (a, aSize, b, bSize) => a < b + bSize && b < a + aSize;

describe("spreadForEdgeLabels properties", () => {
  // Regression: cc5cc6e0 唯讀拓撲的機器靠太近，連線標籤被另一台蓋住
  it("leaves room for a label between every pair of machines sharing a row or a column", async () => {
    await fc.assert(
      fc.property(boxesArb, gapsArb, (boxes, gaps) => {
        const at = spreadForEdgeLabels(boxes, gaps);
        for (const a of boxes) {
          for (const b of boxes) {
            if (a === b) continue;
            const pa = at.get(a.id);
            const pb = at.get(b.id);
            if (overlaps(pa.y, a.height, pb.y, b.height) && pa.x <= pb.x) {
              expect(pb.x - (pa.x + a.width)).toBeGreaterThanOrEqual(gaps.gapX);
            }
            if (overlaps(pa.x, a.width, pb.x, b.width) && pa.y <= pb.y) {
              expect(pb.y - (pa.y + a.height)).toBeGreaterThanOrEqual(gaps.gapY);
            }
          }
        }
      }),
    );
  });

  it("only pushes right and down and keeps the left-to-right and top-to-bottom order", async () => {
    await fc.assert(
      fc.property(boxesArb, gapsArb, (boxes, gaps) => {
        const at = spreadForEdgeLabels(boxes, gaps);
        expect([...at.keys()].sort()).toEqual(boxes.map((box) => box.id).sort());
        for (const a of boxes) {
          expect(at.get(a.id).x).toBeGreaterThanOrEqual(a.position.x);
          expect(at.get(a.id).y).toBeGreaterThanOrEqual(a.position.y);
          for (const b of boxes) {
            if (a.position.x < b.position.x) expect(at.get(a.id).x).toBeLessThanOrEqual(at.get(b.id).x);
            if (a.position.y < b.position.y) expect(at.get(a.id).y).toBeLessThanOrEqual(at.get(b.id).y);
          }
        }
        /* 只算顯示位置，不改存的座標 */
        for (const box of boxes) expect(at.get(box.id)).not.toBe(box.position);
      }),
    );
  });

  it("does not move anything in a layout that is already spread out", async () => {
    await fc.assert(
      fc.property(boxesArb, gapsArb, (boxes, gaps) => {
        const once = spreadForEdgeLabels(boxes, gaps);
        const again = spreadForEdgeLabels(boxes.map((box) => ({ ...box, position: once.get(box.id) })), gaps);
        for (const box of boxes) expect(again.get(box.id)).toEqual(once.get(box.id));
      }),
    );
  });

  it("does not depend on the order the machines are listed in", async () => {
    await fc.assert(
      fc.property(
        boxesArb.filter((boxes) => new Set(boxes.map((b) => `${b.position.x}`)).size === boxes.length
          && new Set(boxes.map((b) => `${b.position.y}`)).size === boxes.length)
          .chain((boxes) => fc.tuple(fc.constant(boxes), fc.shuffledSubarray(boxes, { minLength: boxes.length }))),
        gapsArb,
        ([boxes, shuffled], gaps) => {
          /* 座標都不同時排序唯一，結果與傳進來的順序無關 */
          const a = spreadForEdgeLabels(boxes, gaps);
          const b = spreadForEdgeLabels(shuffled, gaps);
          for (const box of boxes) expect(b.get(box.id)).toEqual(a.get(box.id));
        },
      ),
    );
  });
});

describe("frozenTopologyLayout properties", () => {
  it("puts the internet node right of every machine with label room, level with the top row", async () => {
    await fc.assert(
      fc.property(boxesArb, (boxes) => {
        const machines = boxes.map(({ id, position }) => ({ id, position }));
        const { positions, internet } = frozenTopologyLayout(machines);
        const placed = [...positions.values()];
        for (const position of placed) {
          expect(internet.x - (position.x + COURSE_MACHINE_NODE_SIZE.width)).toBeGreaterThanOrEqual(LABEL_CLEARANCE_X);
          expect(internet.y).toBeLessThanOrEqual(position.y);
        }
        if (placed.length) expect(placed.some((position) => position.y === internet.y)).toBe(true);
        /* 機器之間照課程節點的固定尺寸留距離 */
        const sized = machines.map((machine) => ({ ...machine, ...COURSE_MACHINE_NODE_SIZE }));
        const expected = spreadForEdgeLabels(sized, { gapX: LABEL_CLEARANCE_X, gapY: LABEL_CLEARANCE_Y });
        for (const machine of machines) expect(positions.get(machine.id)).toEqual(expected.get(machine.id));
      }),
    );
  });
});
