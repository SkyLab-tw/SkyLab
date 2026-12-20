import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { hasLateJoinInFlight, lateJoinAllowance, lateJoinRowState, provisionPolling } from "./lateJoin";

const ROW_STATES = [null, "building", "machineFailed", "networkPending", "networkFailed", "ready"];
const machineStatus = fc.constantFrom("completed", "pending", "running", "failed", "reclaimed", "queued");
const student = fc.record({
  late_joined: fc.boolean(),
  late_join_failed: fc.option(fc.boolean(), { nil: undefined }),
  late_join_pending: fc.option(fc.boolean(), { nil: undefined }),
  machines: fc.array(fc.record({ status: machineStatus }), { maxLength: 5 }),
});
const classStatus = fc.constantFrom("active", "planning", "provisioning", "archived", "ready");
const classItem = fc.record({
  status: classStatus,
  nodes: fc.array(fc.constant({}), { maxLength: 4 }),
  students: fc.array(student, { maxLength: 6 }),
});
/* 補加的學生，機器都建好了 */
const builtLateJoiner = fc.integer({ min: 0, max: 4 }).chain((nodeCount) =>
  fc.record({
    nodeCount: fc.constant(nodeCount),
    student: fc.record({
      late_joined: fc.constant(true),
      late_join_failed: fc.boolean(),
      late_join_pending: fc.boolean(),
      machines: fc.array(fc.constant({ status: "completed" }), { minLength: nodeCount, maxLength: nodeCount + 1 }),
    }),
  }),
);

function shuffle(list, seed) {
  return [...list].map((item, index) => [item, (index * 2654435761 + seed) % 97]).sort((a, b) => a[1] - b[1]).map(([item]) => item);
}

describe("lateJoinRowState properties", () => {
  it("always returns one of the documented states, null exactly for students who did not join late", async () => {
    await fc.assert(
      fc.property(student, fc.nat({ max: 5 }), (row, nodeCount) => {
        const state = lateJoinRowState(row, nodeCount);
        expect(ROW_STATES).toContain(state);
        expect(state === null).toBe(!row.late_joined);
      }),
    );
  });

  // Regression: 6ca633de 機器建好就停止輪詢、當成就緒，之後網路設定失敗看不到；網路還在套時不能算就緒
  it("is never ready while the network setup is still pending", async () => {
    await fc.assert(
      fc.property(student, fc.nat({ max: 5 }), (row, nodeCount) => {
        if (row.late_join_pending) expect(lateJoinRowState(row, nodeCount)).not.toBe("ready");
      }),
    );
  });

  // Regression: 6ca633de 網路還在套時，上一次留下的失敗先不算（以還在套為準，不顯示重試）
  it("reports networkPending for a built late joiner whose network job is unfinished, whatever the old failure flag says", async () => {
    await fc.assert(
      fc.property(builtLateJoiner, ({ nodeCount, student: row }) => {
        const state = lateJoinRowState(row, nodeCount);
        if (row.late_join_pending) expect(state).toBe("networkPending");
        else expect(state).toBe(row.late_join_failed ? "networkFailed" : "ready");
      }),
    );
  });

  it("lets a failed machine win over every other signal", async () => {
    await fc.assert(
      fc.property(student, fc.nat({ max: 5 }), fc.constantFrom("failed", "reclaimed"), fc.nat(), (row, nodeCount, status, at) => {
        const machines = [...row.machines];
        machines.splice(at % (machines.length + 1), 0, { status });
        expect(lateJoinRowState({ ...row, late_joined: true, machines }, nodeCount)).toBe("machineFailed");
      }),
    );
  });

  it("only reports ready when every node has a completed machine and nothing is pending or failed", async () => {
    await fc.assert(
      fc.property(student, fc.nat({ max: 5 }), (row, nodeCount) => {
        if (lateJoinRowState(row, nodeCount) !== "ready") return;
        expect(row.machines.length).toBeGreaterThanOrEqual(nodeCount);
        expect(row.machines.every((machine) => machine.status === "completed")).toBe(true);
        expect(Boolean(row.late_join_pending)).toBe(false);
        expect(Boolean(row.late_join_failed)).toBe(false);
      }),
    );
  });

  it("does not depend on the order of the machines", async () => {
    await fc.assert(
      fc.property(student, fc.nat({ max: 5 }), fc.nat(), (row, nodeCount, seed) => {
        expect(lateJoinRowState({ ...row, machines: shuffle(row.machines, seed) }, nodeCount)).toBe(lateJoinRowState(row, nodeCount));
      }),
    );
  });
});

describe("polling properties", () => {
  // Regression: 6ca633de 網路還沒套完的補加學生也要讓名單頁繼續輪詢
  it("keeps polling while any late joiner of an active class is building or waiting for its network", async () => {
    await fc.assert(
      fc.property(classItem, (item) => {
        // 直接從欄位講：補加、沒有建失敗的機器，而且機器還沒全建好或網路還在套
        const unfinished = (row) => row.late_joined
          && !row.machines.some((machine) => machine.status === "failed" || machine.status === "reclaimed")
          && (row.machines.length < item.nodes.length
            || row.machines.some((machine) => machine.status !== "completed")
            || Boolean(row.late_join_pending));
        expect(hasLateJoinInFlight(item)).toBe(item.status === "active" && item.students.some(unfinished));
      }),
    );
  });

  it("stops polling once every late joiner has a final result", async () => {
    await fc.assert(
      fc.property(classItem, (item) => {
        const settled = item.students.every((row) =>
          [null, "machineFailed", "networkFailed", "ready"].includes(lateJoinRowState(row, item.nodes.length)));
        if (settled) expect(provisionPolling(item, false).poll).toBe(false);
      }),
    );
  });

  it("never reconciles because of a late join; only a whole-class build may", async () => {
    await fc.assert(
      fc.property(classItem, fc.boolean(), (item, building) => {
        const { poll, reconcile } = provisionPolling(item, building);
        expect(reconcile).toBe(building);
        if (building) expect(poll).toBe(true);
      }),
    );
  });

  it("does not depend on the order of the students", async () => {
    await fc.assert(
      fc.property(classItem, fc.nat(), (item, seed) => {
        expect(hasLateJoinInFlight({ ...item, students: shuffle(item.students, seed) })).toBe(hasLateJoinInFlight(item));
      }),
    );
  });
});

describe("lateJoinAllowance properties", () => {
  const quota = fc.record({ limit: fc.integer({ min: 0, max: 50 }), used: fc.integer({ min: 0, max: 80 }) });

  it("never reports a negative remainder and allows adding exactly when one is left", async () => {
    await fc.assert(
      fc.property(classStatus, quota, fc.boolean(), (status, lateJoin, isAdmin) => {
        const { canAdd, remaining } = lateJoinAllowance({ status, lateJoin }, isAdmin);
        if (status !== "active") {
          expect({ canAdd, remaining }).toEqual({ canAdd: false, remaining: null });
        } else if (isAdmin) {
          expect({ canAdd, remaining }).toEqual({ canAdd: true, remaining: null });
        } else {
          expect(remaining).toBeGreaterThanOrEqual(0);
          expect(remaining).toBeLessThanOrEqual(lateJoin.limit);
          expect(canAdd).toBe(remaining > 0);
        }
      }),
    );
  });

  it("never gives more room after more students were added", async () => {
    await fc.assert(
      fc.property(quota, fc.nat({ max: 10 }), (lateJoin, more) => {
        const before = lateJoinAllowance({ status: "active", lateJoin }, false).remaining;
        const after = lateJoinAllowance({ status: "active", lateJoin: { ...lateJoin, used: lateJoin.used + more } }, false).remaining;
        expect(after).toBeLessThanOrEqual(before);
      }),
    );
  });
});
