import { describe, expect, test } from "vitest";
import { normalizeAiJudgeClass, toAiJudgeMembers } from "./AiJudgePage";

describe("AiJudgePage data boundary", () => {
  test("保留班級標頭與 AI導師檢查需要的週次資料", () => {
    const slots = [
      { id: "s1", weekday: 1, start_time: "09:30:00", end_time: "11:00:00" },
      { id: "s2", weekday: 3, start_time: "13:10:00", end_time: "16:00:00" },
    ];
    const result = normalizeAiJudgeClass({
      id: 42,
      schedule_slots: slots,
      students: [{ id: 7, email: "student@example.edu" }],
      weeks: [{ id: 3, week_number: 2, weekday: 3, start_time: "13:10:00", label_detail: "weekday", title: null }],
    });

    expect(result.id).toBe("42");
    // 頁首的課表從每週時段寫出來
    expect(result.schedule_slots).toEqual(slots);
    expect(result.students[0].id).toBe("7");
    // 課次帶著星期與標示方式，一週好幾次時才分得出是哪一次
    expect(result.weeks[0]).toMatchObject({ id: "3", week: 2, title: "", weekday: 3, label_detail: "weekday" });
  });

  test("將班級學生機器轉為執行結果需要的 member contract", () => {
    expect(toAiJudgeMembers([
      { id: "enrollment-1", user_id: "u-1", email: "student@example.edu", full_name: "學生", vms: [{ vmid: 101, status: "running", vm_type: "qemu" }] },
    ])).toEqual([{
      student_id: "enrollment-1",
      user_id: "u-1",
      email: "student@example.edu",
      full_name: "學生",
      vmid: 101,
      vm_status: "running",
      vm_type: "qemu",
    }]);
  });
});
