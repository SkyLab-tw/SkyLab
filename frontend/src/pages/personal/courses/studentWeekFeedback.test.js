import { describe, expect, test } from "vitest";
import { feedbackFor } from "./studentWeekFeedback";

const checkpoint = (latestCheck) => ({ id: "service", latest_check: latestCheck });

describe("feedbackFor", () => {
  test("有逐項判定時用那一項的結果", () => {
    const result = feedbackFor(checkpoint({
      status: "completed",
      items: [{ item_id: "service", status: "fail", comment: "服務沒有啟動" }],
    }));
    expect(result.status).toBe("failed");
    expect(result.text).toBe("服務沒有啟動");
  });

  test("執行完成但這一項沒有判定時是等待檢查，不是通過", () => {
    expect(feedbackFor(checkpoint({ status: "completed", items: [] })).status).toBe("pending");
  });

  test("機器連不上或執行失敗時標成環境異常", () => {
    expect(feedbackFor(checkpoint({ status: "failed", items: [] })).status).toBe("env_error");
    expect(feedbackFor(checkpoint({ status: "completed", items: [], error: "檢查未完成" })).status).toBe("env_error");
  });

  test("已取證、等老師核查時顯示等待老師確認", () => {
    const result = feedbackFor(checkpoint({
      status: "completed",
      items: [{ item_id: "service", status: "collected", comment: "已取證" }],
    }));
    expect(result.status).toBe("needs_review");
    expect(result.text).toBe("已取證");
  });

  test("執行失敗但保留部分證據時標成環境異常，不是等待老師確認", () => {
    const result = feedbackFor(checkpoint({
      status: "completed",
      error: "檢查未完成",
      execution_failed: true,
      items: [{ item_id: "service", status: "unknown", comment: "部分證據" }],
    }));
    expect(result.status).toBe("env_error");
  });

  test("執行成功但腳本回報錯誤時仍等待老師確認，不是環境異常", () => {
    const result = feedbackFor(checkpoint({
      status: "completed",
      error: "b.s1: path_not_found",
      execution_failed: false,
      items: [{ item_id: "service", status: "unknown", comment: "找不到檔案" }],
    }));
    expect(result.status).toBe("needs_review");
    expect(result.text).toBe("找不到檔案");
  });

  test("還在檢查時照實顯示", () => {
    expect(feedbackFor(checkpoint({ status: "running", items: [] })).status).toBe("running");
  });

  test("從來沒檢查過", () => {
    expect(feedbackFor(checkpoint(null)).status).toBe("none");
  });
});
