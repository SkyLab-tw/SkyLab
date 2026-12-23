import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { uploadSequentially } from "./uploadSequentially";

describe("uploadSequentially properties", () => {
  it("uploads one file at a time in order, reports progress before each, and lists every failure in order", async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.scheduler(),
        fc.array(fc.record({ name: fc.string({ maxLength: 8 }), fails: fc.boolean(), sync: fc.boolean() }), { maxLength: 10 }),
        async (s, specs) => {
          const files = specs.map((spec, index) => ({ ...spec, index }));
          const events = [];
          let running = 0;
          let peak = 0;
          const upload = (file) => {
            events.push(["start", file.index]);
            if (file.fails && file.sync) throw new Error(`sync-${file.index}`);
            running += 1;
            /* 斷言不能寫在這裡：丟出來會被當成這個檔上傳失敗而吞掉 */
            peak = Math.max(peak, running);
            return s.schedule(Promise.resolve(), file.name).then(() => {
              running -= 1;
              if (file.fails) throw new Error(`async-${file.index}`);
            });
          };
          const result = await s.waitFor(uploadSequentially(files, upload, (p) => events.push(["progress", p.current, p.total])));

          expect(peak).toBeLessThanOrEqual(1);
          expect(events).toEqual(files.flatMap((file, i) => [["progress", i + 1, files.length], ["start", file.index]]));
          expect(result.failed).toEqual(files.filter((file) => file.fails).map((file) => file.name));
          const last = files.filter((file) => file.fails).at(-1);
          if (last) expect(result.lastError.message).toMatch(new RegExp(`-${last.index}$`));
          else expect(result.lastError).toBeNull();
        },
      ),
      { numRuns: 100 },
    );
  });
});
