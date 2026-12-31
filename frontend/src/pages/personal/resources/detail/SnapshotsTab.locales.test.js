import { describe, expect, test } from "vitest";
import zhTW from "../../../../locales/zh-TW/personal.json";
import en from "../../../../locales/en/personal.json";
import ja from "../../../../locales/ja/personal.json";

const LOCALES = [
  ["zh-TW", zhTW],
  ["en", en],
  ["ja", ja],
];

describe("SnapshotsTab 語系", () => {
  test("建立與還原的成功通知用已完成的說法", () => {
    const expected = {
      "zh-TW": { created: "快照已建立", restored: "已還原到快照" },
      en: { created: "Snapshot created", restored: "Restored to snapshot" },
      ja: { created: "スナップショットを作成しました", restored: "スナップショットに復元しました" },
    };
    for (const [lng, messages] of LOCALES) {
      expect(messages["SnapshotsTab.snapshotCreating"]).toBe(expected[lng].created);
      expect(messages["SnapshotsTab.rollbackStarted"]).toBe(expected[lng].restored);
    }
  });

  test("還原確認說明執行中的機器會被關機且還原後不會自動開機", () => {
    const expected = {
      "zh-TW": "還原後，快照之後的變更將會消失。若機器正在執行，機器會先被關機，還原後不會自動開機，請自行開機。",
      en: "After restoring, changes made since this snapshot will be lost. If the machine is running, it will be shut down first and will not start automatically after restoring; please start it yourself.",
      ja: "復元すると、このスナップショット以降の変更は失われます。実行中の場合はまず停止され、復元後も自動では起動しないため、自分で起動してください。",
    };
    for (const [lng, messages] of LOCALES) {
      expect(messages["SnapshotsTab.rollbackConfirmDesc"]).toBe(expected[lng]);
    }
  });

  test("名稱規則與錯誤訊息三語都有", () => {
    for (const [, messages] of LOCALES) {
      expect(messages["SnapshotsTab.nameHint"]).toBeTruthy();
      expect(messages["SnapshotsTab.nameHint"]).not.toContain("SnapshotsTab");
      expect(messages["SnapshotsTab.nameInvalid"]).toBeTruthy();
    }
  });
});
