// @vitest-environment happy-dom
import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  ANCHOR_GAP,
  EDGE_MARGIN,
  anchorLayer,
  computeFittedPosition,
  computePosition,
  computeSidePosition,
  isAnchorOffscreen,
} from "./anchoredMenuPosition";

/* 視窗與錨點：錨點在視窗內（選單只在錨點看得到時才開） */
const viewport = fc.record({ width: fc.integer({ min: 320, max: 2560 }), height: fc.integer({ min: 320, max: 1600 }) });
const scene = viewport.chain((vp) =>
  fc
    .record({
      top: fc.integer({ min: 0, max: vp.height - 1 }),
      height: fc.integer({ min: 1, max: 80 }),
      left: fc.integer({ min: 0, max: vp.width - 1 }),
      width: fc.integer({ min: 1, max: 900 }),
      menuHeight: fc.integer({ min: 0, max: 1200 }),
      menuWidth: fc.integer({ min: 40, max: 600 }),
      align: fc.constantFrom("left", "right"),
    })
    .map(({ top, height, left, width, ...menu }) => ({
      viewport: vp,
      rect: { top, bottom: Math.min(top + height, vp.height), left, right: Math.min(left + width, vp.width) },
      ...menu,
    })),
);

const fitsVertically = ({ viewport: vp, menuHeight }) => menuHeight <= vp.height - 2 * EDGE_MARGIN;
const fitsHorizontally = ({ viewport: vp, menuWidth }) => menuWidth <= vp.width - 2 * EDGE_MARGIN;

describe("computePosition properties", () => {
  it("keeps any menu that fits the viewport fully inside the edge margins", async () => {
    await fc.assert(
      fc.property(scene, (s) => {
        const { top, left } = computePosition(s.rect, s.menuHeight, s.viewport, s.menuWidth, s.align);
        expect(top).toBeGreaterThanOrEqual(EDGE_MARGIN);
        expect(left).toBeGreaterThanOrEqual(EDGE_MARGIN);
        if (fitsVertically(s)) expect(top + s.menuHeight).toBeLessThanOrEqual(s.viewport.height - EDGE_MARGIN);
        if (fitsHorizontally(s)) expect(left + s.menuWidth).toBeLessThanOrEqual(s.viewport.width - EDGE_MARGIN);
      }),
    );
  });

  it("does not cover the anchor when the chosen side has room", async () => {
    await fc.assert(
      fc.property(scene, (s) => {
        const { top, openUp } = computePosition(s.rect, s.menuHeight, s.viewport, s.menuWidth, s.align);
        const below = s.viewport.height - s.rect.bottom - EDGE_MARGIN;
        const above = s.rect.top - EDGE_MARGIN;
        if (!openUp && below >= s.menuHeight + ANCHOR_GAP) expect(top).toBeGreaterThanOrEqual(s.rect.bottom + ANCHOR_GAP);
        if (openUp && above >= s.menuHeight + ANCHOR_GAP) expect(top + s.menuHeight).toBeLessThanOrEqual(s.rect.top - ANCHOR_GAP);
      }),
    );
  });

  it("only flips upward when below is too small and above is roomier", async () => {
    await fc.assert(
      fc.property(scene, (s) => {
        const { openUp } = computePosition(s.rect, s.menuHeight, s.viewport, s.menuWidth, s.align);
        const below = s.viewport.height - s.rect.bottom - EDGE_MARGIN;
        const above = s.rect.top - EDGE_MARGIN;
        if (below >= s.menuHeight + ANCHOR_GAP) expect(openUp).toBe(false);
        if (openUp) expect(above).toBeGreaterThan(below);
      }),
    );
  });

  it("aligns the chosen edge with the anchor whenever that stays on screen", async () => {
    await fc.assert(
      fc.property(scene, (s) => {
        const { left } = computePosition(s.rect, s.menuHeight, s.viewport, s.menuWidth, s.align);
        const wanted = s.align === "left" ? s.rect.left : s.rect.right - s.menuWidth;
        if (wanted >= EDGE_MARGIN && wanted + s.menuWidth <= s.viewport.width - EDGE_MARGIN) expect(left).toBe(wanted);
      }),
    );
  });
});

describe("computeFittedPosition properties", () => {
  /* 長清單放不下時縮高、在清單內捲動，不往上推（那會蓋住觸發鈕） */
  it("never overlaps the anchor and stays inside the viewport margins", async () => {
    await fc.assert(
      fc.property(scene, (s) => {
        const { top, maxHeight, openUp } = computeFittedPosition(s.rect, s.menuHeight, s.viewport, s.menuWidth, s.align);
        expect(maxHeight).toBeGreaterThanOrEqual(0);
        expect(maxHeight).toBeLessThanOrEqual(s.menuHeight);
        if (openUp) {
          expect(top + maxHeight).toBe(s.rect.top - ANCHOR_GAP);
          expect(top).toBeGreaterThanOrEqual(EDGE_MARGIN);
        } else {
          expect(top).toBe(s.rect.bottom + ANCHOR_GAP);
          if (maxHeight > 0) expect(top + maxHeight).toBeLessThanOrEqual(s.viewport.height - EDGE_MARGIN);
        }
      }),
    );
  });

  it("shows the whole list whenever the chosen side has room for it", async () => {
    await fc.assert(
      fc.property(scene, (s) => {
        const below = s.viewport.height - s.rect.bottom - ANCHOR_GAP - EDGE_MARGIN;
        const above = s.rect.top - ANCHOR_GAP - EDGE_MARGIN;
        const { maxHeight } = computeFittedPosition(s.rect, s.menuHeight, s.viewport, s.menuWidth, s.align);
        if (below >= s.menuHeight || above >= s.menuHeight) expect(maxHeight).toBe(s.menuHeight);
        else expect(maxHeight).toBe(Math.max(0, Math.max(below, above)));
      }),
    );
  });

  it("uses the same direction rule as computePosition", async () => {
    await fc.assert(
      fc.property(scene, (s) => {
        /* computeFittedPosition 的空間已扣掉間距；把 menuHeight 換成「含間距」再比，兩邊要同一個方向 */
        const fitted = computeFittedPosition(s.rect, s.menuHeight, s.viewport, s.menuWidth, s.align);
        const plain = computePosition(s.rect, s.menuHeight, s.viewport, s.menuWidth, s.align);
        expect(fitted.openUp).toBe(plain.openUp);
        expect(fitted.left).toBe(plain.left);
      }),
    );
  });
});

describe("computeSidePosition properties", () => {
  const sideScene = scene.chain((s) => fc.record({ s: fc.constant(s), edge: fc.integer({ min: 0, max: s.viewport.width }), fit: fc.boolean() }));

  it("keeps the menu inside the viewport and grows upward from the trigger's bottom edge", async () => {
    await fc.assert(
      fc.property(sideScene, ({ s, edge, fit }) => {
        const pos = computeSidePosition(s.rect, edge, s.menuHeight, s.viewport, s.menuWidth, fit);
        const height = fit ? pos.maxHeight : s.menuHeight;
        expect(pos.openUp).toBe(true);
        expect(pos.top).toBeGreaterThanOrEqual(EDGE_MARGIN);
        expect(pos.left).toBeGreaterThanOrEqual(EDGE_MARGIN);
        if (fit) {
          expect(pos.maxHeight).toBeLessThanOrEqual(s.menuHeight);
          // 縮高的清單底緣對齊觸發鈕，不超出視窗
          expect(pos.top + height).toBeLessThanOrEqual(s.viewport.height);
          if (s.rect.bottom >= EDGE_MARGIN && s.rect.bottom <= s.viewport.height - EDGE_MARGIN) {
            expect(pos.top + height).toBe(s.rect.bottom);
          }
        } else {
          expect(pos).not.toHaveProperty("maxHeight");
          if (height <= s.rect.bottom - EDGE_MARGIN && s.rect.bottom <= s.viewport.height - EDGE_MARGIN) {
            expect(pos.top + height).toBe(s.rect.bottom);
          }
        }
        if (fitsHorizontally(s) && edge + ANCHOR_GAP + s.menuWidth <= s.viewport.width - EDGE_MARGIN && edge + ANCHOR_GAP >= EDGE_MARGIN) {
          expect(pos.left).toBe(edge + ANCHOR_GAP);
        }
      }),
    );
  });
});

describe("isAnchorOffscreen properties", () => {
  it("is true exactly when no part of the anchor is within the viewport height", async () => {
    await fc.assert(
      fc.property(fc.integer({ min: -3000, max: 3000 }), fc.integer({ min: 0, max: 200 }), viewport, (top, height, vp) => {
        const rect = { top, bottom: top + height, left: 0, right: 10 };
        const visible = rect.bottom >= 0 && rect.top <= vp.height;
        expect(isAnchorOffscreen(rect, vp)).toBe(!visible);
      }),
    );
  });
});

describe("anchorLayer properties", () => {
  const zIndex = fc.oneof(fc.constant("auto"), fc.constant(""), fc.integer({ min: -5, max: 5000 }).map(String));

  // Regression: 43d18333 對話框（300）、AI 助手（2000）裡打開的選單被畫在後面；要取祖先裡最大的數字 z-index
  it("returns the largest numeric z-index among the ancestors below body, or null when there is none", async () => {
    await fc.assert(
      fc.property(fc.array(zIndex, { minLength: 1, maxLength: 8 }), zIndex, (chain, bodyZ) => {
        // chain[0] 是最外層，最後一個是錨點本身
        const elements = chain.map((value) => {
          const element = document.createElement("div");
          element.style.zIndex = value;
          return element;
        });
        elements.reduce((parent, child) => {
          parent.append(child);
          return child;
        });
        document.body.style.zIndex = bodyZ;
        document.body.append(elements[0]);
        try {
          const numeric = chain.filter((value) => /^-?\d+$/.test(value)).map(Number);
          expect(anchorLayer(elements.at(-1))).toBe(numeric.length ? Math.max(...numeric) : null);
        } finally {
          elements[0].remove();
          document.body.style.zIndex = "";
        }
      }),
      { numRuns: 60 },
    );
  });
});
