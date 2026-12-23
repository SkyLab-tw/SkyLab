/**
 * edgeLabelPlacement 的性質測試（fast-check）：標籤擺放對任意連線與障礙都該成立的規則。
 * 範例測試在 edgeLabelPlacement.test.js。
 */

import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { LABEL_GAP, LABEL_SPACING, NODE_CLEARANCE, parsePath, placeEdgeLabel } from "./edgeLabelPlacement";

/* ── 產生器 ── */

const coord = fc.integer({ min: -400, max: 400 });

/* 仿 @xyflow/react 的 getBezierPath：拓撲上兩端的側邊由 pickHandles 決定（橫向距離大就左右接），
   所以線一定是「往前走」的 S 形；同一對節點的多條線再把兩個控制點沿法線推開（ConnectionEdge 的 spreadPath） */
const pathArb = fc.record({
  sx: coord, sy: coord, tx: coord, ty: coord,
  spread: fc.constantFrom(-28, 0, 28),
}).map(({ sx, sy, tx, ty, spread }) => {
  const dx = tx - sx;
  const dy = ty - sy;
  const horizontal = Math.abs(dx) >= Math.abs(dy);
  const c1 = horizontal ? [sx + dx / 2, sy] : [sx, sy + dy / 2];
  const c2 = horizontal ? [tx - dx / 2, ty] : [tx, ty - dy / 2];
  const len = Math.hypot(dx, dy) || 1;
  const nx = -dy / len;
  const ny = dx / len;
  const curve = [sx, sy, c1[0] + nx * spread, c1[1] + ny * spread, c2[0] + nx * spread, c2[1] + ny * spread, tx, ty];
  const [x0, y0, x1, y1, x2, y2, x3, y3] = curve;
  return { curve, d: `M${x0},${y0} C${x1},${y1} ${x2},${y2} ${x3},${y3}` };
});

const rectArb = fc.record({
  x: fc.integer({ min: -600, max: 600 }),
  y: fc.integer({ min: -600, max: 600 }),
  w: fc.integer({ min: 10, max: 300 }),
  h: fc.integer({ min: 10, max: 200 }),
});

const sizeArb = fc.record({ w: fc.integer({ min: 20, max: 200 }), h: fc.integer({ min: 12, max: 40 }) });

/* 同一對節點最多兩條線（後端每組來源→目標只有一條），ConnectionEdge 給的錯開量是法線 × ±0.5 × 26 */
const laneShiftArb = fc.record({
  lane: fc.constantFrom(-0.5, 0, 0.5),
  angle: fc.double({ min: 0, max: 2 * Math.PI, noNaN: true }),
}).map(({ lane, angle }) => ({ x: Math.cos(angle) * lane * 26, y: Math.sin(angle) * lane * 26 }));

const sceneArb = fc.record({
  path: pathArb,
  nearTarget: fc.boolean(),
  size: sizeArb,
  obstacles: fc.array(rectArb, { maxLength: 8 }),
  labels: fc.array(rectArb, { maxLength: 4 }),
});

const overlaps = (a, b) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
const grow = (r, by) => ({ x: r.x - by, y: r.y - by, w: r.w + by * 2, h: r.h + by * 2 });

function bezier([x0, y0, x1, y1, x2, y2, x3, y3], t) {
  const u = 1 - t;
  return {
    x: u * u * u * x0 + 3 * u * u * t * x1 + 3 * u * t * t * x2 + t * t * t * x3,
    y: u * u * u * y0 + 3 * u * u * t * y1 + 3 * u * t * t * y2 + t * t * t * y3,
  };
}

/* 獨立用細取樣量弧長（與被測的 48 段取樣無關） */
function fineSamples(curve, fromEnd, n = 3000) {
  const points = [];
  let s = 0;
  let prev = null;
  for (let i = 0; i <= n; i++) {
    const p = bezier(curve, fromEnd ? 1 - i / n : i / n);
    if (prev) s += Math.hypot(p.x - prev.x, p.y - prev.y);
    points.push({ ...p, s });
    prev = p;
  }
  return points;
}

describe("placeEdgeLabel", () => {
  // Regression: bc632717 機器靠近或第三台擋在線上時，固定位置的標籤被節點蓋掉；標籤之間也會疊在一起
  it("never reports clear while the label overlaps a node (with clearance) or an earlier label (with spacing)", async () => {
    await fc.assert(
      fc.property(sceneArb, ({ path, nearTarget, size, obstacles, labels }) => {
        const placed = placeEdgeLabel(path.d, { nearTarget, size, obstacles, labels });
        if (!placed.clear) return;
        for (const node of obstacles) expect(overlaps(placed.rect, grow(node, NODE_CLEARANCE))).toBe(false);
        for (const label of labels) expect(overlaps(placed.rect, grow(label, LABEL_SPACING))).toBe(false);
      }),
      { numRuns: 300 },
    );
  });

  // Regression: bc632717 同一對節點的兩條線各自錯開時，避開的判斷仍要算在錯開後的位置上
  it("never reports clear while a lane-shifted label overlaps a node or an earlier label", async () => {
    await fc.assert(
      fc.property(sceneArb, laneShiftArb, ({ path, nearTarget, size, obstacles, labels }, shift) => {
        const placed = placeEdgeLabel(path.d, { nearTarget, size, obstacles, labels, shift });
        if (!placed.clear) return;
        for (const node of obstacles) expect(overlaps(placed.rect, node)).toBe(false);
        for (const label of labels) expect(overlaps(placed.rect, label)).toBe(false);
      }),
      { numRuns: 300 },
    );
  });

  // Regression: bc632717 rect 要跟對齊點一致，後面的標籤才避得到它真正佔的範圍
  it("returns a rect that matches the anchor point, the alignment and the label size", async () => {
    await fc.assert(
      fc.property(sceneArb, laneShiftArb, ({ path, nearTarget, size, obstacles, labels }, shift) => {
        const placed = placeEdgeLabel(path.d, { nearTarget, size, obstacles, labels, shift });
        expect([-1, -0.5, 0]).toContain(placed.ax);
        expect([-1, -0.5, 0]).toContain(placed.ay);
        expect(placed.rect).toEqual({ x: placed.x + placed.ax * size.w, y: placed.y + placed.ay * size.h, w: size.w, h: size.h });
      }),
    );
  });

  // Regression: bc632717 被擠出線外時要拉引線指回線上的預設點；真的沒空位就留在預設點
  it("draws a leader from the default spot to the label edge only when it had to leave the line", async () => {
    await fc.assert(
      fc.property(sceneArb, laneShiftArb, ({ path, nearTarget, size, obstacles, labels }, shift) => {
        const placed = placeEdgeLabel(path.d, { nearTarget, size, obstacles, labels, shift });
        const unobstructed = placeEdgeLabel(path.d, { nearTarget, size, shift });
        if (placed.leader) {
          expect(placed.clear).toBe(true);
          expect(placed.leader.x1).toBeCloseTo(unobstructed.x, 6);
          expect(placed.leader.y1).toBeCloseTo(unobstructed.y, 6);
          const { rect } = placed;
          expect(placed.leader.x2).toBeGreaterThanOrEqual(rect.x);
          expect(placed.leader.x2).toBeLessThanOrEqual(rect.x + rect.w);
          expect(placed.leader.y2).toBeGreaterThanOrEqual(rect.y);
          expect(placed.leader.y2).toBeLessThanOrEqual(rect.y + rect.h);
        }
        if (!placed.clear) {
          expect(placed.leader).toBeNull();
          expect([placed.x, placed.y]).toEqual([unobstructed.x, unobstructed.y]);
        }
      }),
      { numRuns: 300 },
    );
  });

  it("does not depend on the order of the obstacles or the earlier labels", async () => {
    await fc.assert(
      fc.property(
        sceneArb,
        fc.nat(),
        ({ path, nearTarget, size, obstacles, labels }, seed) => {
          const rotate = (list) => (list.length ? [...list.slice(seed % list.length), ...list.slice(0, seed % list.length)].reverse() : list);
          const a = placeEdgeLabel(path.d, { nearTarget, size, obstacles, labels });
          const b = placeEdgeLabel(path.d, { nearTarget, size, obstacles: rotate(obstacles), labels: rotate(labels) });
          expect(b).toEqual(a);
        },
      ),
    );
  });

  /* 只會拿掉候選位置：選中的位置沒被新障礙擋到，就該選同一個 */
  it("keeps its choice when a new obstacle does not touch the chosen spot", async () => {
    await fc.assert(
      fc.property(sceneArb, rectArb, ({ path, nearTarget, size, obstacles, labels }, extra) => {
        const before = placeEdgeLabel(path.d, { nearTarget, size, obstacles, labels });
        if (!before.clear || overlaps(before.rect, grow(extra, NODE_CLEARANCE))) return;
        const after = placeEdgeLabel(path.d, { nearTarget, size, obstacles: [...obstacles, extra], labels });
        expect(after).toEqual(before);
      }),
      { numRuns: 300 },
    );
  });

  // Regression: 09ec3796 標籤原本放中點、或用貝茲的 t 估距離，會飄進沿途節點；要放在主體端沿真實弧長 LABEL_GAP 處
  it("sits LABEL_GAP along the true arc length from the subject end when nothing is in the way", async () => {
    await fc.assert(
      fc.property(pathArb, fc.boolean(), sizeArb, (path, nearTarget, size) => {
        const placed = placeEdgeLabel(path.d, { nearTarget, size });
        expect(placed.clear).toBe(true);
        expect(placed.leader).toBeNull();
        const samples = fineSamples(path.curve, nearTarget);
        const total = samples[samples.length - 1].s;
        /* 線比間距短就放中點；剛好在邊界附近兩種都接受（被測端用 48 段取樣，總長略短） */
        const targets = total >= LABEL_GAP + 3 ? [LABEL_GAP] : total < LABEL_GAP - 3 ? [total / 2] : [LABEL_GAP, total / 2];
        const near = samples.some((p) => targets.some((s) => Math.abs(p.s - s) <= 2)
          && Math.hypot(p.x - placed.x, p.y - placed.y) <= 1.5);
        expect(near).toBe(true);
      }),
      { numRuns: 200 },
    );
  });

  // Regression: 09ec3796 標籤往遠離自己節點的方向展開，長標籤不會往回蓋住節點
  it("never covers its own subject end when nothing is in the way", async () => {
    await fc.assert(
      fc.property(pathArb, fc.boolean(), sizeArb, (path, nearTarget, size) => {
        const placed = placeEdgeLabel(path.d, { nearTarget, size });
        const [x0, y0, , , , , x3, y3] = path.curve;
        const anchor = nearTarget ? { x: x3, y: y3 } : { x: x0, y: y0 };
        const { rect } = placed;
        const inside = rect.x < anchor.x && anchor.x < rect.x + rect.w && rect.y < anchor.y && anchor.y < rect.y + rect.h;
        expect(inside).toBe(false);
      }),
    );
  });
});

describe("parsePath", () => {
  /* getBezierPath 用模板字串輸出座標；JS 對 1e21 以上才會印成 "1e+21"，畫布座標到不了 */
  const num = fc.oneof(
    fc.integer({ min: -100000, max: 100000 }),
    fc.double({ min: -1e6, max: 1e6, noNaN: true, noDefaultInfinity: true }),
  );

  it("reads back the eight numbers of any path in getBezierPath's format", async () => {
    await fc.assert(
      fc.property(fc.array(num, { minLength: 8, maxLength: 8 }), (n) => {
        const d = `M${n[0]},${n[1]} C${n[2]},${n[3]} ${n[4]},${n[5]} ${n[6]},${n[7]}`;
        expect(parsePath(d)).toEqual(n.map((v) => (Object.is(v, -0) ? 0 : v)));
      }),
    );
  });

  it("returns null instead of throwing for anything that is not such a path", async () => {
    await fc.assert(
      fc.property(fc.oneof(fc.anything(), fc.string({ maxLength: 20 })), (d) => {
        const parsed = parsePath(d);
        if (typeof d !== "string") expect(parsed).toBeNull();
        if (parsed !== null) expect(parsed).toHaveLength(8);
        expect(placeEdgeLabel(typeof d === "string" && parsed === null ? d : "M1", { nearTarget: false, size: { w: 10, h: 10 } })).toBeNull();
      }),
    );
  });
});
