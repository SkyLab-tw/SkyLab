import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { changedFields, normNumbers, pickNumbers } from "./quotaForm";

const KEYS = ["max_vms", "max_cpu", "max_memory_mb", "max_disk_gb", "ai_points_per_minute"];
/* 後端設定裡的數值：數字、數字字串、null 或沒有這一欄 */
const configValue = fc.oneof(fc.integer({ min: 0, max: 1_000_000 }), fc.integer({ min: 0, max: 1_000_000 }).map(String), fc.constant(null), fc.constant(undefined));
const config = fc.record(Object.fromEntries(KEYS.map((key) => [key, configValue])), { requiredKeys: [] });
/* 表單裡的值：老師打的字（數字、清空、打錯）或原本的數字 */
const formValue = fc.oneof(fc.integer({ min: 0, max: 1_000_000 }), fc.integer({ min: 0, max: 1_000_000 }).map(String), fc.constant(""), fc.constantFrom("abc", "1e", "--1"));
const form = fc.record(Object.fromEntries(KEYS.map((key) => [key, formValue])));

describe("quotaForm properties", () => {
  // Regression: f1f46d35 另一張卡存檔後重抓設定，原本沒改的表單也會被當成改過、未儲存的輸入被洗掉；沒動過就沒有要送的欄位
  it("finds nothing to save in a form that was just loaded from the settings", async () => {
    await fc.assert(
      fc.property(config, (settings) => {
        const baseline = pickNumbers(settings, KEYS);
        expect(changedFields(normNumbers(baseline, baseline, KEYS), baseline, KEYS)).toEqual({});
      }),
    );
  });

  // Regression: f1f46d35 兩張卡各自儲存、只送自己改過的欄位（後端 partial 更新）
  it("sends only keys of this card, and the partial update rebuilds the normalized form", async () => {
    await fc.assert(
      fc.property(config, form, (settings, edited) => {
        const baseline = pickNumbers(settings, KEYS);
        const normalized = normNumbers(edited, baseline, KEYS);
        const patch = changedFields(normalized, baseline, KEYS);
        for (const key of Object.keys(patch)) expect(KEYS).toContain(key);
        expect({ ...baseline, ...patch }).toEqual(normalized);
        for (const [key, value] of Object.entries(patch)) expect(value).not.toBe(baseline[key]);
      }),
    );
  });

  it("falls back to the saved value for a cleared or unreadable field", async () => {
    await fc.assert(
      fc.property(config, fc.constantFrom(...KEYS), fc.constantFrom("", "abc", "1e"), (settings, key, typed) => {
        const baseline = pickNumbers(settings, KEYS);
        const normalized = normNumbers({ ...baseline, [key]: typed }, baseline, KEYS);
        expect(normalized[key]).toBe(baseline[key]);
        expect(changedFields(normalized, baseline, KEYS)).toEqual({});
      }),
    );
  });

  it("reads every field of the settings as a finite number, treating missing ones as 0", async () => {
    await fc.assert(
      fc.property(fc.option(config, { nil: undefined }), (settings) => {
        const picked = pickNumbers(settings, KEYS);
        expect(Object.keys(picked)).toEqual(KEYS);
        for (const key of KEYS) {
          expect(Number.isFinite(picked[key])).toBe(true);
          if (settings?.[key] == null) expect(picked[key]).toBe(0);
        }
      }),
    );
  });

  it("is idempotent: normalizing a normalized form changes nothing", async () => {
    await fc.assert(
      fc.property(config, form, (settings, edited) => {
        const baseline = pickNumbers(settings, KEYS);
        const once = normNumbers(edited, baseline, KEYS);
        expect(normNumbers(once, baseline, KEYS)).toEqual(once);
      }),
    );
  });
});
