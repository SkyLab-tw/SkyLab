// @vitest-environment happy-dom
import { afterEach, describe, expect, test } from "vitest";
import { getPanelPosition } from "./UserGuide";

function setViewport(width, height) {
  Object.defineProperty(window, "innerWidth", { value: width, configurable: true });
  Object.defineProperty(window, "innerHeight", { value: height, configurable: true });
}

afterEach(() => {
  setViewport(1024, 768);
});

describe("getPanelPosition", () => {
  test("面板不蓋住頁首右側的目標", () => {
    setViewport(1440, 900);
    const target = { top: 30, left: 1300, right: 1380, bottom: 62, width: 80, height: 32 };
    const position = getPanelPosition(target);
    const panelRight = position.left + position.width;
    const overlaps = position.left < target.right && panelRight > target.left
      && position.top < target.bottom && position.top + 340 > target.top;
    expect(overlaps).toBe(false);
    expect(position.side).not.toBe("pinned");
  });

  test("目標在左下方時仍釘在右上角", () => {
    setViewport(1440, 900);
    const target = { top: 500, left: 60, right: 200, bottom: 540, width: 140, height: 40 };
    expect(getPanelPosition(target)).toMatchObject({ top: 16, side: "pinned" });
  });

  test("目標在右側中間時面板移到目標旁邊", () => {
    setViewport(1440, 900);
    const target = { top: 400, left: 1300, right: 1380, bottom: 440, width: 80, height: 40 };
    const position = getPanelPosition(target);
    const panelRight = position.left + position.width;
    const overlaps = position.left < target.right && panelRight > target.left
      && position.top < target.bottom && position.top + 340 > target.top;
    expect(overlaps).toBe(false);
  });

  test.each([
    [1440, 900],
    [1366, 768],
  ])("高目標在 %sx%s 時面板不超出視窗", (viewportWidth, viewportHeight) => {
    setViewport(viewportWidth, viewportHeight);
    const targets = [
      { top: 200, left: 300, right: 1380, bottom: 700, width: 1080, height: 500 },
      { top: 100, left: 300, right: 1380, bottom: 800, width: 1080, height: 700 },
      { top: 320, left: 300, right: 1380, bottom: 620, width: 1080, height: 300 },
    ];
    for (const target of targets) {
      const position = getPanelPosition(target);
      expect(position.top).toBeGreaterThanOrEqual(0);
      expect(position.top + 340).toBeLessThanOrEqual(viewportHeight);
    }
  });

  test.each([
    [1440, 900, { top: 200, left: 1300, right: 1380, bottom: 600, width: 80, height: 400 }],
    [1366, 768, { top: 200, left: 1200, right: 1340, bottom: 600, width: 140, height: 400 }],
  ])("目標在右側時面板放在目標左側 (%sx%s)", (viewportWidth, viewportHeight, target) => {
    setViewport(viewportWidth, viewportHeight);
    const position = getPanelPosition(target);
    expect(position.side).toBe("left");
    expect(position.left + position.width).toBeLessThanOrEqual(target.left);
    expect(position.top).toBeGreaterThanOrEqual(0);
    expect(position.top + 340).toBeLessThanOrEqual(viewportHeight);
  });

  test.each([
    [1440, 900],
    [1366, 768],
  ])("目標在左側時面板放在目標右側 (%sx%s)", (viewportWidth, viewportHeight) => {
    setViewport(viewportWidth, viewportHeight);
    const target = { top: 100, left: 60, right: 200, bottom: 600, width: 140, height: 500 };
    const position = getPanelPosition(target);
    expect(position.side).toBe("right");
    expect(position.left).toBeGreaterThanOrEqual(target.right);
    expect(position.top).toBeGreaterThanOrEqual(0);
    expect(position.top + 340).toBeLessThanOrEqual(viewportHeight);
  });
});
