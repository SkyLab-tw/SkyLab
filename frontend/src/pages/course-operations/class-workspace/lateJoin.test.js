import { expect, test } from "vitest";
import { hasLateJoinInFlight, lateJoinAllowance, lateJoinRowState, provisionPolling } from "./lateJoin";

const late = (machines, extra = {}) => ({ late_joined: true, machines, ...extra });

test("not a late joiner", () => expect(lateJoinRowState({ machines: [] }, 2)).toBe(null));
test("building while a machine is missing, pending or running", () => {
  expect(lateJoinRowState(late([]), 2)).toBe("building");
  expect(lateJoinRowState(late([{ status: "completed" }]), 2)).toBe("building");
  expect(lateJoinRowState(late([{ status: "completed" }, { status: "pending" }]), 2)).toBe("building");
  expect(lateJoinRowState(late([{ status: "completed" }, { status: "running" }]), 2)).toBe("building");
});
test("machine failure wins over building", () =>
  expect(lateJoinRowState(late([{ status: "failed" }, { status: "running" }]), 2)).toBe("machineFailed"));
test("a reclaimed machine counts as failed", () =>
  expect(lateJoinRowState(late([{ status: "reclaimed" }, { status: "completed" }]), 2)).toBe("machineFailed"));
test("machine failure wins over a network failure flag", () =>
  expect(lateJoinRowState(late([{ status: "failed" }, { status: "completed" }], { late_join_failed: true }), 2)).toBe("machineFailed"));
test("network failure only once every machine is built", () => {
  expect(lateJoinRowState(late([{ status: "completed" }, { status: "completed" }], { late_join_failed: true }), 2)).toBe("networkFailed");
  expect(lateJoinRowState(late([{ status: "completed" }], { late_join_failed: true }), 2)).toBe("building");
});
test("ready", () => expect(lateJoinRowState(late([{ status: "completed" }, { status: "completed" }]), 2)).toBe("ready"));
test("machines built but the network not set up yet is still in progress, not ready", () => {
  const built = [{ status: "completed" }, { status: "completed" }];
  expect(lateJoinRowState(late(built, { late_join_pending: true }), 2)).toBe("networkPending");
  // 上一次的網路設定失敗、這次還在套：以還在套為準，不顯示重試
  expect(lateJoinRowState(late(built, { late_join_pending: true, late_join_failed: true }), 2)).toBe("networkPending");
  // 機器還在建、建失敗時照舊
  expect(lateJoinRowState(late([{ status: "completed" }, { status: "running" }], { late_join_pending: true }), 2)).toBe("building");
  expect(lateJoinRowState(late([{ status: "failed" }, { status: "completed" }], { late_join_pending: true }), 2)).toBe("machineFailed");
});

test("polling keeps going until the network setup has a result, then stops either way", () => {
  const built = [{ status: "completed" }];
  const stage = (extra) => ({ status: "active", nodes: [{}], students: [late(built, extra)] });
  // 1. 機器建好、網路還沒套完：繼續輪詢
  expect(hasLateJoinInFlight(stage({ late_join_pending: true }))).toBe(true);
  expect(provisionPolling(stage({ late_join_pending: true }), false)).toEqual({ poll: true, reconcile: false });
  // 2. 網路設定失敗：停止輪詢，等老師按重試
  expect(lateJoinRowState(stage({ late_join_failed: true }).students[0], 1)).toBe("networkFailed");
  expect(provisionPolling(stage({ late_join_failed: true }), false).poll).toBe(false);
  // 3. 網路設定成功：就緒，停止輪詢
  expect(lateJoinRowState(stage({}).students[0], 1)).toBe("ready");
  expect(provisionPolling(stage({}), false).poll).toBe(false);
});

test("in flight only for an active class with a building late joiner", () => {
  const item = { status: "active", nodes: [{}, {}], students: [{ machines: [] }, late([])] };
  expect(hasLateJoinInFlight(item)).toBe(true);
  expect(hasLateJoinInFlight({ ...item, status: "archived" })).toBe(false);
  expect(hasLateJoinInFlight({ ...item, students: [late([{ status: "failed" }, { status: "completed" }])] })).toBe(false);
  expect(hasLateJoinInFlight({ ...item, students: [late([{ status: "completed" }, { status: "completed" }])] })).toBe(false);
  expect(hasLateJoinInFlight({ ...item, students: [{ machines: [] }] })).toBe(false);   // 沒有補加的學生
  // 只剩網路設定失敗的補加學生：機器都建好了，等老師按重試，不輪詢
  expect(hasLateJoinInFlight({ ...item, students: [late([{ status: "completed" }, { status: "completed" }], { late_join_failed: true })] })).toBe(false);
});

test("provision polling: only a whole-class build may reconcile", () => {
  const lateBuilding = { status: "active", nodes: [{}], students: [late([])] };
  const settled = { status: "active", nodes: [{}], students: [late([{ status: "completed" }])] };
  expect(provisionPolling(settled, false)).toEqual({ poll: false, reconcile: false });
  // 只有補加的機器在建：要輪詢，但絕不呼叫 /reconcile（會把可以上課的班級重算成別的狀態）
  expect(provisionPolling(lateBuilding, false)).toEqual({ poll: true, reconcile: false });
  expect(provisionPolling(settled, true)).toEqual({ poll: true, reconcile: true });
  expect(provisionPolling(lateBuilding, true)).toEqual({ poll: true, reconcile: true });
});

test("allowance", () => {
  const item = { status: "active", lateJoin: { limit: 5, used: 3 } };
  expect(lateJoinAllowance(item, false)).toEqual({ canAdd: true, remaining: 2 });
  expect(lateJoinAllowance({ ...item, lateJoin: { limit: 5, used: 5 } }, false)).toEqual({ canAdd: false, remaining: 0 });
  expect(lateJoinAllowance({ ...item, lateJoin: { limit: 5, used: 7 } }, false)).toEqual({ canAdd: false, remaining: 0 });
  expect(lateJoinAllowance({ ...item, lateJoin: { limit: 0, used: 0 } }, false)).toEqual({ canAdd: false, remaining: 0 });
  expect(lateJoinAllowance({ ...item, lateJoin: { limit: 0, used: 0 } }, true)).toEqual({ canAdd: true, remaining: null });
  expect(lateJoinAllowance({ ...item, status: "provisioning" }, true)).toEqual({ canAdd: false, remaining: null });
  expect(lateJoinAllowance({ ...item, status: "planning" }, false)).toEqual({ canAdd: false, remaining: null });
});
