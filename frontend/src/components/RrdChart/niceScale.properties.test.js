import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { formatTokensAxis } from "../../pages/ai/aiFormat";
import { niceTicks } from "./niceScale";

/* 好讀的間距（尾數）：1、1.5、2、2.5、3、4、5、6、8 × 10 的次方 */
const NICE_MANTISSAS = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8];

function mantissa(step) {
  const magnitude = 10 ** Math.floor(Math.log10(step));
  return Number((step / magnitude).toPrecision(12));
}

function stepsOf(ticks) {
  return ticks.slice(1).map((tick, index) => tick - ticks[index]);
}

/* 圖上會遇到的資料最大值：從個位數到上億的 Tokens */
const dataMax = fc.double({ min: 0.001, max: 1e10, noNaN: true, noDefaultInfinity: true });
const intervals = fc.integer({ min: 1, max: 10 });

describe("niceTicks properties", () => {
  // Regression: ba69c919 原本上限是「最大值 × 1.3」，得到 163027 這種零頭、最上面一格跟其他格不等距
  it("always returns intervals + 1 evenly spaced ticks starting at 0 with a nice step", async () => {
    await fc.assert(
      fc.property(dataMax, intervals, fc.boolean(), (max, count, integer) => {
        const ticks = niceTicks(max, count, { integer });
        expect(ticks).toHaveLength(count + 1);
        expect(ticks[0]).toBe(0);
        const steps = stepsOf(ticks);
        const step = steps[0];
        expect(step).toBeGreaterThan(0);
        for (const value of steps) expect(value).toBeCloseTo(step, 6);
        // 每格的間距本身也是好讀的數，不是 40751.75 這種
        expect([...NICE_MANTISSAS, 10]).toContain(mantissa(step));
      }),
    );
  });

  // Regression: ba69c919 最上面一格要留至少一成的空間，線不會頂到圖框
  it("puts the top tick at least 10% above the data maximum", async () => {
    await fc.assert(
      fc.property(dataMax, intervals, fc.boolean(), (max, count, integer) => {
        const ticks = niceTicks(max, count, { integer });
        expect(ticks.at(-1)).toBeGreaterThanOrEqual(max * 1.1 * (1 - 1e-12));
      }),
    );
  });

  // Regression: ba69c919 整數資料（次數、Tokens）不出現 0.5、1.5 這種刻度
  it("only produces integer ticks in integer mode", async () => {
    await fc.assert(
      fc.property(dataMax, intervals, (max, count) => {
        for (const tick of niceTicks(max, count)) expect(Number.isInteger(tick)).toBe(true);
      }),
    );
  });

  it("picks the smallest nice step that leaves the headroom (no needlessly tall axis)", async () => {
    await fc.assert(
      fc.property(fc.double({ min: 1, max: 1e10, noNaN: true }), intervals, (max, count) => {
        // 不限整數時：比選中的間距小一號的好讀間距一定放不下 max × 1.1
        const ticks = niceTicks(max, count, { integer: false });
        const step = stepsOf(ticks)[0];
        const magnitude = 10 ** Math.floor(Math.log10(step));
        const candidates = [...NICE_MANTISSAS, 10].flatMap((m) => [m * magnitude, (m * magnitude) / 10]);
        const smaller = candidates.filter((candidate) => candidate < step * (1 - 1e-9));
        for (const candidate of smaller) {
          expect(candidate * count).toBeLessThan(max * 1.1 * (1 + 1e-9));
        }
      }),
    );
  });

  it("never lowers the top tick when the data maximum grows", async () => {
    await fc.assert(
      fc.property(dataMax, dataMax, intervals, fc.boolean(), (a, b, count, integer) => {
        const [low, high] = a <= b ? [a, b] : [b, a];
        expect(niceTicks(high, count, { integer }).at(-1)).toBeGreaterThanOrEqual(
          niceTicks(low, count, { integer }).at(-1),
        );
      }),
    );
  });

  it("falls back to 0..intervals for any missing, zero, negative or non-finite maximum", async () => {
    const empty = fc.oneof(
      fc.constantFrom(0, -0, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, null, undefined),
      fc.double({ max: 0, noNaN: true }),
      fc.string(),
    );
    await fc.assert(
      fc.property(empty, intervals, (max, count) => {
        expect(niceTicks(max, count)).toEqual(Array.from({ length: count + 1 }, (_, index) => index));
      }),
    );
  });

  // Regression: ba69c919 刻度改成 K／M 寫法；預設 4 格的刻度轉成文字後要能讀回原值，且不會兩格寫成同一個字
  it("labels every default tick with formatTokensAxis without losing precision", async () => {
    const parse = (label) => {
      const match = /^(\d+(?:\.\d)?)([KM]?)$/.exec(label);
      expect(match, label).not.toBeNull();
      return Number(match[1]) * { "": 1, K: 1_000, M: 1_000_000 }[match[2]];
    };
    await fc.assert(
      fc.property(fc.integer({ min: 1, max: 5_000_000_000 }), (max) => {
        const ticks = niceTicks(max);
        const labels = ticks.map(formatTokensAxis);
        expect(new Set(labels).size).toBe(labels.length);
        labels.forEach((label, index) => expect(parse(label)).toBe(ticks[index]));
      }),
    );
  });
});
