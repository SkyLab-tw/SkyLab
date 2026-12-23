import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { TERMINAL_STATUSES, diffJobSnapshot, jobTouchedAt } from "./jobSnapshotDiff";

const TERMINAL = [...TERMINAL_STATUSES];
const START = Date.UTC(2026, 8, 9);

/* 伺服器上的一段時間：建立任務、任務結束、還在跑的任務更新進度、瀏覽器收到一份快照。
   每個事件的伺服器時間都比前一個晚（毫秒），終態不再改變。 */
const step = fc.oneof(
  fc.record({ kind: fc.constant("create"), status: fc.constantFrom("pending", "running") }),
  fc.record({ kind: fc.constant("finish"), pick: fc.nat(), status: fc.constantFrom(...TERMINAL) }),
  fc.record({ kind: fc.constant("touch"), pick: fc.nat() }),
  fc.record({ kind: fc.constant("snapshot") }),
);
const timeline = fc.tuple(fc.array(step, { maxLength: 40 }), fc.array(fc.integer({ min: 1, max: 5_000 }), { minLength: 40, maxLength: 40 }));

function simulate(steps, gaps) {
  const jobs = new Map();
  let now = START;
  let nextId = 1;
  const snapshots = [];
  const finishedAt = new Map();
  steps.forEach((event, index) => {
    now += gaps[index];
    const iso = new Date(now).toISOString();
    if (event.kind === "create") {
      const id = `job-${nextId++}`;
      jobs.set(id, { id, status: event.status, created_at: iso, updated_at: iso, completed_at: null });
      return;
    }
    if (event.kind === "snapshot") {
      snapshots.push({ items: [...jobs.values()].map((job) => ({ ...job })), index });
      return;
    }
    const open = [...jobs.values()].filter((job) => !TERMINAL_STATUSES.has(job.status));
    if (!open.length) return;
    const job = open[event.pick % open.length];
    if (event.kind === "finish") {
      Object.assign(job, { status: event.status, updated_at: iso, completed_at: iso });
      finishedAt.set(job.id, index);
    } else {
      job.updated_at = iso;
    }
  });
  return { snapshots, finishedAt };
}

describe("diffJobSnapshot properties", () => {
  // Regression: fdba54c0 兩次推送之間就建立並完成的任務（範本轉換、刪除常在 3 秒內結束）原本永遠看不到、不會通知
  it("notifies every job that finishes after the first snapshot exactly once, and none that finished before", async () => {
    await fc.assert(
      fc.property(timeline, ([steps, gaps]) => {
        const { snapshots, finishedAt } = simulate(steps, gaps);
        if (!snapshots.length) return;
        let baseline = null;
        const notified = [];
        for (const { items } of snapshots) {
          const result = diffJobSnapshot(items, baseline);
          notified.push(...result.transitions.map((job) => job.id));
          baseline = result.baseline;
        }
        const firstAt = snapshots[0].index;
        const lastAt = snapshots.at(-1).index;
        const expected = [...finishedAt].filter(([, at]) => at > firstAt && at < lastAt).map(([id]) => id);
        expect([...notified].sort()).toEqual([...expected].sort());
      }),
    );
  });

  it("never notifies on the first snapshot, whatever it contains", async () => {
    const job = fc.record({
      id: fc.string(),
      status: fc.constantFrom(...TERMINAL, "running", "pending"),
      updated_at: fc.option(fc.date({ noInvalidDate: true }).map((date) => date.toISOString()), { nil: undefined }),
    });
    await fc.assert(
      fc.property(fc.array(job, { maxLength: 10 }), fc.constantFrom(null, undefined), (items, first) => {
        expect(diffJobSnapshot(items, first).transitions).toEqual([]);
      }),
    );
  });

  it("finds nothing new when the same snapshot arrives twice", async () => {
    await fc.assert(
      fc.property(timeline, ([steps, gaps]) => {
        const { snapshots } = simulate([...steps, { kind: "snapshot" }], [...gaps, 1]);
        let baseline = null;
        for (const { items } of snapshots) {
          baseline = diffJobSnapshot(items, baseline).baseline;
          expect(diffJobSnapshot(items, baseline).transitions).toEqual([]);
        }
      }),
    );
  });

  it("keeps a high-water mark that never goes back and covers every job it has seen", async () => {
    await fc.assert(
      fc.property(timeline, ([steps, gaps]) => {
        const { snapshots } = simulate(steps, gaps);
        let baseline = null;
        let previous = 0;
        for (const { items } of snapshots) {
          baseline = diffJobSnapshot(items, baseline).baseline;
          expect(baseline.highWater).toBeGreaterThanOrEqual(previous);
          for (const job of items) expect(baseline.highWater).toBeGreaterThanOrEqual(jobTouchedAt(job));
          previous = baseline.highWater;
        }
      }),
    );
  });

  it("only reports terminal jobs from the current snapshot, in snapshot order", async () => {
    await fc.assert(
      fc.property(timeline, ([steps, gaps]) => {
        const { snapshots } = simulate(steps, gaps);
        let baseline = null;
        for (const { items } of snapshots) {
          const result = diffJobSnapshot(items, baseline);
          for (const job of result.transitions) expect(TERMINAL_STATUSES.has(job.status)).toBe(true);
          const order = result.transitions.map((job) => items.indexOf(job));
          expect(order.every((position) => position >= 0)).toBe(true);
          expect(order).toEqual([...order].sort((a, b) => a - b));
          baseline = result.baseline;
        }
      }),
    );
  });
});

describe("jobTouchedAt properties", () => {
  it("never returns NaN and picks the later of updated_at and completed_at", async () => {
    const stamp = fc.oneof(
      fc.date({ min: new Date(0), max: new Date(Date.UTC(2100, 0, 1)), noInvalidDate: true }).map((date) => date.toISOString()),
      fc.constantFrom(null, undefined, "", "not a date"),
      fc.string(),
    );
    await fc.assert(
      fc.property(stamp, stamp, (updated, completed) => {
        const touched = jobTouchedAt({ updated_at: updated, completed_at: completed });
        expect(Number.isNaN(touched)).toBe(false);
        expect(touched).toBeGreaterThanOrEqual(jobTouchedAt({ updated_at: updated }));
        expect(touched).toBeGreaterThanOrEqual(jobTouchedAt({ completed_at: completed }));
      }),
    );
  });
});
