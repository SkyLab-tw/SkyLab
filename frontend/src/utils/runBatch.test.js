import { describe, expect, test, vi } from "vitest";
import { runBatch } from "./runBatch";

describe("runBatch", () => {
  test("同時最多 concurrency 筆，每做完一筆回報進度", async () => {
    let running = 0;
    let peak = 0;
    const onProgress = vi.fn();
    await runBatch([1, 2, 3, 4, 5], async () => {
      running += 1;
      peak = Math.max(peak, running);
      await new Promise((resolve) => setTimeout(resolve, 5));
      running -= 1;
    }, { concurrency: 2, onProgress });
    expect(peak).toBe(2);
    expect(onProgress).toHaveBeenCalledTimes(5);
    expect(onProgress).toHaveBeenLastCalledWith({ done: 5, total: 5 });
  });
});
