import { describe, expect, test } from "vitest";
import { isPveOperationTimeout, parseNodePriority } from "./PveConnectionsPage";

describe("PveConnectionsPage 節點優先度", () => {
  test("1–10 的整數照原值送出", () => {
    expect(parseNodePriority("1")).toBe(1);
    expect(parseNodePriority("10")).toBe(10);
    expect(parseNodePriority(5)).toBe(5);
    expect(parseNodePriority(" 7 ")).toBe(7);
  });

  test("清空時擋下，不換成 0 或別的數字", () => {
    expect(parseNodePriority("")).toBeNull();
    expect(parseNodePriority("   ")).toBeNull();
    expect(parseNodePriority(null)).toBeNull();
    expect(parseNodePriority(undefined)).toBeNull();
  });

  test("超出後端的 1–10 範圍或不是整數時擋下", () => {
    expect(parseNodePriority("0")).toBeNull();
    expect(parseNodePriority("11")).toBeNull();
    expect(parseNodePriority("-1")).toBeNull();
    expect(parseNodePriority("2.5")).toBeNull();
    expect(parseNodePriority("abc")).toBeNull();
  });
});

describe("PVE 連線操作的逾時判定", () => {
  test("api 層的逾時錯誤（timeout 旗標或 408）算逾時", () => {
    expect(isPveOperationTimeout({ status: 408, timeout: true })).toBe(true);
    expect(isPveOperationTimeout({ status: 408 })).toBe(true);
    expect(isPveOperationTimeout({ timeout: true })).toBe(true);
  });

  test("代理逾時回的 504 也算逾時（後端仍會跑完）", () => {
    expect(isPveOperationTimeout({ status: 504, message: "HTTP 504" })).toBe(true);
  });

  test("503、400 與其他錯誤不算逾時", () => {
    expect(isPveOperationTimeout({ status: 503, message: "unreachable" })).toBe(false);
    expect(isPveOperationTimeout({ status: 400, message: "still has machines" })).toBe(false);
    expect(isPveOperationTimeout({ status: 500 })).toBe(false);
    expect(isPveOperationTimeout(null)).toBe(false);
    expect(isPveOperationTimeout(undefined)).toBe(false);
  });
});
