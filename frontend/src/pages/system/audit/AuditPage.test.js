import { describe, expect, test } from "vitest";
import { applyDateField, exportFileName, isDateInFuture, isDateRangeValid, toIso, todayDateStr } from "./AuditPage";

const base = { search: "", action: "", userId: "", startDate: "", endDate: "" };
const TODAY = "2026-09-09";
/** 範圍測試用：把「今天」放在所有測試日期之後，隔離未來日期校正 */
const RANGE_TODAY = "2026-12-31";

describe("AuditPage 日期篩選不可查今天以後", () => {
  test("今天以本地時區計算並補零", () => {
    expect(todayDateStr(new Date(2026, 8, 9, 23, 30))).toBe("2026-09-09");
    expect(todayDateStr(new Date(2026, 0, 1, 0, 5))).toBe("2026-01-01");
  });

  test("今天以後才算未來，今天與空值都合法", () => {
    expect(isDateInFuture("2026-09-10", TODAY)).toBe(true);
    expect(isDateInFuture("2026-09-09", TODAY)).toBe(false);
    expect(isDateInFuture("2026-09-01", TODAY)).toBe(false);
    expect(isDateInFuture("", TODAY)).toBe(false);
  });

  test("選到未來日期時校正為今天", () => {
    const next = applyDateField({ ...base, startDate: "2026-09-01", endDate: "" }, "endDate", "2026-12-31", TODAY);
    expect(next.endDate).toBe(TODAY);
    expect(next.startDate).toBe("2026-09-01");
  });

  test("起始選到未來時，校正為今天並把結束一起帶到今天", () => {
    const next = applyDateField({ ...base, startDate: "2026-09-01", endDate: "2026-09-05" }, "startDate", "2026-10-01", TODAY);
    expect(next.startDate).toBe(TODAY);
    expect(next.endDate).toBe(TODAY);
  });

  test("年份不是四位（多打一位的 12026）視為未來日期，校正為今天而不是拋錯", () => {
    expect(isDateInFuture("12026-01-01", TODAY)).toBe(true);
    const next = applyDateField({ ...base, startDate: "2026-09-01", endDate: "" }, "endDate", "12026-01-01", TODAY);
    expect(next.endDate).toBe(TODAY);
    expect(next.startDate).toBe("2026-09-01");
  });
});

describe("AuditPage 匯出檔名", () => {
  test("檔名用本地日期，台灣早上 7 點不標成前一天", () => {
    expect(exportFileName(new Date(2026, 11, 26, 7, 0))).toBe("audit-logs-2026-12-26.csv");
    expect(exportFileName(new Date(2026, 0, 1, 0, 5))).toBe("audit-logs-2026-01-01.csv");
  });
});

describe("AuditPage 日期轉 ISO", () => {
  test("起始日轉成本地午夜的 ISO", () => {
    expect(toIso("2026-12-20")).toBe(new Date("2026-12-20T00:00:00").toISOString());
    expect(toIso("")).toBe("");
  });

  test("結束日補到當日最後一刻（微秒），後端以 <= 比較時不會漏最後不到 1 毫秒的紀錄", () => {
    const end = toIso("2026-12-20", true);
    expect(end.endsWith(".999999Z")).toBe(true);
    expect(end).toBe(new Date("2026-12-20T23:59:59.999").toISOString().replace(/\.999Z$/, ".999999Z"));
  });

  test("五位數年份等無效日期回空字串，不拋 RangeError", () => {
    expect(toIso("12026-01-01")).toBe("");
    expect(toIso("12026-01-01", true)).toBe("");
  });
});

describe("AuditPage 日期篩選範圍", () => {
  test("任一端為空即視為合法", () => {
    expect(isDateRangeValid("", "")).toBe(true);
    expect(isDateRangeValid("2026-09-01", "")).toBe(true);
    expect(isDateRangeValid("", "2026-09-01")).toBe(true);
  });

  test("起始不可晚於結束，同一天合法", () => {
    expect(isDateRangeValid("2026-09-01", "2026-09-09")).toBe(true);
    expect(isDateRangeValid("2026-09-09", "2026-09-09")).toBe(true);
    expect(isDateRangeValid("2026-09-10", "2026-09-09")).toBe(false);
    expect(isDateRangeValid("2026-10-01", "2026-09-30")).toBe(false);
  });

  test("起始改到結束之後，結束跟著移到同一天", () => {
    const next = applyDateField({ ...base, startDate: "2026-09-01", endDate: "2026-09-05" }, "startDate", "2026-09-20", RANGE_TODAY);
    expect(next.startDate).toBe("2026-09-20");
    expect(next.endDate).toBe("2026-09-20");
  });

  test("結束改到起始之前，起始跟著移到同一天", () => {
    const next = applyDateField({ ...base, startDate: "2026-09-10", endDate: "2026-09-15" }, "endDate", "2026-09-03", RANGE_TODAY);
    expect(next.startDate).toBe("2026-09-03");
    expect(next.endDate).toBe("2026-09-03");
  });

  test("逐位輸入年份的中間值不連動另一端，打完後範圍合法時起始日期不變", () => {
    let filters = { ...base, startDate: "2026-09-01", endDate: "" };
    /* 結束日的月日已填好，逐位打年份：0002 → 0020 → 0202 → 2026 */
    for (const value of ["0002-12-01", "0020-12-01", "0202-12-01"]) {
      filters = applyDateField(filters, "endDate", value, RANGE_TODAY);
      expect(filters.startDate).toBe("2026-09-01");
    }
    filters = applyDateField(filters, "endDate", "2026-12-01", RANGE_TODAY);
    expect(filters).toEqual({ ...base, startDate: "2026-09-01", endDate: "2026-12-01" });
  });

  test("結束欄逐位輸入日的中間值把起始拖走後，打完合法的值會把起始還原", () => {
    const editBase = { ...base, startDate: "2026-12-10", endDate: "2026-12-20" };
    let filters = { ...editBase };
    filters = applyDateField(filters, "endDate", "2026-12-01", RANGE_TODAY, editBase);
    expect(filters.startDate).toBe("2026-12-01");
    filters = applyDateField(filters, "endDate", "2026-12-15", RANGE_TODAY, editBase);
    expect(filters).toEqual({ ...base, startDate: "2026-12-10", endDate: "2026-12-15" });
  });

  test("結束欄逐位輸入月的中間值把起始拖走後，打完合法的值會把起始還原", () => {
    const editBase = { ...base, startDate: "2026-09-01", endDate: "2026-10-05" };
    let filters = { ...editBase };
    filters = applyDateField(filters, "endDate", "2026-01-05", RANGE_TODAY, editBase);
    expect(filters.startDate).toBe("2026-01-05");
    filters = applyDateField(filters, "endDate", "2026-12-05", RANGE_TODAY, editBase);
    expect(filters).toEqual({ ...base, startDate: "2026-09-01", endDate: "2026-12-05" });
  });

  test("起始欄逐位輸入的中間值把結束拖走後，打完合法的值會把結束還原", () => {
    const editBase = { ...base, startDate: "2026-09-01", endDate: "2026-10-05" };
    let filters = { ...editBase };
    filters = applyDateField(filters, "startDate", "2026-11-01", RANGE_TODAY, editBase);
    expect(filters.endDate).toBe("2026-11-01");
    filters = applyDateField(filters, "startDate", "2026-09-20", RANGE_TODAY, editBase);
    expect(filters).toEqual({ ...base, startDate: "2026-09-20", endDate: "2026-10-05" });
  });

  test("同一次編輯只選一次較早的結束日期時，起始仍會立即連動", () => {
    const editBase = { ...base, startDate: "2026-09-01", endDate: "2026-09-15" };
    const next = applyDateField({ ...editBase }, "endDate", "2026-08-01", RANGE_TODAY, editBase);
    expect(next).toEqual({ ...base, startDate: "2026-08-01", endDate: "2026-08-01" });
  });

  test("範圍仍合法時不動另一端，其他篩選欄位保持不變", () => {
    const filters = { ...base, search: "login", startDate: "2026-09-01", endDate: "2026-09-15" };
    const next = applyDateField(filters, "startDate", "2026-09-05", RANGE_TODAY);
    expect(next).toEqual({ ...filters, startDate: "2026-09-05" });

    const cleared = applyDateField(filters, "endDate", "", RANGE_TODAY);
    expect(cleared).toEqual({ ...filters, endDate: "" });
  });
});
