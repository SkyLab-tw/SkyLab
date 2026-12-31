import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, test } from "vitest";

// Demo clips need a built frontend, a browser and ffmpeg to actually record, so
// they cannot run in Vitest. Like apiReference.test.js, these source-structure
// tests pin the locator texts and page-load order the clips depend on: the
// row's main button is labelled Enter / 進入機器 (its title is only a
// description, not an accessible name), the connected state reads 已連線 in
// zh-TW, and the desktop-client prompt must be dismissed before
// /my-resources loads, or it covers the table for the whole clip.
const readClip = (name) =>
  readFileSync(
    fileURLToPath(new URL(`../../website/scripts/manual-shots/clips/${name}.mjs`, import.meta.url)),
    "utf8",
  );

const readScene = (name) =>
  readFileSync(
    fileURLToPath(new URL(`../../website/scripts/manual-shots/scenes/${name}.mjs`, import.meta.url)),
    "utf8",
  );

const consoleSource = readClip("console");
const reviewSource = readClip("review");
const myResourcesSource = readScene("my-resources");
const resourceDetailSource = readScene("resource-detail");

describe("console 示範短片的按鈕與連線文字（L-900、L-005）", () => {
  test("VM 與 LXC 都用 Enter / 進入機器 的精確名稱找主按鈕", () => {
    const enterButtons = consoleSource.match(/s\.t\("Enter", "進入機器"\), exact: true/g) ?? [];
    expect(enterButtons.length).toBeGreaterThanOrEqual(2);
    expect(consoleSource).not.toContain('s.t("Console", "控制台")');
    expect(consoleSource).not.toContain('s.t("Terminal", "終端機")');
  });

  test("連線狀態等待的是目前的已連線，不是已改掉的已連接", () => {
    expect(consoleSource).toContain('s.t("Connected", "已連線"), { exact: true }');
    expect(consoleSource).not.toContain("已連接");
  });
});

describe("手冊場景的連線文字（L-005）", () => {
  test.each([
    ["my-resources", myResourcesSource],
    ["resource-detail", resourceDetailSource],
  ])("%s 等待的是目前的已連線，不是已改掉的已連接", (_name, source) => {
    expect(source).toContain('s.t("Connected", "已連線"), { exact: true }');
    expect(source).not.toContain("已連接");
  });
});

describe("示範短片在進我的資源前關掉連線 App 提示卡（L-901）", () => {
  test.each([
    ["console", consoleSource],
    ["review", reviewSource],
  ])("%s 用目前角色的使用者 id 寫入提示卡 key，並在進頁前註冊 init script", (_name, source) => {
    expect(source).toContain("skylab:desktop-client-prompt:${s.m.users[s.m.state.role].id}");
    expect(source).toContain('await s.page.addInitScript((k) => localStorage.setItem(k, "1"), key)');
    const initIndex = source.indexOf("addInitScript");
    const goIndex = source.indexOf('s.go("/my-resources"');
    expect(initIndex).toBeGreaterThan(-1);
    expect(goIndex).toBeGreaterThan(initIndex);
  });

  test("review 在切換成學生之後才取提示卡 key", () => {
    const roleIndex = reviewSource.indexOf('m.state.role = "student"');
    const keyIndex = reviewSource.indexOf("skylab:desktop-client-prompt:");
    const goIndex = reviewSource.indexOf('s.go("/my-resources"');
    expect(roleIndex).toBeGreaterThan(-1);
    expect(keyIndex).toBeGreaterThan(roleIndex);
    expect(goIndex).toBeGreaterThan(keyIndex);
  });
});
