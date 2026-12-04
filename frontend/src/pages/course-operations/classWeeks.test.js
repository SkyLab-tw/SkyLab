import { describe, expect, it } from "vitest";
import { isWeekVisible, parseStudentEmails, pickCurrentWeek, visibleWeekCount, weekFilesPayload } from "./classWeeks";

describe("parseStudentEmails", () => {
  it("accepts common separators, normalizes case, and removes duplicates", () => {
    expect(parseStudentEmails("A@EXAMPLE.COM, b@example.com\nA@example.com; c@example.com")).toEqual([
      "a@example.com",
      "b@example.com",
      "c@example.com",
    ]);
  });

  it("也把空白當分隔，空字串回傳空陣列", () => {
    expect(parseStudentEmails("a@example.com b@example.com\t c@example.com")).toEqual([
      "a@example.com",
      "b@example.com",
      "c@example.com",
    ]);
    expect(parseStudentEmails("  \n ,; ")).toEqual([]);
  });
});

describe("visibleWeekCount", () => {
  it("只算學生真的看得到的週次", () => {
    expect(visibleWeekCount([
      { status: "draft" },
      { status: "published" },
      { status: "completed" },
    ])).toBe(2);
  });

  it("isWeekVisible 與後端 VISIBLE_WEEK_STATUSES 一致", () => {
    expect(isWeekVisible({ status: "published" })).toBe(true);
    expect(isWeekVisible({ status: "completed" })).toBe(true);
    expect(isWeekVisible({ status: "draft" })).toBe(false);
    expect(isWeekVisible(undefined)).toBe(false);
  });
});

describe("pickCurrentWeek", () => {
  const weeks = [{ date: "2026-09-07" }, { date: "2026-09-14" }, { date: "2026-09-21" }];

  it("班級還沒排週次時不出錯，回傳沒有週次", () => {
    expect(pickCurrentWeek([], "2026-09-10")).toEqual({ week: null, kind: "current" });
  });

  it("依今天挑週次與標題種類", () => {
    expect(pickCurrentWeek(weeks, "2026-09-14")).toEqual({ week: weeks[1], kind: "today" });
    expect(pickCurrentWeek(weeks, "2026-09-01")).toEqual({ week: weeks[0], kind: "upcoming" });
    expect(pickCurrentWeek(weeks, "2026-09-16")).toEqual({ week: weeks[1], kind: "current" });
    expect(pickCurrentWeek(weeks, "2026-10-01")).toEqual({ week: weeks[2], kind: "last" });
  });
});

describe("weekFilesPayload", () => {
  it("只送已上傳檔案的 id，不帶 storage_key", () => {
    expect(weekFilesPayload([
      { id: 7, filename: "lab.pdf", storage_key: "hack.task", target_path: "/root/lab.pdf" },
      { id: "file-2", filename: "notes.md" },
      { filename: "還沒上傳.pdf" },
    ])).toEqual([
      { id: "7", target_path: "/root/lab.pdf" },
      { id: "file-2", target_path: null },
    ]);
    expect(weekFilesPayload(undefined)).toEqual([]);
  });
});
