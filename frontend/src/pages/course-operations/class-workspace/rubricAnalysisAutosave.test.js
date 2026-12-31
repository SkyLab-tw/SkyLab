import { afterEach, describe, expect, test, vi } from "vitest";
import { createRubricAnalysisAutosave } from "./rubricAnalysisAutosave";

afterEach(() => {
  vi.useRealTimers();
});

describe("createRubricAnalysisAutosave", () => {
  test("連續輸入只保存 debounce 後的最新內容", async () => {
    vi.useFakeTimers();
    const save = vi.fn().mockResolvedValue(undefined);
    const autosave = createRubricAnalysisAutosave({ save, delay: 650 });

    autosave.schedule({ title: "評" });
    autosave.schedule({ title: "評分" });
    autosave.schedule({ title: "檢查表" });

    expect(save).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(650);

    expect(save).toHaveBeenCalledTimes(1);
    expect(save).toHaveBeenCalledWith({ title: "檢查表" });
    expect(autosave.isPending()).toBe(false);
  });

  test("儲存進行中收到新輸入時會串行保存並使用最新內容", async () => {
    let finishFirst;
    const firstSave = new Promise((resolve) => {
      finishFirst = resolve;
    });
    const save = vi.fn()
      .mockReturnValueOnce(firstSave)
      .mockResolvedValueOnce(undefined);
    const autosave = createRubricAnalysisAutosave({ save, delay: 0 });

    autosave.schedule({ title: "第一版" });
    const flushing = autosave.flush();
    await Promise.resolve();
    autosave.schedule({ title: "輸入中的最新版" });

    expect(save).toHaveBeenCalledTimes(1);
    finishFirst();
    await flushing;
    await autosave.flush();

    expect(save).toHaveBeenCalledTimes(2);
    expect(save.mock.calls[1][0]).toEqual({ title: "輸入中的最新版" });
    expect(autosave.isPending()).toBe(false);
  });

  test("pendingValue 反映排程中與保存中的內容，完成後清空", async () => {
    let finishFirst;
    const firstSave = new Promise((resolve) => {
      finishFirst = resolve;
    });
    const save = vi.fn()
      .mockReturnValueOnce(firstSave)
      .mockResolvedValueOnce(undefined);
    const autosave = createRubricAnalysisAutosave({ save, delay: 0 });

    expect(autosave.pendingValue()).toBeNull();
    autosave.schedule({ title: "第一版" });
    const flushing = autosave.flush();
    await Promise.resolve();
    expect(autosave.pendingValue()).toEqual({ title: "第一版" });

    autosave.schedule({ title: "輸入中的最新版" });
    expect(autosave.pendingValue()).toEqual({ title: "輸入中的最新版" });

    finishFirst();
    await flushing;

    expect(autosave.pendingValue()).toBeNull();
    expect(save).toHaveBeenCalledTimes(2);
    expect(save.mock.calls[1][0]).toEqual({ title: "輸入中的最新版" });
  });
});

describe("儲存失敗（409 以外）", () => {
  const networkError = () => Object.assign(new Error("網路中斷"), { status: 503 });

  test("保留沒存成的內容、標成未儲存，並以退避自動重試", async () => {
    vi.useFakeTimers();
    const save = vi.fn()
      .mockRejectedValueOnce(networkError())
      .mockRejectedValueOnce(networkError())
      .mockResolvedValueOnce(undefined);
    const onError = vi.fn();
    const onStatusChange = vi.fn();
    const autosave = createRubricAnalysisAutosave({
      save, onError, onStatusChange, delay: 10, retryDelays: [100, 300],
    });

    autosave.schedule({ title: "改到一半" });
    await vi.advanceTimersByTimeAsync(10);
    expect(save).toHaveBeenCalledTimes(1);
    expect(autosave.hasUnsaved()).toBe(true);
    expect(autosave.isPending()).toBe(true);
    expect(autosave.pendingValue()).toEqual({ title: "改到一半" });
    expect(autosave.getStatus()).toMatchObject({ unsaved: true, autoRetryScheduled: true });
    expect(onStatusChange).toHaveBeenLastCalledWith(expect.objectContaining({ unsaved: true }));
    expect(onError).toHaveBeenLastCalledWith(expect.any(Error), { conflict: false, announce: true });

    await vi.advanceTimersByTimeAsync(99);
    expect(save).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(save).toHaveBeenCalledTimes(2);
    expect(save.mock.calls[1][0]).toEqual({ title: "改到一半" });
    // 自動重試的失敗不再逐次通知
    expect(onError).toHaveBeenLastCalledWith(expect.any(Error), { conflict: false, announce: false });

    await vi.advanceTimersByTimeAsync(300);
    expect(save).toHaveBeenCalledTimes(3);
    expect(autosave.hasUnsaved()).toBe(false);
    expect(autosave.isPending()).toBe(false);
    expect(onStatusChange).toHaveBeenLastCalledWith(expect.objectContaining({ unsaved: false, saving: false }));
  });

  test("自動重試次數用完就停，等使用者手動重試", async () => {
    vi.useFakeTimers();
    const save = vi.fn().mockRejectedValue(networkError());
    const autosave = createRubricAnalysisAutosave({ save, delay: 10, retryDelays: [100, 300] });

    autosave.schedule({ title: "未儲存" });
    await vi.advanceTimersByTimeAsync(10 + 100 + 300);
    expect(save).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(save).toHaveBeenCalledTimes(3);
    expect(autosave.getStatus()).toMatchObject({ unsaved: true, autoRetryScheduled: false });
    expect(autosave.isPending()).toBe(true);

    save.mockResolvedValueOnce(undefined);
    await expect(autosave.retry()).resolves.toBe(true);
    expect(save).toHaveBeenCalledTimes(4);
    expect(save.mock.calls[3][0]).toEqual({ title: "未儲存" });
    expect(autosave.hasUnsaved()).toBe(false);
  });

  test("失敗期間的新輸入取代舊內容，之後存的是最新版", async () => {
    let failFirst;
    const save = vi.fn()
      .mockReturnValueOnce(new Promise((_, reject) => { failFirst = reject; }))
      .mockResolvedValueOnce(undefined);
    const autosave = createRubricAnalysisAutosave({ save, delay: 0, retryDelays: [] });

    autosave.schedule({ title: "第一版" });
    const flushing = autosave.flush();
    await Promise.resolve();
    autosave.schedule({ title: "最新版" });
    failFirst(networkError());
    await expect(flushing).resolves.toBe(false);
    expect(autosave.pendingValue()).toEqual({ title: "最新版" });

    await expect(autosave.flush()).resolves.toBe(true);
    expect(save.mock.calls[1][0]).toEqual({ title: "最新版" });
  });

  test("flush 失敗回傳 false 並保留內容；quiet 時不要求通知", async () => {
    const save = vi.fn().mockRejectedValue(networkError());
    const onError = vi.fn();
    const autosave = createRubricAnalysisAutosave({ save, onError, delay: 0, retryDelays: [] });

    autosave.schedule({ title: "未儲存" });
    await expect(autosave.flush({ quiet: true })).resolves.toBe(false);
    expect(onError).toHaveBeenLastCalledWith(expect.any(Error), { conflict: false, announce: false });
    expect(autosave.hasUnsaved()).toBe(true);

    await expect(autosave.flush()).resolves.toBe(false);
    expect(onError).toHaveBeenLastCalledWith(expect.any(Error), { conflict: false, announce: true });
    expect(save).toHaveBeenCalledTimes(2);
    expect(save.mock.calls[1][0]).toEqual({ title: "未儲存" });
  });

  test("409 照舊丟掉排隊中的內容，不重試", async () => {
    vi.useFakeTimers();
    const save = vi.fn().mockRejectedValue(Object.assign(new Error("conflict"), { status: 409 }));
    const onError = vi.fn();
    const autosave = createRubricAnalysisAutosave({ save, onError, delay: 10, retryDelays: [100] });

    autosave.schedule({ title: "衝突" });
    await vi.advanceTimersByTimeAsync(10);
    expect(onError).toHaveBeenCalledWith(expect.any(Error), { conflict: true, announce: true });
    expect(autosave.hasUnsaved()).toBe(false);
    expect(autosave.isPending()).toBe(false);
    expect(autosave.pendingValue()).toBeNull();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(save).toHaveBeenCalledTimes(1);
  });

  test("dispose 後停止自動重試", async () => {
    vi.useFakeTimers();
    const save = vi.fn().mockRejectedValue(networkError());
    const autosave = createRubricAnalysisAutosave({ save, delay: 10, retryDelays: [100] });

    autosave.schedule({ title: "未儲存" });
    await vi.advanceTimersByTimeAsync(10);
    autosave.dispose();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(save).toHaveBeenCalledTimes(1);
  });
});

describe("前一次失敗結果不明、重試撞 409 的恢復", () => {
  const timeoutError = () => Object.assign(new Error("逾時"), { status: 408, timeout: true });
  const conflictError = () => Object.assign(new Error("conflict"), { status: 409 });

  test("第一次逾時、期間又有新輸入時，重試撞 409 後確認伺服器已有上次內容，就改存目前的 pending", async () => {
    const save = vi.fn()
      .mockRejectedValueOnce(timeoutError())
      .mockRejectedValueOnce(conflictError())
      .mockResolvedValueOnce(undefined);
    const onError = vi.fn();
    const recoverConflict = vi.fn().mockResolvedValue(true);
    const autosave = createRubricAnalysisAutosave({
      save, onError, recoverConflict, delay: 0, retryDelays: [],
    });

    autosave.schedule({ title: "項目 A" });
    await expect(autosave.flush()).resolves.toBe(false);
    expect(autosave.hasUnsaved()).toBe(true);

    // 等待期間老師又改了項目 B；重試帶舊版號撞 409，但伺服器其實已有 A
    autosave.schedule({ title: "項目 B" });
    await expect(autosave.flush()).resolves.toBe(true);

    expect(recoverConflict).toHaveBeenCalledTimes(1);
    expect(recoverConflict).toHaveBeenCalledWith(expect.objectContaining({
      value: { title: "項目 B" },
      ambiguousValues: [{ title: "項目 A" }],
    }));
    expect(save.mock.calls.map(([value]) => value)).toEqual([
      { title: "項目 A" }, { title: "項目 B" }, { title: "項目 B" },
    ]);
    expect(onError).not.toHaveBeenCalledWith(expect.any(Error), { conflict: true, announce: expect.anything() });
    expect(autosave.hasUnsaved()).toBe(false);
    expect(autosave.isPending()).toBe(false);
    expect(autosave.pendingValue()).toBeNull();
  });

  test("5xx 失敗之後重試撞 409，恢復確認後也能改存最新內容", async () => {
    const save = vi.fn()
      .mockRejectedValueOnce(Object.assign(new Error("伺服器錯誤"), { status: 504 }))
      .mockRejectedValueOnce(conflictError())
      .mockResolvedValueOnce(undefined);
    const recoverConflict = vi.fn().mockResolvedValue(true);
    const autosave = createRubricAnalysisAutosave({
      save, recoverConflict, delay: 0, retryDelays: [],
    });

    autosave.schedule({ title: "只有一份修改" });
    await expect(autosave.flush()).resolves.toBe(false);
    await expect(autosave.flush()).resolves.toBe(true);
    expect(recoverConflict).toHaveBeenCalledTimes(1);
    expect(save).toHaveBeenCalledTimes(3);
  });

  test("斷網失敗（status 0）之後重試撞 409，恢復確認後也能改存最新內容", async () => {
    const save = vi.fn()
      .mockRejectedValueOnce({ status: 0, message: "x", networkError: true })
      .mockRejectedValueOnce(conflictError())
      .mockResolvedValueOnce(undefined);
    const onError = vi.fn();
    const recoverConflict = vi.fn().mockResolvedValue(true);
    const autosave = createRubricAnalysisAutosave({
      save, onError, recoverConflict, delay: 0, retryDelays: [],
    });

    autosave.schedule({ title: "斷網那份" });
    await expect(autosave.flush()).resolves.toBe(false);
    expect(autosave.hasUnsaved()).toBe(true);

    // 重試帶舊版號撞 409，但伺服器其實已有斷網那份送出的內容
    await expect(autosave.flush()).resolves.toBe(true);

    expect(recoverConflict).toHaveBeenCalledTimes(1);
    expect(recoverConflict).toHaveBeenCalledWith(expect.objectContaining({
      ambiguousValues: [{ title: "斷網那份" }],
    }));
    expect(save).toHaveBeenCalledTimes(3);
    expect(onError).not.toHaveBeenCalledWith(expect.anything(), { conflict: true, announce: expect.anything() });
    expect(autosave.hasUnsaved()).toBe(false);
    expect(autosave.isPending()).toBe(false);
  });

  test("恢復判定伺服器內容不同時，仍按真正的衝突丟掉 pending", async () => {
    const save = vi.fn()
      .mockRejectedValueOnce(timeoutError())
      .mockRejectedValueOnce(conflictError());
    const onError = vi.fn();
    const recoverConflict = vi.fn().mockResolvedValue(false);
    const autosave = createRubricAnalysisAutosave({
      save, onError, recoverConflict, delay: 0, retryDelays: [],
    });

    autosave.schedule({ title: "項目 A" });
    await expect(autosave.flush()).resolves.toBe(false);
    autosave.schedule({ title: "項目 B" });
    await expect(autosave.flush()).resolves.toBe(false);

    expect(recoverConflict).toHaveBeenCalledTimes(1);
    expect(onError).toHaveBeenCalledWith(expect.any(Error), { conflict: true, announce: true });
    expect(autosave.hasUnsaved()).toBe(false);
    expect(autosave.isPending()).toBe(false);
    expect(autosave.pendingValue()).toBeNull();
    expect(save).toHaveBeenCalledTimes(2);
  });

  test("恢復重讀失敗時按真正的衝突處理，不重試保存", async () => {
    const save = vi.fn()
      .mockRejectedValueOnce(timeoutError())
      .mockRejectedValueOnce(conflictError());
    const onError = vi.fn();
    const recoverConflict = vi.fn().mockRejectedValue(new Error("重讀失敗"));
    const autosave = createRubricAnalysisAutosave({
      save, onError, recoverConflict, delay: 0, retryDelays: [],
    });

    autosave.schedule({ title: "項目 A" });
    await expect(autosave.flush()).resolves.toBe(false);
    await expect(autosave.flush()).resolves.toBe(false);

    expect(onError).toHaveBeenCalledWith(expect.any(Error), { conflict: true, announce: true });
    expect(save).toHaveBeenCalledTimes(2);
  });

  test("沒有前一次結果不明失敗時，409 不呼叫 recoverConflict", async () => {
    const save = vi.fn().mockRejectedValue(conflictError());
    const recoverConflict = vi.fn().mockResolvedValue(true);
    const autosave = createRubricAnalysisAutosave({
      save, recoverConflict, delay: 0, retryDelays: [],
    });

    autosave.schedule({ title: "衝突" });
    await expect(autosave.flush()).resolves.toBe(false);
    expect(recoverConflict).not.toHaveBeenCalled();
    expect(autosave.pendingValue()).toBeNull();
  });

  test("前一次是明確拒絕（422）時，之後的 409 也不呼叫 recoverConflict", async () => {
    const save = vi.fn()
      .mockRejectedValueOnce(Object.assign(new Error("內容不合法"), { status: 422 }))
      .mockRejectedValueOnce(conflictError());
    const recoverConflict = vi.fn().mockResolvedValue(true);
    const autosave = createRubricAnalysisAutosave({
      save, recoverConflict, delay: 0, retryDelays: [],
    });

    autosave.schedule({ title: "項目 A" });
    await expect(autosave.flush()).resolves.toBe(false);
    await expect(autosave.flush()).resolves.toBe(false);
    expect(recoverConflict).not.toHaveBeenCalled();
  });

  test("沒有提供 recoverConflict 時，前一次逾時後撞 409 仍照舊丟掉 pending", async () => {
    const save = vi.fn()
      .mockRejectedValueOnce(timeoutError())
      .mockRejectedValueOnce(conflictError());
    const onError = vi.fn();
    const autosave = createRubricAnalysisAutosave({ save, onError, delay: 0, retryDelays: [] });

    autosave.schedule({ title: "項目 A" });
    await expect(autosave.flush()).resolves.toBe(false);
    await expect(autosave.flush()).resolves.toBe(false);

    expect(onError).toHaveBeenCalledWith(expect.any(Error), { conflict: true, announce: true });
    expect(autosave.pendingValue()).toBeNull();
    expect(save).toHaveBeenCalledTimes(2);
  });

  test("連續兩次結果不明後撞 409 時，仍能用較早已提交的那份恢復並重存最新內容", async () => {
    /* 伺服器狀態模擬：第一次送出 A 實際已提交（版號加 1）但回應逾時，
       第二次送出 A+B 斷線（沒有 status）伺服器仍是 A，
       第三次重試版號不符撞 409，第四次以新版號重存才成功。 */
    let serverContent = null;
    let serverRevision = 3;
    const save = vi.fn(async (value) => {
      if (save.mock.calls.length === 1) {
        serverContent = value;
        serverRevision += 1;
        throw Object.assign(new Error("逾時"), { status: 408, timeout: true });
      }
      if (save.mock.calls.length === 2) {
        throw new TypeError("Failed to fetch");
      }
      if (save.mock.calls.length === 3) {
        throw conflictError();
      }
      serverContent = value;
      serverRevision += 1;
      return undefined;
    });
    const onError = vi.fn();
    const recoverConflict = vi.fn(async ({ ambiguousValues }) => (
      ambiguousValues.includes(serverContent)
    ));
    const autosave = createRubricAnalysisAutosave({
      save, onError, recoverConflict, delay: 0, retryDelays: [],
    });

    autosave.schedule("A");
    await expect(autosave.flush()).resolves.toBe(false);
    expect(serverContent).toBe("A");
    expect(serverRevision).toBe(4);

    autosave.schedule("A+B");
    await expect(autosave.flush()).resolves.toBe(false);
    expect(serverContent).toBe("A");

    await expect(autosave.retry()).resolves.toBe(true);

    expect(save.mock.calls.map(([value]) => value)).toEqual(["A", "A+B", "A+B", "A+B"]);
    expect(recoverConflict).toHaveBeenCalledTimes(1);
    expect(recoverConflict).toHaveBeenCalledWith(expect.objectContaining({
      value: "A+B",
      ambiguousValues: ["A", "A+B"],
    }));
    expect(serverContent).toBe("A+B");
    expect(onError).not.toHaveBeenCalledWith(expect.anything(), { conflict: true, announce: expect.anything() });
    expect(autosave.hasUnsaved()).toBe(false);
    expect(autosave.isPending()).toBe(false);
    expect(autosave.pendingValue()).toBeNull();
  });

  test("中間被明確拒絕（422）不會清掉先前結果不明的紀錄，之後撞 409 仍可恢復", async () => {
    const save = vi.fn()
      .mockRejectedValueOnce(timeoutError())
      .mockRejectedValueOnce(Object.assign(new Error("內容不合法"), { status: 422 }))
      .mockRejectedValueOnce(conflictError())
      .mockResolvedValueOnce(undefined);
    const onError = vi.fn();
    const recoverConflict = vi.fn().mockResolvedValue(true);
    const autosave = createRubricAnalysisAutosave({
      save, onError, recoverConflict, delay: 0, retryDelays: [],
    });

    autosave.schedule({ title: "項目 A" });
    await expect(autosave.flush()).resolves.toBe(false);
    autosave.schedule({ title: "項目 A+B" });
    await expect(autosave.flush()).resolves.toBe(false);
    await expect(autosave.flush()).resolves.toBe(true);

    expect(recoverConflict).toHaveBeenCalledTimes(1);
    expect(recoverConflict).toHaveBeenCalledWith(expect.objectContaining({
      ambiguousValues: [{ title: "項目 A" }],
    }));
    expect(save).toHaveBeenCalledTimes(4);
    expect(save.mock.calls[3][0]).toEqual({ title: "項目 A+B" });
    expect(onError).not.toHaveBeenCalledWith(expect.anything(), { conflict: true, announce: expect.anything() });
  });
});
