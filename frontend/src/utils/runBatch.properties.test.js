import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { runBatch } from "./runBatch";

/* 每一筆：成功或失敗、非同步或同步丟錯（沒包 async 的 task 也要接得住） */
const outcomeArb = fc.constantFrom("ok", "reject", "throwSync");

describe("runBatch properties", () => {
  it("returns one result per item in the original order, whatever order the calls finish in", async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.scheduler(),
        fc.array(outcomeArb, { maxLength: 12 }),
        fc.integer({ min: -2, max: 8 }),
        async (s, outcomes, concurrency) => {
          const items = outcomes.map((outcome, index) => ({ index, outcome }));
          let running = 0;
          let peak = 0;
          const started = [];
          const progress = [];
          const task = (item) => {
            started.push(item.index);
            if (item.outcome === "throwSync") throw new Error(`sync-${item.index}`);
            running += 1;
            peak = Math.max(peak, running);
            return s.schedule(Promise.resolve(), `item-${item.index}`).then(() => {
              running -= 1;
              if (item.outcome === "reject") throw new Error(`async-${item.index}`);
              return item.index * 10;
            });
          };
          const result = await s.waitFor(runBatch(items, task, { concurrency, onProgress: (p) => progress.push(p) }));

          const failedCount = outcomes.filter((outcome) => outcome !== "ok").length;
          expect(result).toMatchObject({ total: items.length, failed: failedCount, succeeded: items.length - failedCount });
          result.results.forEach((entry, index) => {
            expect(entry.item).toBe(items[index]);
            expect(entry.ok).toBe(items[index].outcome === "ok");
            if (entry.ok) expect(entry.value).toBe(index * 10);
            else expect(entry.error.message).toMatch(new RegExp(`-${index}$`));
          });
          /* 每筆只做一次，依原本順序開始；同時進行的筆數不超過上限（上限不到 1 時當 1） */
          expect(started).toEqual(items.map((item) => item.index));
          expect(peak).toBeLessThanOrEqual(Math.max(1, concurrency));
          expect(progress).toEqual(items.map((_, i) => ({ done: i + 1, total: items.length })));
        },
      ),
      { numRuns: 150 },
    );
  });

  it("keeps exactly min(concurrency, items) calls in flight until the queue runs dry", async () => {
    await fc.assert(
      fc.asyncProperty(fc.scheduler(), fc.integer({ min: 1, max: 12 }), fc.integer({ min: 1, max: 6 }), async (s, count, concurrency) => {
        let running = 0;
        const inFlight = [];
        const items = Array.from({ length: count }, (_, i) => i);
        const remainingAt = [];
        const task = (item) => {
          running += 1;
          inFlight.push(running);
          remainingAt.push(count - item - 1);
          return s.schedule(Promise.resolve(), `item-${item}`).then(() => { running -= 1; });
        };
        await s.waitFor(runBatch(items, task, { concurrency }));
        /* 前 min(c, n) 筆一起開始；之後每開始一筆，同時進行的筆數都回到上限 */
        const full = Math.min(concurrency, count);
        expect(Math.max(...inFlight)).toBe(full);
        inFlight.slice(full - 1).forEach((value) => expect(value).toBe(full));
        expect(remainingAt.at(-1)).toBe(0);
      }),
      { numRuns: 100 },
    );
  });
});
