import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, test } from "vitest";

// 截圖場景需要建置好的前端與瀏覽器才能實際重拍，無法在 Vitest 裡跑；
// 這裡用來源結構測試鎖住場景依賴的定位器，並對照前端現行程式確認
// 那些定位器真的對得上（與 manualShotsClips.test.js 同一套做法）。
const read = (path) => readFileSync(fileURLToPath(new URL(path, import.meta.url)), "utf8");

const coursesScene = read("../../website/scripts/manual-shots/scenes/courses.mjs");
const gatewayScene = read("../../website/scripts/manual-shots/scenes/gateway.mjs");
const governanceScene = read("../../website/scripts/manual-shots/scenes/governance.mjs");
const homeScene = read("../../website/scripts/manual-shots/scenes/home.mjs");
const jobsScene = read("../../website/scripts/manual-shots/scenes/jobs.mjs");

describe("courses s08 標的是「機器與主控台」，不是第一個 button（L-011）", () => {
  test("StudentWeekPage 在「機器與主控台」之前先畫複製鈕，所以不能取第一個 button", () => {
    const page = read("../../frontend/src/pages/personal/courses/StudentWeekPage.jsx");
    expect(page.indexOf("CopyButton")).toBeGreaterThan(-1);
    expect(page.indexOf("CopyButton")).toBeLessThan(page.indexOf("StudentWeekPage.openMachine"));
  });

  test("場景改用按鈕名稱定位，並另外明確標出複製鈕", () => {
    expect(coursesScene).toContain('mp.getByRole("button", { name: s.t("Machine and console", "機器與主控台") })');
    expect(coursesScene).toContain('[class*="endpoint"] button');
    expect(coursesScene).not.toContain('locator("button").first()');
  });
});

describe("gateway s01 的中文欄位標籤對得上 zh-TW 語系（L-012）", () => {
  test("場景的中文參數是現行語系的標籤文字", () => {
    expect(gatewayScene).toContain('field(s, "Host / IP", "主機位址")');
    expect(gatewayScene).toContain('field(s, "SSH Port", "SSH 連接埠")');
    expect(gatewayScene).not.toContain('field(s, "Host / IP", "Host / IP")');
    expect(gatewayScene).not.toContain('field(s, "SSH Port", "SSH Port")');
  });

  test("zh-TW 語系與 GatewayPage 用的是這些 key", () => {
    const zh = JSON.parse(read("../../frontend/src/locales/zh-TW/system.json"));
    expect(zh["GatewayPage.hostLabel"]).toContain("主機位址");
    expect(zh["GatewayPage.sshPort"]).toBe("SSH 連接埠");
    const page = read("../../frontend/src/pages/system/gateway/GatewayPage.jsx");
    expect(page).toContain('t("GatewayPage.hostLabel")');
    expect(page).toContain('t("GatewayPage.sshPort")');
  });
});

describe("governance s09 從欄位容器找「無限制」勾選框（L-904）", () => {
  test("LimitField 的數字框包在 control 裡，「無限制」label 是它的兄弟", () => {
    const field = read("../../frontend/src/components/LimitField/LimitField.jsx");
    const control = field.indexOf("<span className={styles.control}>");
    const input = field.indexOf("id={id}");
    const unlimited = field.indexOf("styles.unlimitedToggle");
    expect(control).toBeGreaterThan(-1);
    expect(input).toBeGreaterThan(control);
    // unlimited label 在 control 的 </span> 之後，不在 input 的上一層裡
    expect(field.slice(control, unlimited)).toContain("</span>");
  });

  test("場景往上兩層到欄位容器，再以勾選框本身定位", () => {
    expect(governanceScene.match(/locator\("xpath=\.\.\/\.\."\)/g)).toHaveLength(2);
    expect(governanceScene).not.toMatch(/locator\("xpath=\.\."\)/);
    expect(governanceScene).toContain(".locator('input[type=\"checkbox\"]')");
    expect(governanceScene).toContain("label:has(input[type=\"checkbox\"])");
  });
});

describe("home s09 用 ConsoleHeader 現行的標題 class（L-013）", () => {
  test("ConsoleHeader 沒有 headerTitle，標題在 titleGroup 裡", () => {
    const header = read("../../frontend/src/components/Console/ConsoleHeader.jsx");
    expect(header).not.toContain("headerTitle");
    expect(header).toContain("styles.titleGroup");
    expect(read("../../frontend/src/components/Console/Console.module.scss")).toContain(".titleGroup");
  });

  test("場景不再找已不存在的 _headerTitle_", () => {
    expect(homeScene).not.toContain("_headerTitle_");
    expect(homeScene).toContain('[role="dialog"] [class*="_titleGroup_"]');
  });
});

describe("jobs 的 vm_request 假資料標題用「VM 申請」，不是「開機申請」", () => {
  test("場景的標題格式與後端 jobs.vm_request_title 一致", () => {
    const zh = JSON.parse(read("../../backend/app/locales/zh-TW/classroom_jobs_monitor.json"));
    const en = JSON.parse(read("../../backend/app/locales/en/classroom_jobs_monitor.json"));
    expect(zh["jobs.vm_request_title"]).toBe("VM 申請：{hostname}（{cores} cores / {memory} MB）");
    expect(en["jobs.vm_request_title"]).toBe("VM request: {hostname} ({cores} cores / {memory} MB)");
    expect(jobsScene).toContain(
      "L(`VM request: ${host} (${cores} cores / ${mem} MB)`, `VM 申請：${host}（${cores} cores / ${mem} MB）`)",
    );
  });

  test("場景裡沒有把 vm_request 稱為開機申請", () => {
    expect(jobsScene).not.toContain("開機申請");
  });
});
