import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { parseStudentEmails } from "./classWeeks";
import { emailsAfterInvite, invitableEmails, pendingInviteEmails, rejectedRosterEmails, rosterProblemNotices } from "./rosterInvite";

const email = fc
  .tuple(fc.stringMatching(/^[a-z0-9][a-z0-9._-]{0,8}$/), fc.stringMatching(/^[a-z0-9]{1,6}\.edu$/))
  .map(([local, domain]) => `${local}@${domain}`);
const KNOWN_REASONS = ["inactive", "deleted", "pending_review", "rejected", "duplicate"];
const reason = fc.oneof(fc.constantFrom(...KNOWN_REASONS), fc.stringMatching(/^[a-z][a-z_]{0,12}$/));

/* 加入學生的回應：送出去的信箱各自落在「加入了」或某一種拒絕；舊後端可能整欄都沒有 */
const outcome = fc.constantFrom("added", "not_found", "invalid_role", "invalid_email", "unavailable");
function rosterResponse(sent, outcomes, reasons, inviteAvailable) {
  const result = { added: 0 };
  sent.forEach((address, index) => {
    const kind = outcomes[index];
    if (kind === "added") result.added += 1;
    else if (kind === "unavailable") (result.unavailable ??= []).push({ email: address, reason: reasons[index] });
    else (result[kind] ??= []).push(address);
  });
  if (inviteAvailable !== undefined) result.invite_available = inviteAvailable;
  return result;
}
const scenario = fc
  .uniqueArray(email, { minLength: 1, maxLength: 8 })
  .chain((sent) =>
    fc.record({
      sent: fc.constant(sent),
      outcomes: fc.array(outcome, { minLength: sent.length, maxLength: sent.length }),
      reasons: fc.array(reason, { minLength: sent.length, maxLength: sent.length }),
      inviteAvailable: fc.constantFrom(true, false, undefined),
      extra: fc.uniqueArray(email, { maxLength: 4 }).map((list) => list.filter((item) => !sent.includes(item))),
    }),
  );

describe("rosterInvite properties", () => {
  // Regression: 30a3be8b 有帳號但不能加入的（unavailable：停用、待審…）原本不在拒絕清單裡，從輸入框消失，老師看不到
  it("keeps every rejected address in the box and removes exactly the ones that were added", async () => {
    await fc.assert(
      fc.property(scenario, ({ sent, outcomes, reasons, inviteAvailable, extra }) => {
        const result = rosterResponse(sent, outcomes, reasons, inviteAvailable);
        const text = [...sent, ...extra].join("\n");
        const left = emailsAfterInvite(text, sent, result);
        const rejected = new Set(rejectedRosterEmails(result));
        sent.forEach((address, index) => {
          expect(left.includes(address)).toBe(outcomes[index] !== "added");
          expect(rejected.has(address)).toBe(outcomes[index] !== "added");
        });
        // 這次沒送出去的照樣留著
        for (const address of extra) expect(left).toContain(address);
        // 留下的一定是輸入框裡本來就有的，順序不變
        const typed = parseStudentEmails(text);
        expect(left).toEqual(typed.filter((address) => left.includes(address)));
      }),
    );
  });

  it("does not throw on a missing or partial response (older backends)", async () => {
    const partial = fc.option(
      fc.record({
        not_found: fc.array(email, { maxLength: 3 }),
        invalid_role: fc.array(email, { maxLength: 3 }),
        invalid_email: fc.array(fc.string(), { maxLength: 3 }),
        unavailable: fc.array(fc.record({ email, reason }), { maxLength: 3 }),
        invite_available: fc.boolean(),
      }, { requiredKeys: [] }),
      { nil: undefined },
    );
    await fc.assert(
      fc.property(fc.array(email, { maxLength: 5 }), partial, (sent, result) => {
        expect(() => emailsAfterInvite(sent.join(","), sent, result)).not.toThrow();
        expect(Array.isArray(rejectedRosterEmails(result))).toBe(true);
        expect(Array.isArray(invitableEmails(result))).toBe(true);
      }),
    );
  });

  it("offers to pre-register only when the platform allows it, and only the not-found addresses", async () => {
    await fc.assert(
      fc.property(scenario, ({ sent, outcomes, reasons, inviteAvailable }) => {
        const result = rosterResponse(sent, outcomes, reasons, inviteAvailable);
        const invitable = invitableEmails(result);
        if (inviteAvailable !== true) expect(invitable).toEqual([]);
        else expect(invitable).toEqual(sent.filter((_, index) => outcomes[index] === "not_found"));
      }),
    );
  });

  /* 儲存後輸入框換成拒絕清單（setEmails(rejected.join("\n"))）、可先加入的是後端回的 not_found：
     兩者對得起來，先加入名單的按鈕才會列出全部 */
  it("still offers every not-found address after the box is replaced by the rejected list", async () => {
    await fc.assert(
      fc.property(scenario, ({ sent, outcomes, reasons }) => {
        const result = rosterResponse(sent, outcomes, reasons, true);
        const unregistered = invitableEmails(result);
        expect(pendingInviteEmails(rejectedRosterEmails(result).join("\n"), unregistered)).toEqual(unregistered);
      }),
    );
  });

  it("never offers an address the teacher has since removed or edited", async () => {
    await fc.assert(
      fc.property(fc.uniqueArray(email, { minLength: 1, maxLength: 8 }), fc.integer({ min: 0, max: 7 }), (unregistered, drop) => {
        const removed = unregistered[drop % unregistered.length];
        const text = unregistered.filter((address) => address !== removed).join("\n");
        const pending = pendingInviteEmails(text, unregistered);
        expect(pending).not.toContain(removed);
        expect(pending).toEqual(unregistered.filter((address) => address !== removed));
      }),
    );
  });

  const fakeT = (key, { list }) => ({ key, list });

  it("puts every unavailable address in exactly one notice, grouped by reason in first-seen order", async () => {
    await fc.assert(
      fc.property(
        fc.array(fc.record({ email, reason: fc.constantFrom(...KNOWN_REASONS, "frozen", "locked") }), { maxLength: 10 }),
        fc.array(fc.string({ minLength: 1 }), { maxLength: 3 }),
        (unavailable, invalid) => {
          const notices = rosterProblemNotices({ unavailable, invalid_email: invalid }, fakeT);
          const reasonNotices = invalid.length ? notices.slice(1) : notices;
          if (invalid.length) expect(notices[0].key).toBe("RosterRefusal.invalidEmail");
          const keys = reasonNotices.map((notice) => notice.key);
          expect(new Set(keys).size).toBe(keys.length);
          const expectedKeys = [...new Set(unavailable.map((row) =>
            (KNOWN_REASONS.includes(row.reason) ? `RosterRefusal.${row.reason}` : "RosterRefusal.other")))];
          expect(keys).toEqual(expectedKeys);
          for (const row of unavailable) {
            const key = KNOWN_REASONS.includes(row.reason) ? `RosterRefusal.${row.reason}` : "RosterRefusal.other";
            expect(reasonNotices.find((notice) => notice.key === key).list).toContain(row.email);
          }
        },
      ),
    );
  });

  /* 註解：「較新的後端多了原因時先用通用的說法，不把原始代碼顯示給老師」。
     REFUSAL_KEYS 是一般物件，reason 剛好是 Object.prototype 上的名字時查到的是內建函式，不會退回通用說法 */
  // 修正前的反例：reason "constructor"／"toString" 讓 t() 收到函式當 key
  it("maps any unknown refusal reason to the generic notice", async () => {
    await fc.assert(
      fc.property(
        fc.oneof(reason, fc.constantFrom("constructor", "toString", "valueOf", "hasOwnProperty", "__proto__")),
        (code) => {
          const [notice] = rosterProblemNotices({ unavailable: [{ email: "a@x.edu", reason: code }] }, fakeT);
          expect(typeof notice.key).toBe("string");
          expect(notice.key).toMatch(/^RosterRefusal\.[a-z_]+$/);
          if (!KNOWN_REASONS.includes(code)) expect(notice.key).toBe("RosterRefusal.other");
        },
      ),
    );
  });
});
