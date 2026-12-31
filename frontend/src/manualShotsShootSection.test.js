import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, test } from "vitest";

// shoot.mjs is a CLI script, not a module, so these tests run it as a child
// process. Every case here is rejected before the static server (and thus
// before any browser or picture) starts, so no frontend build is needed.
const shoot = fileURLToPath(new URL("../../website/scripts/manual-shots/shoot.mjs", import.meta.url));
const hasDist = existsSync(fileURLToPath(new URL("../../frontend/dist/index.html", import.meta.url)));
const hasPlaywrightCore = existsSync(fileURLToPath(new URL("../../website/node_modules/playwright-core", import.meta.url)));

function runShoot(...args) {
  const result = spawnSync(process.execPath, [shoot, ...args], { encoding: "utf8", timeout: 20_000 });
  return { status: result.status, output: `${result.stdout ?? ""}\n${result.stderr ?? ""}` };
}

describe("shoot.mjs 的 --section 參數驗證（L-905）", () => {
  test.each([
    ["s05"],
    ["0"],
    ["0,2"],
    ["1.5"],
    ["-1"],
    ["2,,5"],
    ["2,"],
    [""],
    ["2, s05"],
  ])("非正整數的值 %j 以非 0 結束並印出用法，不啟動伺服器", (value) => {
    const { status, output } = runShoot("--section", value, "my-resources");
    expect(status).toBe(1);
    expect(output).toContain("--section");
    expect(output).toContain("Usage:");
    expect(output).toContain("positive integers");
    expect(output).not.toContain("No frontend build");
    expect(output).not.toContain("section picture(s)");
  });

  test.each([
    ["my-resources", "--section"],
    ["--section"],
    ["--section", "--verbose", "my-resources"],
  ])("漏寫值 %j 不會退回重拍全部小節", (...args) => {
    const { status, output } = runShoot(...args);
    expect(status).toBe(1);
    expect(output).toContain("--section requires a value");
    expect(output).toContain("Usage:");
    expect(output).not.toContain("No frontend build");
    expect(output).not.toContain("section picture(s)");
  });

  test("超出範圍的編號列出來並以 1 結束，不啟動伺服器", () => {
    const { status, output } = runShoot("--section", "99", "my-resources");
    expect(status).toBe(1);
    expect(output).toContain("--section 99: no such section in my-resources");
    expect(output).not.toContain("No frontend build");
    expect(output).not.toContain("section picture(s)");
  });

  test("部分編號存在時只列不存在的編號，且不會先拍存在的編號", () => {
    const { status, output } = runShoot("--section", "1,99", "my-resources");
    expect(status).toBe(1);
    expect(output).toContain("--section 99: no such section in my-resources");
    expect(output).not.toContain("--section 1, 99");
    expect(output).not.toContain("No frontend build");
    expect(output).not.toContain("section picture(s)");
  });

  // 只有沒有前端建置、且裝了 playwright-core 時才驗證：有效的編號會通過驗證並走到啟動伺服器。
  // 有建置時這支測試會真的去開瀏覽器，沒有 playwright-core 時動態匯入 run.mjs 會先失敗，所以都跳過。
  test.skipIf(hasDist || !hasPlaywrightCore)("有效的編號通過驗證，之後才因缺少建置而失敗", () => {
    const { status, output } = runShoot("--section", "1", "my-resources");
    expect(status).not.toBe(0);
    expect(output).toContain("No frontend build");
    expect(output).not.toContain("no such section");
    expect(output).not.toContain("--section requires a value");
  });
});
