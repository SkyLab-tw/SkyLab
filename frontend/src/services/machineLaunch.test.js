import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const resources = vi.hoisted(() => ({ get: vi.fn(), start: vi.fn() }));
vi.mock("./resources", () => ({ ResourcesService: resources }));

import { ensureMachineRunning, waitForMachineRunning } from "./machineLaunch";

const machine = (status) => ({ vmid: 101, status });

describe("ensureMachineRunning", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resources.get.mockReset();
    resources.start.mockReset().mockResolvedValue({});
  });
  afterEach(() => vi.useRealTimers());

  it("已在執行就直接回傳，不送開機也不呼叫 onStarting", async () => {
    resources.get.mockResolvedValue(machine("running"));
    const onStarting = vi.fn();
    await expect(ensureMachineRunning(101, { onStarting })).resolves.toEqual(machine("running"));
    expect(resources.start).not.toHaveBeenCalled();
    expect(onStarting).not.toHaveBeenCalled();
  });

  it("關機中：送開機、等到 running 才回傳", async () => {
    resources.get
      .mockResolvedValueOnce(machine("stopped"))
      .mockResolvedValueOnce(machine("starting"))
      .mockResolvedValueOnce(machine("running"));
    const onStarting = vi.fn();
    const pending = ensureMachineRunning(101, { onStarting });
    await vi.runAllTimersAsync();
    await expect(pending).resolves.toEqual(machine("running"));
    expect(resources.start).toHaveBeenCalledTimes(1);
    expect(onStarting).toHaveBeenCalledTimes(1);
  });

  it("開機請求逾時（後端仍在等 PVE 任務）時繼續輪詢，等到 running 才回傳", async () => {
    resources.start.mockRejectedValueOnce({ status: 408, timeout: true });
    resources.get
      .mockResolvedValueOnce(machine("stopped"))
      .mockResolvedValueOnce(machine("starting"))
      .mockResolvedValueOnce(machine("running"));
    const pending = ensureMachineRunning(101);
    await vi.runAllTimersAsync();
    await expect(pending).resolves.toEqual(machine("running"));
    expect(resources.start).toHaveBeenCalledTimes(1);
  });

  it("開機請求非逾時錯誤照樣往外拋，不進入輪詢", async () => {
    resources.start.mockRejectedValueOnce({ status: 500, message: "開機失敗" });
    resources.get.mockResolvedValueOnce(machine("stopped"));
    await expect(ensureMachineRunning(101)).rejects.toMatchObject({ status: 500 });
    expect(resources.get).toHaveBeenCalledTimes(1);
  });

  it("已在開機中不重送開機，只等它開完", async () => {
    resources.get
      .mockResolvedValueOnce(machine("starting"))
      .mockResolvedValueOnce(machine("running"));
    const pending = ensureMachineRunning(101);
    await vi.runAllTimersAsync();
    await expect(pending).resolves.toEqual(machine("running"));
    expect(resources.start).not.toHaveBeenCalled();
  });

  it("中止後不再輪詢並回 null", async () => {
    resources.get.mockResolvedValueOnce(machine("stopped")).mockResolvedValue(machine("starting"));
    const controller = new AbortController();
    const pending = ensureMachineRunning(101, { signal: controller.signal });
    await vi.advanceTimersByTimeAsync(0);
    const callsBeforeAbort = resources.get.mock.calls.length;
    controller.abort();
    await vi.runAllTimersAsync();
    await expect(pending).resolves.toBeNull();
    expect(resources.get.mock.calls.length).toBe(callsBeforeAbort);
  });
});

describe("waitForMachineRunning", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resources.get.mockReset();
  });
  afterEach(() => vi.useRealTimers());

  it("次數用盡仍沒開好就回傳最後一次的狀態", async () => {
    resources.get.mockResolvedValue(machine("starting"));
    const pending = waitForMachineRunning(101, { attempts: 3 });
    await vi.runAllTimersAsync();
    await expect(pending).resolves.toEqual(machine("starting"));
    expect(resources.get).toHaveBeenCalledTimes(3);
  });
});
