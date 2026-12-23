/**
 * intents 的性質測試（fast-check）：三個入口帶進來的初始值推導成意圖與兩端的規則。
 * 範例測試在 intents.test.js。
 */

import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { INTENT, INTENT_META, INTENT_ORDER, INTERNET_KEY, deriveInitialState, endsOf, isVmKey } from "./intents";

const vmKeyArb = fc.integer({ min: 100, max: 999999 }).map(String);
/* 拉線的一端：網際網路、某台機器，或呼叫端沒給（undefined／空字串／null） */
const endArb = fc.oneof(fc.constant(INTERNET_KEY), vmKeyArb, fc.constantFrom(undefined, "", null));

const inputArb = fc.record({
  initialSource: endArb,
  initialTarget: endArb,
  initialTab: fc.constantFrom(undefined, "rule", "inbound"),
  fixedKey: fc.option(vmKeyArb, { nil: null }),
  editing: fc.boolean(),
});

describe("deriveInitialState", () => {
  /* 拓撲頁拉線：兩端都給、而且不是同一台時，直接決定意圖，送出的方向跟拉線的方向一樣 */
  it("turns any valid drag into an intent whose ends are exactly the dragged ends", async () => {
    await fc.assert(
      fc.property(fc.oneof(fc.constant(INTERNET_KEY), vmKeyArb), fc.oneof(fc.constant(INTERNET_KEY), vmKeyArb), (source, target) => {
        const state = deriveInitialState({ initialSource: source, initialTarget: target });
        const sameEnd = source === target;
        if (sameEnd) {
          expect(state.intent).toBeNull();
          return;
        }
        expect(state.intent).not.toBeNull();
        expect(endsOf(state.intent, state)).toEqual({ sourceKey: source, targetKey: target });
      }),
    );
  });

  it("never puts the internet into a machine field and never pairs a machine with itself", async () => {
    await fc.assert(
      fc.property(inputArb, (input) => {
        const state = deriveInitialState(input);
        for (const key of [state.vmKey, state.peerSourceKey, state.peerTargetKey]) {
          expect(key === "" || isVmKey(key)).toBe(true);
        }
        if (state.peerSourceKey !== "") expect(state.peerTargetKey).not.toBe(state.peerSourceKey);
        expect(state.intent === null || INTENT_ORDER.includes(state.intent)).toBe(true);
      }),
    );
  });

  /* 鎖定機器的入口（資源詳情、規則面板）：機器欄位一律是它，互通時它固定當來源 */
  it("locks the machine to fixedKey whenever no drag ends are given", async () => {
    await fc.assert(
      fc.property(vmKeyArb, fc.constantFrom(undefined, "rule"), fc.boolean(), (fixedKey, initialTab, editing) => {
        const state = deriveInitialState({ fixedKey, initialTab, editing });
        expect(state.vmKey).toBe(fixedKey);
        expect(state.peerSourceKey).toBe(fixedKey);
        expect(state.peerTargetKey).toBe("");
        if (editing) expect(state.intent).toBe(INTENT.PUBLISH);
        else expect(state.intent).toBe(initialTab === "rule" ? INTENT.RULE : null);
      }),
    );
  });

  it("keeps the locked machine as one of the ends when it is also one of the dragged ends", async () => {
    await fc.assert(
      fc.property(vmKeyArb, fc.oneof(fc.constant(INTERNET_KEY), vmKeyArb), fc.boolean(), (fixedKey, other, fixedIsSource) => {
        const [initialSource, initialTarget] = fixedIsSource ? [fixedKey, other] : [other, fixedKey];
        const state = deriveInitialState({ initialSource, initialTarget, fixedKey });
        if (state.intent === null) {
          expect(other).toBe(fixedKey);
          return;
        }
        const { sourceKey, targetKey } = endsOf(state.intent, state);
        expect([sourceKey, targetKey]).toContain(fixedKey);
        if (state.intent === INTENT.PEER) expect(sourceKey).toBe(fixedKey);
      }),
    );
  });
});

describe("endsOf", () => {
  it("puts the internet on exactly one end for publish and outbound, and on neither for peer", async () => {
    await fc.assert(
      fc.property(
        fc.constantFrom(...INTENT_ORDER, null, undefined, "bogus"),
        fc.record({ vmKey: vmKeyArb, peerSourceKey: vmKeyArb, peerTargetKey: vmKeyArb }),
        (intent, keys) => {
          const ends = endsOf(intent, keys);
          const internetEnds = [ends.sourceKey, ends.targetKey].filter((k) => k === INTERNET_KEY).length;
          if (intent === INTENT.PUBLISH) expect(ends).toEqual({ sourceKey: INTERNET_KEY, targetKey: keys.vmKey });
          else if (intent === INTENT.OUTBOUND) expect(ends).toEqual({ sourceKey: keys.vmKey, targetKey: INTERNET_KEY });
          else if (intent === INTENT.PEER) expect(internetEnds).toBe(0);
          else expect(ends).toEqual({ sourceKey: "", targetKey: "" });
          /* 每個意圖都有圖示與翻譯鍵 */
          if (INTENT_ORDER.includes(intent)) expect(INTENT_META[intent].labelKey).toMatch(/^ConnectionDialog\./);
        },
      ),
    );
  });
});
