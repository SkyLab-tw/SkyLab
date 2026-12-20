import * as fc from "fast-check";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createRubricAnalysisAutosave } from "./rubricAnalysisAutosave";

afterEach(() => {
  vi.useRealTimers();
});

/* 每次 save 的結果依序取用：ok、一般失敗（網路斷了、500）、409 版本衝突；用完之後都成功 */
const outcomeArb = fc.constantFrom("ok", "fail", "conflict");

/* 使用者的操作：打字（排一份新內容）、時間過去、按 flush、按重試 */
const actionArb = fc.oneof(
  { weight: 3, arbitrary: fc.constant({ type: "edit" }) },
  { weight: 3, arbitrary: fc.record({ type: fc.constant("wait"), ms: fc.constantFrom(0, 100, 650, 2_000, 5_000, 15_000, 30_000) }) },
  { weight: 1, arbitrary: fc.constant({ type: "flush" }) },
  { weight: 1, arbitrary: fc.constant({ type: "retry" }) },
);

function harness(outcomes) {
  const queue = [...outcomes];
  const calls = [];
  const saved = [];
  const counter = { inFlight: 0, peak: 0, conflicts: 0 };
  const save = (value) => {
    calls.push(value);
    counter.inFlight += 1;
    counter.peak = Math.max(counter.peak, counter.inFlight);
    const outcome = queue.shift() ?? "ok";
    return Promise.resolve().then(() => {
      counter.inFlight -= 1;
      if (outcome === "ok") {
        saved.push(value);
        return;
      }
      if (outcome === "conflict") {
        counter.conflicts += 1;
        throw Object.assign(new Error("conflict"), { status: 409 });
      }
      throw Object.assign(new Error("network"), { status: 503 });
    });
  };
  return { queue, calls, saved, counter, save };
}

async function play(autosave, actions) {
  let version = 0;
  const running = [];
  for (const action of actions) {
    if (action.type === "edit") {
      version += 1;
      autosave.schedule({ version });
    } else if (action.type === "wait") {
      await vi.advanceTimersByTimeAsync(action.ms);
    } else if (action.type === "flush") {
      running.push(autosave.flush());
    } else {
      running.push(autosave.retry());
    }
  }
  await Promise.all(running);
  return version;
}

describe("createRubricAnalysisAutosave properties", () => {
  // Regression: f287487e 409 以外的儲存失敗會丟掉排隊中的修改；改成保留最新一份、標成未儲存並重試
  it("never loses the latest edit to an ordinary failure: once saving works again it ends up saved", async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.array(fc.constantFrom("ok", "fail"), { maxLength: 12 }),
        fc.array(actionArb, { minLength: 1, maxLength: 25 }),
        async (outcomes, actions) => {
          vi.useFakeTimers();
          const h = harness(outcomes);
          const autosave = createRubricAnalysisAutosave({ save: h.save, retryDelays: [2_000, 5_000, 15_000] });
          const latest = await play(autosave, actions);
          /* 之後一律成功：按一次重試，等所有計時器跑完 */
          h.queue.length = 0;
          await autosave.retry();
          await vi.runAllTimersAsync();
          vi.useRealTimers();

          if (latest > 0) expect(h.saved.at(-1)).toEqual({ version: latest });
          expect(autosave.hasUnsaved()).toBe(false);
          expect(autosave.isPending()).toBe(false);
          expect(autosave.getStatus()).toEqual({ unsaved: false, saving: false, error: null, autoRetryScheduled: false });
        },
      ),
      { numRuns: 150 },
    );
  });

  it("saves one version at a time and never saves an older version after a newer one", async () => {
    await fc.assert(
      fc.asyncProperty(fc.array(outcomeArb, { maxLength: 12 }), fc.array(actionArb, { maxLength: 25 }), async (outcomes, actions) => {
        vi.useFakeTimers();
        const h = harness(outcomes);
        const autosave = createRubricAnalysisAutosave({ save: h.save, retryDelays: [2_000, 5_000, 15_000] });
        await play(autosave, actions);
        await vi.runAllTimersAsync();
        vi.useRealTimers();

        expect(h.counter.peak).toBeLessThanOrEqual(1);
        const versions = h.calls.map((value) => value.version);
        for (let i = 1; i < versions.length; i += 1) expect(versions[i]).toBeGreaterThanOrEqual(versions[i - 1]);
      }),
      { numRuns: 150 },
    );
  });

  // Regression: 21022604 待更新判定要以「即將保存的版本」為基準；保存中時 pendingValue 讀不到內容，
  // 待更新標記外溢到沒編輯的檢查項目。沒有版本衝突時，pendingValue 只會是最新一份內容；
  // 讀到 null 時最新那份一定已經存好（flush 存完後殘留的 debounce 計時器會讓 isPending() 多亮一下，不影響這條）
  it("exposes only the newest edit as pendingValue, and null only once that edit is saved", async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.array(fc.constantFrom("ok", "fail"), { maxLength: 12 }),
        fc.array(actionArb, { minLength: 1, maxLength: 25 }),
        async (outcomes, actions) => {
          vi.useFakeTimers();
          const h = harness(outcomes);
          const autosave = createRubricAnalysisAutosave({ save: h.save, retryDelays: [2_000, 5_000, 15_000] });
          let version = 0;
          const running = [];
          const check = () => {
            const value = autosave.pendingValue();
            if (value === null) {
              if (version > 0) expect(h.saved.at(-1)).toEqual({ version });
              expect(autosave.hasUnsaved()).toBe(false);
            } else {
              expect(value).toEqual({ version });
            }
          };
          for (const action of actions) {
            if (action.type === "edit") {
              version += 1;
              autosave.schedule({ version });
            } else if (action.type === "wait") {
              await vi.advanceTimersByTimeAsync(action.ms);
            } else {
              running.push(action.type === "flush" ? autosave.flush() : autosave.retry());
              /* 送出的那一刻（save 已經呼叫、還沒回來）也要讀得到 */
              check();
              await Promise.resolve();
            }
            check();
          }
          await Promise.all(running);
          check();
          vi.useRealTimers();
        },
      ),
      { numRuns: 150 },
    );
  });

  it("keeps the edit marked unsaved and pending while an ordinary failure is not yet recovered", async () => {
    await fc.assert(
      fc.asyncProperty(fc.integer({ min: 1, max: 6 }), async (failures) => {
        vi.useFakeTimers();
        const h = harness(Array.from({ length: failures }, () => "fail"));
        /* 不自動重試：失敗之後狀態要停在「未儲存」，背景重抓才不會蓋掉畫面上的修改 */
        const autosave = createRubricAnalysisAutosave({ save: h.save, retryDelays: [] });
        autosave.schedule({ version: 1 });
        for (let i = 0; i < failures; i += 1) {
          expect(await autosave.flush()).toBe(false);
          expect(autosave.hasUnsaved()).toBe(true);
          expect(autosave.isPending()).toBe(true);
          expect(autosave.pendingValue()).toEqual({ version: 1 });
        }
        expect(await autosave.flush()).toBe(true);
        expect(autosave.hasUnsaved()).toBe(false);
        expect(h.saved).toEqual([{ version: 1 }]);
        vi.useRealTimers();
      }),
    );
  });

  it("drops the queued edit on a conflict and saves nothing more until the next edit", async () => {
    await fc.assert(
      fc.asyncProperty(fc.integer({ min: 1, max: 5 }), async (edits) => {
        vi.useFakeTimers();
        const h = harness(["conflict"]);
        const autosave = createRubricAnalysisAutosave({ save: h.save });
        for (let v = 1; v <= edits; v += 1) autosave.schedule({ version: v });
        expect(await autosave.flush()).toBe(false);
        await vi.runAllTimersAsync();
        expect(h.calls).toEqual([{ version: edits }]);
        expect(autosave.isPending()).toBe(false);
        expect(autosave.hasUnsaved()).toBe(false);
        vi.useRealTimers();
      }),
    );
  });
});
