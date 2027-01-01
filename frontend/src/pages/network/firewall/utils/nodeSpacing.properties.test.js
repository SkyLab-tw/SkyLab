/**
 * nodeSpacing 的性質測試（fast-check）：放下節點時保持間距的規則對任意版面都該成立。
 * 範例測試在 nodeSpacing.test.js。
 */

import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { NODE_GAP, applyMoves, makeRoomFor, nearestFreeSpot, settleDraggedNodes, settleDroppedNodes } from "./nodeSpacing";

/* 兩個範圍之間是否至少隔 gap（與被測模組同一個定義：剛好隔 gap 算夠） */
const spaced = (a, b, gap = NODE_GAP) => !(
  a.x < b.x + b.w + gap && b.x - gap < a.x + a.w
  && a.y < b.y + b.h + gap && b.y - gap < a.y + a.h
);

const rectArb = fc.record({
  x: fc.integer({ min: -500, max: 500 }),
  y: fc.integer({ min: -500, max: 500 }),
  w: fc.integer({ min: 20, max: 300 }),
  h: fc.integer({ min: 20, max: 200 }),
});

/* 拖曳座標是小數：相減再加回來可能差一個浮點最小位數，間距判斷要留容差 */
const decimalArb = fc.record({
  x: fc.double({ min: -500, max: 500, noNaN: true, noDefaultInfinity: true }),
  y: fc.double({ min: -500, max: 500, noNaN: true, noDefaultInfinity: true }),
  w: fc.double({ min: 20, max: 300, noNaN: true, noDefaultInfinity: true }),
  h: fc.double({ min: 20, max: 200, noNaN: true, noDefaultInfinity: true }),
});

const spacedWithinEpsilon = (a, b, gap = NODE_GAP) => !(
  a.x + 1e-6 < b.x + b.w + gap && b.x - gap + 1e-6 < a.x + a.w
  && a.y + 1e-6 < b.y + b.h + gap && b.y - gap + 1e-6 < a.y + a.h
);

const sizeOf = (node) => ({
  w: node.measured?.width ?? node.width ?? node.style?.width ?? 180,
  h: node.measured?.height ?? node.height ?? node.style?.height ?? 68,
});

/* 畫布節點：尺寸可能在 measured、width、style 任一處，或都沒有（用備援尺寸） */
const nodeArb = fc.record({
  x: fc.integer({ min: -400, max: 400 }),
  y: fc.integer({ min: -400, max: 400 }),
  w: fc.integer({ min: 40, max: 400 }),
  h: fc.integer({ min: 30, max: 200 }),
  sizeIn: fc.constantFrom("measured", "width", "style", "none"),
  layer: fc.constantFrom("", "", "group:a", "group:b"),
  hidden: fc.constantFrom(false, false, false, true),
});

function toNodes(specs) {
  return specs.map((s, i) => ({
    id: `n${i}`,
    type: "vm",
    position: { x: s.x, y: s.y },
    ...(s.sizeIn === "measured" ? { measured: { width: s.w, height: s.h } } : {}),
    ...(s.sizeIn === "width" ? { width: s.w, height: s.h } : {}),
    ...(s.sizeIn === "style" ? { style: { width: s.w, height: s.h } } : {}),
    ...(s.layer ? { parentId: s.layer } : {}),
    ...(s.hidden ? { hidden: true } : {}),
  }));
}

const rectOf = (node, moves) => ({ ...sizeOf(node), ...(moves.get(node.id) ?? node.position) });

describe("nearestFreeSpot", () => {
  it("returns null exactly when the spot is already free, otherwise a spot clear of every obstacle", async () => {
    await fc.assert(
      fc.property(rectArb, fc.array(rectArb, { maxLength: 6 }), fc.integer({ min: 0, max: 60 }), (rect, obstacles, gap) => {
        const spot = nearestFreeSpot(rect, obstacles, gap);
        const free = obstacles.every((o) => spaced(rect, o, gap));
        expect(spot === null).toBe(free);
        if (spot) for (const o of obstacles) expect(spaced({ ...rect, ...spot }, o, gap)).toBe(true);
      }),
    );
  });

  it("handles decimal coordinates: null exactly when free within floating-point tolerance, otherwise clear of every obstacle", async () => {
    await fc.assert(
      fc.property(decimalArb, fc.array(decimalArb, { maxLength: 6 }), fc.integer({ min: 0, max: 60 }), (rect, obstacles, gap) => {
        const spot = nearestFreeSpot(rect, obstacles, gap);
        const free = obstacles.every((o) => spacedWithinEpsilon(rect, o, gap));
        expect(spot === null).toBe(free);
        if (spot) for (const o of obstacles) expect(spacedWithinEpsilon({ ...rect, ...spot }, o, gap)).toBe(true);
      }),
    );
  });

  /* 說明裡的論證：最近的空位一定貼在某個障礙外推 gap 的邊上或交角。拿隨機的空位驗證沒有更近的 */
  it("is never farther away than any other free position", async () => {
    await fc.assert(
      fc.property(
        rectArb,
        fc.array(rectArb, { minLength: 1, maxLength: 6 }),
        fc.array(fc.record({ dx: fc.integer({ min: -700, max: 700 }), dy: fc.integer({ min: -700, max: 700 }) }), { minLength: 30, maxLength: 30 }),
        (rect, obstacles, probes) => {
          const spot = nearestFreeSpot(rect, obstacles);
          if (!spot) return;
          const best = Math.hypot(spot.x - rect.x, spot.y - rect.y);
          for (const { dx, dy } of probes) {
            const probe = { ...rect, x: rect.x + dx, y: rect.y + dy };
            if (obstacles.every((o) => spaced(probe, o))) {
              expect(Math.hypot(dx, dy)).toBeGreaterThanOrEqual(best - 1e-9);
            }
          }
        },
      ),
      { numRuns: 300 },
    );
  });
});

describe("settleDroppedNodes", () => {
  const sceneArb = fc.array(nodeArb, { minLength: 1, maxLength: 9 }).chain((specs) => fc.tuple(
    fc.constant(specs),
    fc.array(fc.boolean(), { minLength: specs.length, maxLength: specs.length }),
  ));

  it("only moves dropped, visible nodes and leaves each of them spaced from every visible node in its layer", async () => {
    await fc.assert(
      fc.property(sceneArb, ([specs, droppedFlags]) => {
        const nodes = toNodes(specs);
        const droppedIds = nodes.filter((_, i) => droppedFlags[i]).map((n) => n.id);
        const moves = settleDroppedNodes(nodes, droppedIds);
        for (const id of moves.keys()) {
          const node = nodes.find((n) => n.id === id);
          expect(droppedIds).toContain(id);
          expect(node.hidden).toBeFalsy();
        }
        const visible = nodes.filter((n) => !n.hidden);
        for (const a of visible.filter((n) => droppedIds.includes(n.id))) {
          for (const b of visible) {
            if (a === b || (a.parentId ?? "") !== (b.parentId ?? "")) continue;
            expect(spaced(rectOf(a, moves), rectOf(b, moves))).toBe(true);
          }
        }
      }),
      { numRuns: 300 },
    );
  });

  it("does not move a dropped node that already had enough room", async () => {
    await fc.assert(
      fc.property(sceneArb, ([specs]) => {
        const nodes = toNodes(specs).filter((n) => !n.hidden && !n.parentId);
        const [first, ...others] = nodes;
        if (!first) return;
        const moves = settleDroppedNodes(nodes, [first.id]);
        const free = others.every((o) => spaced(rectOf(first, new Map()), rectOf(o, new Map())));
        expect(moves.has(first.id)).toBe(!free);
      }),
    );
  });

  it("ignores nodes in other layers", async () => {
    await fc.assert(
      fc.property(sceneArb, fc.array(nodeArb, { maxLength: 5 }), ([specs, droppedFlags], strangers) => {
        const nodes = toNodes(specs).map((n) => ({ ...n, parentId: "group:a" }));
        const droppedIds = nodes.filter((_, i) => droppedFlags[i]).map((n) => n.id);
        const others = toNodes(strangers).map((n, i) => ({ ...n, id: `s${i}`, parentId: i % 2 ? "group:b" : undefined }));
        expect(settleDroppedNodes([...nodes, ...others], droppedIds)).toEqual(settleDroppedNodes(nodes, droppedIds));
      }),
    );
  });

  it("settleDraggedNodes uses the dragged positions and returns the dragged nodes at their settled spots", async () => {
    await fc.assert(
      fc.property(sceneArb, fc.array(fc.record({ x: fc.integer({ min: -400, max: 400 }), y: fc.integer({ min: -400, max: 400 }) }), { minLength: 9, maxLength: 9 }),
        ([specs, droppedFlags], finals) => {
          const canvas = toNodes(specs);
          const dragged = canvas.filter((_, i) => droppedFlags[i]).map((n, i) => ({ ...n, position: finals[i] }));
          const { moves, dragged: settled } = settleDraggedNodes(canvas, dragged);
          const current = canvas.map((n) => dragged.find((d) => d.id === n.id) ?? n);
          expect(moves).toEqual(settleDroppedNodes(current, dragged.map((d) => d.id)));
          expect(settled.map((n) => n.position)).toEqual(dragged.map((d) => moves.get(d.id) ?? d.position));
        }),
    );
  });
});

describe("makeRoomFor", () => {
  const sceneArb = fc.array(nodeArb, { minLength: 1, maxLength: 9 }).chain((specs) => fc.tuple(
    fc.constant(specs),
    fc.array(fc.boolean(), { minLength: specs.length, maxLength: specs.length }),
    fc.integer({ min: 0, max: 60 }),
  ));

  it("never moves fixed, child or hidden nodes and leaves no touched node too close to another", async () => {
    await fc.assert(
      fc.property(sceneArb, ([specs, fixedFlags, gap]) => {
        const nodes = toNodes(specs);
        const fixedIds = nodes.filter((_, i) => fixedFlags[i]).map((n) => n.id);
        const moves = makeRoomFor(nodes, fixedIds, { gap });
        const top = nodes.filter((n) => !n.parentId && !n.hidden);
        for (const id of moves.keys()) {
          expect(fixedIds).not.toContain(id);
          expect(top.some((n) => n.id === id)).toBe(true);
        }
        /* 固定的與被挪過的都「定下來」了：只要一對裡有一個定下來（而且不是兩個都固定），就要隔得開 */
        const settled = (n) => fixedIds.includes(n.id) || moves.has(n.id);
        for (const a of top) {
          for (const b of top) {
            if (a === b || !settled(a)) continue;
            if (fixedIds.includes(a.id) && fixedIds.includes(b.id)) continue;
            expect(spaced(rectOf(a, moves), rectOf(b, moves), gap)).toBe(true);
          }
        }
      }),
      { numRuns: 300 },
    );
  });
});

describe("applyMoves", () => {
  it("returns the same array when there is nothing to move and is idempotent otherwise", async () => {
    await fc.assert(
      fc.property(fc.array(nodeArb, { maxLength: 8 }), fc.array(fc.boolean(), { minLength: 8, maxLength: 8 }), (specs, pick) => {
        const nodes = toNodes(specs);
        expect(applyMoves(nodes, new Map())).toBe(nodes);
        const moves = new Map(nodes.filter((_, i) => pick[i]).map((n) => [n.id, { x: n.position.x + 7, y: n.position.y - 3 }]));
        const once = applyMoves(nodes, moves);
        expect(applyMoves(once, moves)).toEqual(once);
        once.forEach((node, i) => {
          if (!moves.has(node.id)) expect(node).toBe(nodes[i]);
          else expect(node.position).toEqual(moves.get(node.id));
        });
      }),
    );
  });
});
