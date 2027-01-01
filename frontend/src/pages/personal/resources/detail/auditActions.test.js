/**
 * 操作紀錄的動作文字：顯卡調整與搬移節點（後端 AuditAction.gpu_change／resource_node_move）
 * 三個語系都有自己的譯文，不會退回原始代碼。
 */
import { beforeAll, expect, test } from "vitest";
import i18n from "../../../../i18n";
import { actionBadgeClass, actionLabel } from "./auditActions";

/* en／ja 語系檔用到才載入 */
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

const personalT = (lng) => i18n.getFixedT(lng, "personal");

test.each(["gpu_change", "resource_node_move", "ai_guest_diagnostic"])("%s 三語都有譯文", (action) => {
  const zh = actionLabel(action, personalT("zh-TW"));
  expect(zh).not.toBe(action);
  for (const lng of ["en", "ja"]) {
    const text = actionLabel(action, personalT(lng));
    expect(text, lng).not.toBe(action);
    /* 缺譯文時 i18next 退回 zh-TW */
    expect(text, lng).not.toBe(zh);
  }
  /* 不是建立也不是刪除：一般的藍色徽章 */
  expect(actionBadgeClass(action)).toBe("badge_info");
});
