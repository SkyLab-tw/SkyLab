import { describe, expect, test } from "vitest";
import { applicableGroupVmids, applicableVmids, selectionAfterBatch, summarizeFailureReasons } from "./batchActions";

describe("applicableVmids", () => {
  const list = [
    { vmid: 1, status: "running", type: "qemu" },
    { vmid: 2, status: "stopped", type: "qemu" },
    { vmid: 3, status: "starting", type: "qemu" },
    { vmid: 4, status: "stopped", type: "qemu", start_blocked_reason: "window_ended" },
    { vmid: 5, status: "paused", type: "qemu" },
    { vmid: 6, status: "running", type: "lxc" },
    { vmid: 7, status: "stopped", type: "lxc" },
    { vmid: 8, status: "paused", type: "lxc" },
  ];

  test("每個動作只挑狀態對得上的機器（規則同單台電源選單）", () => {
    expect(applicableVmids(list, "start")).toEqual([2, 5, 7, 8]);
    expect(applicableVmids(list, "shutdown")).toEqual([1, 6]);
    expect(applicableVmids(list, "reboot")).toEqual([1, 6]);
    /* LXC 沒有 reset 端點：執行中的容器不送，VM 才送 */
    expect(applicableVmids(list, "reset")).toEqual([1]);
    expect(applicableVmids(list, "stop")).toEqual([1, 3, 6]);
    expect(applicableVmids(list, "delete")).toEqual([1, 2, 3, 4, 5, 6, 7, 8]);
  });
});

describe("applicableGroupVmids", () => {
  const machines = [
    { status: "running", type: "qemu", resource: { vmid: 1, status: "running", type: "qemu" } },
    { status: "stopped", type: "qemu", resource: { vmid: 2, status: "stopped", type: "qemu" } },
    { status: "paused", type: "lxc", resource: { vmid: 3, status: "paused", type: "lxc" } },
    { status: "stopped", type: "qemu", resource: { vmid: 4, status: "stopped", type: "qemu", start_blocked_reason: "window_ended" } },
    /* 群組列的狀態優先於資源狀態：5 以群組列的 stopped 為準可開機，6 以 running 為準可關機 */
    { status: "stopped", type: "qemu", resource: { vmid: 5, status: "running", type: "qemu" } },
    { status: "running", type: "qemu", resource: { vmid: 6, status: "stopped", type: "qemu" } },
    { status: "running", type: "lxc", resource: { vmid: 7, status: "running", type: "lxc" } },
    { status: "stopped", type: "qemu", resource: { vmid: 8, status: "stopped", type: "qemu", can_control: false } },
    { status: "stopped", type: "qemu" },
    { status: "running", type: "qemu", resource: { status: "running", type: "qemu" } },
    /* 機器列沒有 type 時退回資源的 type：9 是 LXC，reset 不送 */
    { status: "running", resource: { vmid: 9, status: "running", type: "lxc" } },
  ];

  test("開機只挑關機或暫停且沒被封鎖的機器，關機只挑執行中的", () => {
    expect(applicableGroupVmids(machines, "start")).toEqual([2, 3, 5]);
    expect(applicableGroupVmids(machines, "shutdown")).toEqual([1, 6, 7, 9]);
  });

  test("動作規則沿用 APPLIES：reset 只送執行中的 VM，LXC 不送", () => {
    expect(applicableGroupVmids(machines, "reset")).toEqual([1, 6]);
  });

  test("沒有資源或 vmid、不能控制的機器不送，未知動作不送", () => {
    expect(applicableGroupVmids(machines, "unknown_action")).toEqual([]);
    expect(applicableGroupVmids([], "start")).toEqual([]);
  });
});

describe("selectionAfterBatch", () => {
  test("成功的送出機器移除，失敗與進行中另外勾選的保留", () => {
    /* 送出 101–104，進行中另外勾了 201、202；102、103 失敗 */
    expect(selectionAfterBatch(new Set([101, 102, 103, 104, 201, 202]), [102, 103], [101, 102, 103, 104]))
      .toEqual([102, 103, 201, 202]);
  });

  test("全部成功時只剩進行中另外勾選的", () => {
    expect(selectionAfterBatch(new Set([101, 201]), [], [101])).toEqual([201]);
  });

  test("沒有 targets 時退回只留失敗的", () => {
    expect(selectionAfterBatch(new Set([101, 102, 201]), [102], undefined)).toEqual([102]);
  });
});

describe("summarizeFailureReasons", () => {
  test("同一原因只留第一台，成功與沒有原因的不列入", () => {
    expect(summarizeFailureReasons([
      { vmid: 101, success: false, message: "顯卡調整套用中" },
      { vmid: 102, success: true, message: "不該出現" },
      { vmid: 103, success: false, message: "顯卡調整套用中" },
      { vmid: 104, success: false },
      { vmid: 105, success: false, message: "" },
      { vmid: 106, success: false, message: "時段已結束" },
    ])).toEqual({
      details: [
        { vmid: 101, message: "顯卡調整套用中" },
        { vmid: 106, message: "時段已結束" },
      ],
      hidden: 0,
    });
  });

  test("不同原因超過上限時只列前幾筆，其餘計入 hidden", () => {
    const results = [1, 2, 3, 4, 5].map((n) => ({
      vmid: 100 + n, success: false, message: `原因 ${n}`,
    }));
    expect(summarizeFailureReasons(results)).toEqual({
      details: [
        { vmid: 101, message: "原因 1" },
        { vmid: 102, message: "原因 2" },
        { vmid: 103, message: "原因 3" },
      ],
      hidden: 2,
    });
    expect(summarizeFailureReasons(results, 2).hidden).toBe(3);
  });

  test("沒有失敗結果時回空摘要", () => {
    expect(summarizeFailureReasons([])).toEqual({ details: [], hidden: 0 });
    expect(summarizeFailureReasons(undefined)).toEqual({ details: [], hidden: 0 });
  });
});
