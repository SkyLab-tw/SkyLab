import { describe, expect, test } from "vitest";

import { MAP_W, TREE, TREES } from "./campusArt";

describe("樹的位置(L-914)", () => {
  test("每棵樹的右緣都不超過地圖寬，剛好填滿容器時不會多出橫向捲軸", () => {
    const treeW = Math.max(...TREE.map((row) => row.length));
    for (const tree of TREES) {
      expect(tree.x + treeW).toBeLessThanOrEqual(MAP_W);
    }
  });
});
