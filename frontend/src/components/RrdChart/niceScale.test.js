import { describe, expect, test } from "vitest";
import { niceTicks } from "./niceScale";

describe("niceTicks", () => {
  test("上限取整、刻度等距，最上面留至少一成空間", () => {
    /* 125405 × 1.3 直接取整會是 163027；這裡每格 40000 */
    expect(niceTicks(125405)).toEqual([0, 40000, 80000, 120000, 160000]);
    expect(niceTicks(9500)).toEqual([0, 3000, 6000, 9000, 12000]);
    expect(niceTicks(1000)).toEqual([0, 300, 600, 900, 1200]);
  });

  test("整數資料的刻度不出現小數", () => {
    expect(niceTicks(3)).toEqual([0, 1, 2, 3, 4]);
    expect(niceTicks(5)).toEqual([0, 2, 4, 6, 8]);
    expect(niceTicks(1)).toEqual([0, 1, 2, 3, 4]);
  });

  test("沒有資料或全是 0 時畫 0 到 4", () => {
    expect(niceTicks(0)).toEqual([0, 1, 2, 3, 4]);
    expect(niceTicks(Number.NaN)).toEqual([0, 1, 2, 3, 4]);
  });

  test("最大值一定落在最上面一格以內", () => {
    for (const max of [7, 42, 999, 1001, 48213, 163027, 2_500_000]) {
      const ticks = niceTicks(max);
      expect(ticks[ticks.length - 1]).toBeGreaterThanOrEqual(max);
      const steps = ticks.slice(1).map((tick, index) => tick - ticks[index]);
      expect(new Set(steps).size).toBe(1);
    }
  });

  test("不限整數時可以有小數間距", () => {
    expect(niceTicks(0.9, 4, { integer: false })).toEqual([0, 0.25, 0.5, 0.75, 1]);
  });
});
