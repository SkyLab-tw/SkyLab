import { describe, expect, test } from "vitest";
import { mergeUnsavedWeekEdits } from "./weeklyEdits";

const week = (date, overrides = {}) => ({
  id: `w-${date}`,
  date,
  week: 1,
  title: "",
  target: "",
  status: "draft",
  files: [],
  ...overrides,
});

describe("mergeUnsavedWeekEdits", () => {
  test("重抓回來的是同一批週次時，畫面上還沒存的主題、機器、發布狀態都保留", () => {
    const server = [week("2026-09-21"), week("2026-09-28")];
    const local = [
      week("2026-09-21"),
      week("2026-09-28", { title: "打到一半的主題", target: "node-1", status: "published" }),
    ];

    const merged = mergeUnsavedWeekEdits(server, local);

    expect(merged[1]).toMatchObject({ title: "打到一半的主題", target: "node-1", status: "published" });
  });

  test("檔案清單等伺服器欄位以伺服器為準", () => {
    const server = [week("2026-09-21", { files: [{ id: "f1", filename: "lab.pdf" }] })];
    const local = [week("2026-09-21", { title: "未存主題" })];

    const [merged] = mergeUnsavedWeekEdits(server, local);

    expect(merged.files).toEqual([{ id: "f1", filename: "lab.pdf" }]);
    expect(merged.title).toBe("未存主題");
  });

  test("課表改過、課次換了一批（id 對不到）時直接用伺服器的值", () => {
    const server = [week("2026-10-05", { title: "伺服器的主題" })];
    const local = [week("2026-09-28", { title: "舊日期的主題" })];

    expect(mergeUnsavedWeekEdits(server, local)[0].title).toBe("伺服器的主題");
  });

  test("同一天有兩段課時，各段還沒存的修改留在自己那一段", () => {
    // 上午、下午各一次上課：日期相同，只有課次 id 分得出是哪一段
    const morning = week("2026-09-22", { id: "w-am" });
    const afternoon = week("2026-09-22", { id: "w-pm" });

    const merged = mergeUnsavedWeekEdits(
      [morning, afternoon],
      [morning, { ...afternoon, title: "下午的主題", status: "published" }],
    );

    expect(merged.map((item) => item.title)).toEqual(["", "下午的主題"]);
    expect(merged.map((item) => item.status)).toEqual(["draft", "published"]);
  });

  test("課次換了上課日（同一個課次）時，還沒存的修改跟著課次走", () => {
    const server = [week("2026-09-24", { id: "w1" })];
    const local = [week("2026-09-22", { id: "w1", title: "打到一半的主題" })];

    const [merged] = mergeUnsavedWeekEdits(server, local);

    expect(merged).toMatchObject({ date: "2026-09-24", title: "打到一半的主題" });
  });

  test("不改動傳進來的陣列與物件", () => {
    const server = [week("2026-09-21")];
    const local = [week("2026-09-21", { title: "未存主題" })];

    mergeUnsavedWeekEdits(server, local);

    expect(server[0].title).toBe("");
  });
});
