// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeAll, describe, expect, test } from "vitest";

import { LockedFeature, normalizeAiJudgeClass, toAiJudgeMembers } from "./AiJudgePage";
import i18n from "../../../i18n";

// en／ja 語系檔用到才載入；這裡要檢查三語都有 key，先全部載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

/* i18n.t 找不到 key 時回傳 key 本身，比對 t(key) 抓不到漏翻；先確認三個語系都有 */
const tt = (key, options) => {
  for (const lng of ["zh-TW", "en", "ja"]) {
    expect(i18n.getResource(lng, "teaching", key), `${lng} teaching.json 缺少 ${key}`).toBeTypeOf("string");
  }
  return i18n.t(key, { ns: "teaching", ...options });
};

let cleanup = null;
afterEach(() => {
  cleanup?.();
  cleanup = null;
});

function mountLockedFeature(status) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(<LockedFeature status={status} />);
  });
  cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return container;
}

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
    // 教室學生回應（ClassroomStudent）沒有 id，名單列 id 由班級詳情的名單依 user_id 對應；
    // ClassroomVm 帶 node_key、display_label、name，機器標籤都靠它們
    expect(toAiJudgeMembers(
      [
        {
          user_id: "u-1",
          email: "student@example.edu",
          full_name: "學生",
          vms: [{ vmid: 101, node_key: "web", display_label: "P1", name: "網頁主機", status: "running", vm_type: "qemu" }],
        },
      ],
      [{ id: "enrollment-1", user_id: "u-1" }],
    )).toStrictEqual([{
      student_id: "enrollment-1",
      user_id: "u-1",
      email: "student@example.edu",
      full_name: "學生",
      vmid: 101,
      node_key: "web",
      display_label: "P1",
      node_name: "網頁主機",
      vm_status: "running",
      vm_type: "qemu",
    }]);
  });

  test("名單對應依 user_id 找名單列 id，不依名單順序", () => {
    const result = toAiJudgeMembers(
      [
        { user_id: "u-2", email: "b@example.edu", full_name: "學生乙", vms: [{ vmid: 202, node_key: "db", display_label: "P2", name: "資料庫主機", status: "stopped", vm_type: "lxc" }] },
        { user_id: "u-1", email: "a@example.edu", full_name: "學生甲", vms: [{ vmid: 101, node_key: "web", display_label: "P1", name: "網頁主機", status: "running", vm_type: "qemu" }] },
      ],
      [
        { id: "enrollment-1", user_id: "u-1" },
        { id: "enrollment-2", user_id: "u-2" },
      ],
    );

    expect(result.map((member) => [member.user_id, member.student_id])).toStrictEqual([
      ["u-2", "enrollment-2"],
      ["u-1", "enrollment-1"],
    ]);
  });

  test("教室回應若帶自己的 id 優先用它，不用名單對應", () => {
    expect(toAiJudgeMembers(
      [{ id: "enrollment-from-response", user_id: "u-1", vms: [{ vmid: 101, status: "running", vm_type: "qemu" }] }],
      [{ id: "enrollment-1", user_id: "u-1" }],
    )[0].student_id).toBe("enrollment-from-response");
  });

  test("找不到名單列 id 時 student_id 是 undefined，不憑空補值", () => {
    expect(toAiJudgeMembers(
      [{ user_id: "u-1", vms: [{ vmid: 101, node_key: "web", display_label: "P1", name: "網頁主機", status: "running", vm_type: "qemu" }] }],
      [],
    )).toStrictEqual([{
      student_id: undefined,
      user_id: "u-1",
      email: undefined,
      full_name: undefined,
      vmid: 101,
      node_key: "web",
      display_label: "P1",
      node_name: "網頁主機",
      vm_status: "running",
      vm_type: "qemu",
    }]);
  });

  test("已封存的班級說已封存，不說還沒通過審核", () => {
    const container = mountLockedFeature("archived");

    expect(container.textContent).toContain(tt("ClassWorkspacePage.archivedFeatureTitle", { label: tt("ClassWorkspacePage.tabAiLabel") }));
    expect(container.textContent).toContain(tt("ClassWorkspacePage.archivedFeatureDesc"));
    expect(container.textContent).not.toContain(tt("ClassWorkspacePage.lockedFeatureDesc"));
  });

  test("還沒啟用的班級說尚未開放與啟用條件", () => {
    const container = mountLockedFeature("pending_review");

    expect(container.textContent).toContain(tt("ClassWorkspacePage.notYetAvailableTitle", { label: tt("ClassWorkspacePage.tabAiLabel") }));
    expect(container.textContent).toContain(tt("ClassWorkspacePage.lockedFeatureDesc"));
    expect(container.textContent).not.toContain(tt("ClassWorkspacePage.archivedFeatureDesc"));
  });
});
