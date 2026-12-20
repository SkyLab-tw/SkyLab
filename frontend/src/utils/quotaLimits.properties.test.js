import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { growthRange, quotaRemaining, sliderRange, sliderTicks, snapToRange } from "./quotaLimits";

/* 表單實際用到的三種欄位：CPU 1 核一格、記憶體 512 MB 一格、磁碟 1 GB 一格（下限依範本） */
const FIELDS = [
  { min: 1, max: 8, step: 1 },
  { min: 512, max: 32768, step: 512 },
  { min: 20, max: 500, step: 1 },
];

/* 任意整數格點的範圍：max 一定落在 min + k·step 上，與表單的常數一致 */
const alignedRange = fc
  .record({
    min: fc.integer({ min: 0, max: 4096 }),
    step: fc.integer({ min: 1, max: 1024 }),
    cells: fc.integer({ min: 0, max: 64 }),
  })
  .map(({ min, step, cells }) => ({ min, step, max: min + cells * step }));

/* 瀏覽器 <input type=number> 的 step 檢查：(value − min) / step 必須是整數 */
const passesStepCheck = (value, { min, step }) => {
  const ratio = (value - min) / step;
  return Math.abs(ratio - Math.round(ratio)) < 1e-9;
};

describe("quotaRemaining properties", () => {
  it("is total and never reports a negative remainder", async () => {
    const limit = fc.oneof(fc.integer({ min: -10, max: 100000 }), fc.constant(undefined), fc.constant(null));
    await fc.assert(
      fc.property(
        fc.oneof(
          fc.constant(null),
          fc.constant(undefined),
          fc.record(
            {
              used_cpu_cores: limit, used_memory_mb: limit, used_disk_gb: limit, used_instances: limit,
              quota: fc.option(fc.record({
                max_cpu_cores: limit, max_memory_mb: limit, max_disk_gb: limit, max_instances: limit,
              }), { nil: undefined }),
            },
            { requiredKeys: [] },
          ),
        ),
        (usage) => {
          const left = quotaRemaining(usage);
          expect(Object.keys(left).sort()).toEqual(["cores", "diskGb", "instances", "memoryMb"]);
          for (const value of Object.values(left)) {
            expect(value === null || (Number.isFinite(value) && value >= 0)).toBe(true);
          }
        },
      ),
    );
  });

  it("is null exactly when the limit is not positive, otherwise limit minus used", async () => {
    await fc.assert(
      fc.property(
        fc.integer({ min: -5, max: 64 }),
        fc.integer({ min: 0, max: 200 }),
        (max, used) => {
          const left = quotaRemaining({ used_cpu_cores: used, quota: { max_cpu_cores: max } }).cores;
          if (max <= 0) expect(left).toBeNull();
          else expect(left).toBe(Math.max(0, max - used));
        },
      ),
    );
  });
});

describe("sliderRange properties", () => {
  // Regression: db61bba3 申請表單的滑桿上限寫死，有配額的人可以拉到超過剩餘量，送出才被 409 擋下
  it("never lets the slider go past the remaining quota or the form's own limit", async () => {
    await fc.assert(
      fc.property(
        fc.constantFrom(...FIELDS),
        fc.integer({ min: 0, max: 70000 }),
        (field, remaining) => {
          const range = sliderRange({ ...field, remaining });
          expect(range.min).toBe(field.min);
          expect(range.max).toBeGreaterThanOrEqual(range.min);
          expect(range.max).toBeLessThanOrEqual(field.max);
          if (range.short) {
            expect(remaining).toBeLessThan(field.min);
            expect(range.max).toBe(field.min);
          } else {
            expect(range.max).toBeLessThanOrEqual(remaining);
          }
          expect(range.quotaCapped).toBe(range.max < field.max || range.short);
          /* 被配額壓低的上限要對齊步進，否則拉到底的值送出去不是合法的步進值 */
          expect(passesStepCheck(range.max, field)).toBe(true);
        },
      ),
    );
  });

  it("keeps the form's range when there is no quota and only narrows as the remainder shrinks", async () => {
    await fc.assert(
      fc.property(
        alignedRange,
        fc.integer({ min: 0, max: 80000 }),
        fc.integer({ min: 0, max: 80000 }),
        (field, a, b) => {
          expect(sliderRange({ ...field, remaining: null })).toEqual({
            min: field.min, max: field.max, quotaCapped: false, short: false,
          });
          const [low, high] = a <= b ? [a, b] : [b, a];
          expect(sliderRange({ ...field, remaining: low }).max)
            .toBeLessThanOrEqual(sliderRange({ ...field, remaining: high }).max);
        },
      ),
    );
  });

  // Regression: de1f76cb 範本／AI 帶入的值沒有對齊步進，數字框被瀏覽器判定無效，表單送不出去；
  // 這裡把「收斂 effect」的完整路徑（sliderRange → snapToRange）當成一個整體檢查
  it("settles any carried-in value onto a valid step inside the remaining quota", async () => {
    await fc.assert(
      fc.property(
        fc.constantFrom(...FIELDS),
        fc.integer({ min: 0, max: 70000 }),
        fc.double({ min: -1000, max: 100000, noNaN: true }),
        (field, remaining, carried) => {
          const range = sliderRange({ ...field, remaining });
          const value = snapToRange(carried, { ...range, step: field.step });
          expect(value).toBeGreaterThanOrEqual(range.min);
          expect(value).toBeLessThanOrEqual(range.max);
          if (!range.short) expect(value).toBeLessThanOrEqual(remaining);
          expect(passesStepCheck(value, field)).toBe(true);
        },
      ),
    );
  });
});

describe("growthRange properties", () => {
  // Regression: 8278e7e9 規格頁拉桿寫死 32 核／64 GB，學生可以送出注定被 409 擋下的調大申請
  it("caps growth at current plus remaining quota and always keeps the current value reachable", async () => {
    await fc.assert(
      fc.property(
        alignedRange,
        fc.integer({ min: 0, max: 200 }),
        fc.integer({ min: -2000, max: 80000 }),
        (field, extraCells, remaining) => {
          /* 目前值一定在下限以上、對齊步進，可能已經超過表單上限 */
          const current = field.min + extraCells * field.step;
          const range = growthRange({ ...field, current, remaining });
          expect(range.min).toBe(field.min);
          expect(range.max).toBeGreaterThanOrEqual(current);
          expect(range.max).toBeLessThanOrEqual(current + Math.max(0, remaining));
          expect(range.max).toBeLessThanOrEqual(Math.max(field.max, current));
          /* 增加的部分是整格；上限就是表單上限（或目前值）時例外 */
          if (range.quotaCapped) expect((range.max - current) % field.step).toBe(0);
          expect(range.exhausted).toBe(range.quotaCapped && range.max === current);
        },
      ),
    );
  });

  it("does not limit anything when there is no quota", async () => {
    await fc.assert(
      fc.property(alignedRange, fc.integer({ min: 0, max: 200 }), (field, extraCells) => {
        const current = field.min + extraCells * field.step;
        expect(growthRange({ ...field, current })).toEqual({
          min: field.min, max: Math.max(field.max, current), quotaCapped: false, exhausted: false,
        });
      }),
    );
  });
});

describe("snapToRange properties", () => {
  // Regression: 96474450 數字框每次按鍵就夾值；定稿函式要對任何打進來的數字都落在範圍內的步進上
  it("always lands inside the range on a step counted from min (or on max itself)", async () => {
    await fc.assert(
      fc.property(
        /* 下限與範圍最多三位小數（表單的下限是 1、512、0.5、範本磁碟大小）；snapToRange 用 toFixed(6) 去浮點雜訊，
           下限本身超過六位小數時（如 -1e-10）結果會被捨到格點外，那不是表單會遇到的值 */
        fc.record({
          min: fc.integer({ min: -100_000, max: 100_000 }).map((n) => n / 1000),
          span: fc.integer({ min: 0, max: 1_000_000 }).map((n) => n / 1000),
          step: fc.constantFrom(0.1, 0.25, 0.5, 1, 2, 3, 512),
        }),
        fc.double({ min: -1e6, max: 1e6, noNaN: true }),
        ({ min, span, step }, value) => {
          const max = min + span;
          const snapped = snapToRange(value, { min, max, step });
          expect(snapped).toBeGreaterThanOrEqual(min);
          expect(snapped).toBeLessThanOrEqual(max);
          expect(snapped === max || passesStepCheck(snapped, { min, step })).toBe(true);
          /* 夾值後最近的格點：離夾好的值不超過半格 */
          const clamped = Math.min(max, Math.max(min, value));
          expect(Math.abs(snapped - clamped)).toBeLessThanOrEqual(step / 2 + 1e-6);
        },
      ),
    );
  });

  it("is idempotent and monotonic", async () => {
    await fc.assert(
      fc.property(
        alignedRange,
        fc.double({ min: -1e5, max: 1e5, noNaN: true }),
        fc.double({ min: -1e5, max: 1e5, noNaN: true }),
        (range, a, b) => {
          const once = snapToRange(a, range);
          expect(snapToRange(once, range)).toBe(once);
          const [low, high] = a <= b ? [a, b] : [b, a];
          expect(snapToRange(low, range)).toBeLessThanOrEqual(snapToRange(high, range));
        },
      ),
    );
  });

  it("leaves values that are already valid untouched", async () => {
    await fc.assert(
      fc.property(alignedRange, fc.nat(), (range, k) => {
        const cells = (range.max - range.min) / range.step;
        const value = range.min + (k % (cells + 1)) * range.step;
        expect(snapToRange(value, range)).toBe(value);
      }),
    );
  });

  // Regression: de1f76cb 記憶體在表單裡存 MB、數字框顯示 GB（0.5 一格）；兩邊定稿的結果必須一致，
  // 否則 MB 欄位對齊了、GB 數字框仍可能是 0.9765625 這種被瀏覽器拒絕的值
  it("snaps memory the same way in MB (step 512) and in GB (step 0.5)", async () => {
    await fc.assert(
      fc.property(
        fc.integer({ min: 1, max: 64 }),
        fc.integer({ min: 0, max: 80000 }),
        (cellsAboveMin, mb) => {
          const mbRange = { min: 512, max: 512 + cellsAboveMin * 512, step: 512 };
          const gbRange = { min: mbRange.min / 1024, max: mbRange.max / 1024, step: 0.5 };
          const inMb = snapToRange(mb, mbRange);
          expect(inMb / 1024).toBe(snapToRange(mb / 1024, gbRange));
          expect(passesStepCheck(inMb / 1024, gbRange)).toBe(true);
        },
      ),
    );
  });
});

describe("sliderTicks properties", () => {
  it("ends on max at 100%, keeps every tick inside the range and away from the max label", async () => {
    await fc.assert(
      fc.property(
        fc.uniqueArray(fc.integer({ min: -50, max: 2000 }), { maxLength: 12 }).map((values) => values.sort((a, b) => a - b)),
        fc.integer({ min: 0, max: 1000 }),
        fc.integer({ min: 0, max: 1000 }),
        (candidates, min, span) => {
          const max = min + span;
          const ticks = sliderTicks(candidates, { min, max });
          const last = ticks.at(-1);
          if (max <= min) {
            expect(ticks).toEqual([{ value: min, label: String(min), left: 0 }]);
            return;
          }
          expect(last).toEqual({ value: max, label: String(max), left: 100 });
          for (const tick of ticks.slice(0, -1)) {
            expect(candidates).toContain(tick.value);
            expect(tick.value).toBeGreaterThanOrEqual(min);
            expect(max - tick.value).toBeGreaterThanOrEqual(span * 0.12);
            expect(tick.left).toBeGreaterThanOrEqual(0);
            expect(tick.left).toBeLessThan(100);
          }
          /* 排好序的候選刻度產生的刻度也是由左到右 */
          for (let i = 1; i < ticks.length; i += 1) {
            expect(ticks[i].left).toBeGreaterThan(ticks[i - 1].left);
          }
        },
      ),
    );
  });
});
