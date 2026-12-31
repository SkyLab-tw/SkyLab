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
});
