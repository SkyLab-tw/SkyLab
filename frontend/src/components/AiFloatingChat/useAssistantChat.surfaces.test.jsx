// @vitest-environment happy-dom
import { describe, expect, test } from "vitest";
import { assistantSurfaceKeys, useAssistantSurfacesQuery } from "../../queries/aiAssistant";

/* 畫面清單查詢已搬到 queries/aiAssistant.js，完整測試在
   frontend/src/queries/aiAssistant.test.jsx；這裡只確認匯出仍在新位置 */
describe("助手畫面清單查詢的匯出位置", () => {
  test("hook 與 frozen 的 keys 都從 queries 匯出，key 帶使用者 id 與語言", () => {
    expect(typeof useAssistantSurfacesQuery).toBe("function");
    expect(Object.isFrozen(assistantSurfaceKeys)).toBe(true);
    expect(assistantSurfaceKeys.list("student", "zh-TW")).toEqual([
      "aiAssistant", "surfaces", "student", "zh-TW",
    ]);
  });
});
