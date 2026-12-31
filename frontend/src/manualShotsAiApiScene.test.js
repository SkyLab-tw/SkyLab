import { describe, expect, test } from "vitest";
import aiApiScene from "../../website/scripts/manual-shots/scenes/ai-api.mjs";

// The usage-records list now pages 10 at a time (USAGE_RECORD_PAGE_SIZE in
// AiApiPage.jsx), so a page only ever has 10 rows. A locator for an index
// past the last row waits for Playwright's default timeout and then throws,
// which is what made the s10 "Check your usage" section fail.
const PAGE_ROWS = 10;

class FakeLocator {
  constructor(kind, index = 0, total = 1) {
    this.kind = kind;
    this.index = index;
    this.total = total;
  }

  nth(index) {
    return new FakeLocator(this.kind, index, this.total);
  }

  first() {
    return new FakeLocator(this.kind, 0, this.total);
  }

  last() {
    return new FakeLocator(this.kind, this.total - 1, this.total);
  }

  locator() {
    return new FakeLocator(this.kind, this.index, this.total);
  }

  async count() {
    return this.total;
  }

  async boundingBox() {
    if (this.index >= this.total) {
      throw new Error(`Timeout 10000ms exceeded waiting for locator nth(${this.index})`);
    }
    if (this.kind === "rows") return { x: 336, y: 200 + this.index * 50, width: 1068, height: 40 };
    if (this.kind === "pager") return { x: 336, y: 750, width: 1068, height: 30 };
    return { x: 336, y: 100, width: 1068, height: 40 };
  }

  async evaluate() {}

  async scrollIntoViewIfNeeded() {}
}

function fakePage() {
  return {
    locator: (selector) => {
      if (selector.includes('aria-controls^="usage-record-"')) return new FakeLocator("rows", 0, PAGE_ROWS);
      if (selector.includes("ai-usage-records")) return new FakeLocator("pager", 0, 1);
      return new FakeLocator("generic", 0, 1);
    },
    getByText: () => new FakeLocator("generic", 0, 1),
    mouse: { move: async () => {} },
    waitForTimeout: async () => {},
    addStyleTag: async () => {},
  };
}

function fakeScene() {
  const shots = [];
  const s = {
    lang: "en",
    m: {},
    t: (en) => en,
    page: fakePage(),
    go: async () => {},
    click: async () => {},
    shot: async (n, _target, opts) => {
      shots.push({ n, crop: opts?.crop });
    },
    settle: async () => {},
  };
  return { s, shots };
}

describe("manual-shots ai-api s10 查看用量", () => {
  test("第 5 張截圖從畫面上最後一列裁切分頁列，不假設每頁 50 筆", async () => {
    const { s, shots } = fakeScene();
    // s10 is the tenth section (index 9). With only 10 rows on the page, any
    // hard-coded index past 9 (the old rows.nth(47)) makes boundingBox() throw.
    await expect(aiApiScene.sections[9](s)).resolves.toBeUndefined();
    const shot5 = shots.find((shot) => shot.n === 5);
    // Last row is index 9: y = 200 + 9 * 50, minus the -1 padTop in between().
    expect(shot5?.crop.y).toBe(200 + 9 * 50 - 1);
  });
});
