import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, test } from "vitest";

// ApiReference.vue 是 Vue SFC，website 沒有 vitest／@vitejs/plugin-vue／@vue/test-utils，
// 也不能新增套件來掛載它；這裡改用來源結構回歸測試鎖住兩個已修的缺陷：
// 卸載時必須銷毀 Scalar 實例、切換主題時必須銷毀舊實例並以完整設定重建。
const source = readFileSync(
  fileURLToPath(new URL("../../website/.vitepress/theme/ApiReference.vue", import.meta.url)),
  "utf8",
);

describe("ApiReference 卸載清理（L-001）", () => {
  test("onBeforeUnmount 呼叫 instance.destroy() 並把 instance 設為 null", () => {
    const hookIndex = source.indexOf("onBeforeUnmount");
    expect(hookIndex).toBeGreaterThan(-1);
    const hookBody = source.slice(hookIndex);
    expect(hookBody).toMatch(/instance\?\.destroy\?\.\(\)/);
    expect(hookBody).toMatch(/instance\s*=\s*null/);
  });

  test("實例型別宣告 destroy，卸載旗標在建立前就檢查過", () => {
    expect(source).toMatch(/destroy\?\s*:\s*\(\)\s*=>\s*void/);
    expect(source).toMatch(/let unmounted\s*=\s*false/);
    const createIndex = source.indexOf("createApiReference");
    const guardIndex = source.lastIndexOf("if (unmounted", createIndex);
    expect(guardIndex).toBeGreaterThan(-1);
    expect(guardIndex).toBeLessThan(createIndex);
  });
});

describe("ApiReference 切換主題傳完整設定（L-002）", () => {
  test("scalarConfig 回傳含 url 與各 hide 選項的完整設定", () => {
    const fnIndex = source.indexOf("function scalarConfig");
    expect(fnIndex).toBeGreaterThan(-1);
    const fnBody = source.slice(fnIndex, fnIndex + 600);
    for (const key of [
      "url",
      "darkMode",
      "hideDarkModeToggle",
      "hideClientButton",
      "hideTestRequestButton",
      "showSidebar",
    ]) {
      expect(fnBody).toContain(key);
    }
  });

  test("建立實例共用 createInstance，以 scalarConfig 的完整設定建立", () => {
    const fnIndex = source.indexOf("function createInstance");
    expect(fnIndex).toBeGreaterThan(-1);
    const fnBody = source.slice(fnIndex, fnIndex + 600);
    expect(fnBody).toMatch(
      /createApiReference\(container\.value,\s*scalarConfig\(apiUrl,\s*dark\)\)/,
    );
    expect(fnBody).toMatch(/if \(unmounted \|\| !container\.value \|\| !apiUrl\) return/);
    const mountedBody = source.slice(
      source.indexOf("onMounted(async"),
      source.indexOf("onBeforeUnmount(()"),
    );
    expect(mountedBody).toContain("createInstance(isDark.value)");
    const watchBody = source.slice(source.indexOf("watch(isDark"));
    expect(watchBody).toContain("createInstance(dark)");
    expect(source).not.toContain("updateConfiguration");
  });

  test("watch 先檢查實例、容器、apiUrl 與 unmounted，銷毀後才以新主題重建", () => {
    const watchBody = source.slice(source.indexOf("watch(isDark"));
    expect(watchBody).toMatch(
      /if \(!instance \|\| !container\.value \|\| !apiUrl \|\| unmounted\) return/,
    );
    const guardIndex = watchBody.indexOf("if (!instance");
    const destroyIndex = watchBody.indexOf("instance.destroy?.()");
    const createIndex = watchBody.indexOf("createInstance(dark)");
    expect(guardIndex).toBeGreaterThan(-1);
    expect(destroyIndex).toBeGreaterThan(guardIndex);
    expect(createIndex).toBeGreaterThan(destroyIndex);
  });
});
