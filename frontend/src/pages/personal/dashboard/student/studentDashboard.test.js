import { describe, expect, it } from "vitest";
import {
  assignmentsUntilToday,
  buildPracticeMachines,
  normalizeSchedule,
  pickCurrentWeek,
  practiceMachineActionLabel,
} from "./studentDashboard";

describe("assignmentsUntilToday", () => {
  it("保留今天以前的所有任務、排除未來任務並依日期排列", () => {
    const assignments = assignmentsUntilToday([
      { id: "today", approved_at: "2026-08-25T15:00:00+08:00" },
      { id: "future", approved_at: "2026-08-26T09:00:00+08:00" },
      { id: "older", approved_at: "2026-08-18T09:00:00+08:00" },
      { id: "legacy", approved_at: null },
    ], new Date("2026-08-25T10:00:00+08:00"));

    expect(assignments.map((item) => item.id)).toEqual(["legacy", "older", "today"]);
  });
});

describe("normalizeSchedule", () => {
  it("formats start and end in Taipei time regardless of the viewer's time zone", () => {
    /* 台北 9/30 14:10–18:00 ＝ UTC 06:10–10:00；依瀏覽器時區（例如 UTC）會顯示 06:10–10:00 */
    const normalized = normalizeSchedule({
      state: "later", label: "下次上課", teacher: "林致遠", location: "E301",
      start_at: "2026-09-30T06:10:00Z", end_at: "2026-09-30T10:00:00Z",
    });
    expect(normalized.schedule.time).toBe("14:10–18:00");
    expect(normalized.schedule).toMatchObject({ teacher: "林致遠", place: "E301" });
  });

  it("leaves time empty when either bound is missing or unparsable", () => {
    expect(normalizeSchedule({ start_at: "2026-09-30T06:10:00Z", end_at: "" }).schedule.time).toBe("");
    expect(normalizeSchedule({ start_at: "not-a-date", end_at: "2026-09-30T10:00:00Z" }).schedule.time).toBe("");
    expect(normalizeSchedule({}).schedule.time).toBe("");
  });
});

describe("normalizeSchedule with a class time zone", () => {
  it("formats a Tokyo 09:00 session from its UTC instant", () => {
    const normalized = normalizeSchedule({
      state: "later", label: "下次上課", teacher: "林致遠", location: "E301",
      timezone: "Asia/Tokyo",
      start_at: "2026-09-30T00:00:00Z", end_at: "2026-09-30T02:00:00Z",
    });
    expect(normalized.schedule.time).toBe("09:00–11:00");
  });
});

describe("pickCurrentWeek with a class time zone", () => {
  it("uses Tokyo's calendar day and clock", () => {
    const weeks = [
      { id: "tokyo-prev", week_number: 0, session_date: "2026-09-23", start_time: "09:00:00" },
      { id: "tokyo-today", week_number: 1, session_date: "2026-09-30", start_time: "09:00:00" },
      { id: "tokyo-next", week_number: 2, session_date: "2026-10-07", start_time: "09:00:00" },
    ];
    /* 東京 9/30 08:00（23:00Z 前一天）：今天的課還沒開始，應取今天那一次 */
    expect(pickCurrentWeek(weeks, new Date("2026-09-29T23:00:00Z"), "Asia/Tokyo")?.id).toBe("tokyo-today");
    /* 東京 9/30 00:30、台北 9/29 23:30：用東京時區應取 9/30，不帶時區（預設台北）應取 9/23 */
    const boundary = new Date("2026-09-29T15:30:00Z");
    expect(pickCurrentWeek(weeks, boundary, "Asia/Tokyo")?.id).toBe("tokyo-today");
    expect(pickCurrentWeek(weeks, boundary)?.id).toBe("tokyo-prev");
  });
});

describe("buildPracticeMachines", () => {
  it("保留課程中的多台機器角色，並合併即時資源狀態", () => {
    const machines = buildPracticeMachines([
      { machine_node_id: "main", name: "操作主機", role: "主要練習機", resource_type: "qemu", vmid: 218, status: "completed" },
      { machine_node_id: "db", name: "資料庫主機", role: "資料庫驗證", resource_type: "lxc", vmid: null, status: "pending" },
    ], [
      { vmid: 218, name: "student-main", type: "qemu", status: "running" },
    ]);

    expect(machines).toHaveLength(2);
    expect(machines[0]).toMatchObject({
      classMachineName: "操作主機",
      classMachineRole: "主要練習機",
      name: "student-main",
      status: "running",
    });
    expect(machines[1]).toMatchObject({
      classMachineName: "資料庫主機",
      vmid: null,
      status: "pending",
    });
  });
});

describe("practiceMachineActionLabel", () => {
  it("課堂機器只顯示自動開機狀態，不提供學生啟動操作", () => {
    expect(practiceMachineActionLabel({ vmid: 218, status: "running" })).toBe("進入機器");
    expect(practiceMachineActionLabel({ vmid: 218, status: "stopped" })).toBe("啟動並進入");
    expect(practiceMachineActionLabel({ vmid: null, status: "pending" })).toBe("環境配置中");
  });

  it("開機 task 還在跑（starting）時顯示啟動中，不當成可進入", () => {
    expect(practiceMachineActionLabel({ vmid: 438, status: "starting" })).toBe("正在啟動…");
  });
});

describe("pickCurrentWeek", () => {
  const weeks = [
    { id: "w3", week_number: 3, session_date: "2026-10-13" },
    { id: "w1", week_number: 1, session_date: "2026-09-29" },
    { id: "w2", week_number: 2, session_date: "2026-10-06" },
    { id: "w4", week_number: 4, session_date: "2026-10-20" },
  ];

  it("本週是上課日期在今天以前（含今天）的最後一週", () => {
    expect(pickCurrentWeek(weeks, new Date("2026-10-16T04:00:00Z"))?.id).toBe("w3");
    expect(pickCurrentWeek(weeks, new Date("2026-10-13T01:00:00Z"))?.id).toBe("w3");
  });

  it("學期還沒開始取第一週；沒有週次是 null", () => {
    expect(pickCurrentWeek(weeks, new Date("2026-09-01T04:00:00Z"))?.id).toBe("w1");
    expect(pickCurrentWeek([], new Date())).toBeNull();
  });

  describe("一週上兩次的課", () => {
    // 每週二 13:10、週四 09:10（台北時間）；2026-09-08 是週二
    const twice = [
      { id: "w1-thu", week_number: 1, session_date: "2026-09-10", start_time: "09:10:00" },
      { id: "w1-tue", week_number: 1, session_date: "2026-09-08", start_time: "13:10:00" },
      { id: "w2-tue", week_number: 2, session_date: "2026-09-15", start_time: "13:10:00" },
    ];
    const at = (value) => new Date(`${value}+08:00`);

    it("週四那天換成週四那一次，不會整週都停在週二", () => {
      expect(pickCurrentWeek(twice, at("2026-09-09T10:00:00"))?.id).toBe("w1-tue");
      expect(pickCurrentWeek(twice, at("2026-09-10T08:00:00"))?.id).toBe("w1-thu");
      expect(pickCurrentWeek(twice, at("2026-09-14T10:00:00"))?.id).toBe("w1-thu");
    });

    it("同一天有兩段課時，下午那段開始了才換過去", () => {
      const sameDay = [
        { id: "pm", week_number: 1, session_date: "2026-09-08", start_time: "13:10:00" },
        { id: "am", week_number: 1, session_date: "2026-09-08", start_time: "09:10:00" },
      ];
      expect(pickCurrentWeek(sameDay, at("2026-09-08T08:00:00"))?.id).toBe("am");
      expect(pickCurrentWeek(sameDay, at("2026-09-08T12:59:00"))?.id).toBe("am");
      expect(pickCurrentWeek(sameDay, at("2026-09-08T13:10:00"))?.id).toBe("pm");
    });
  });
});
