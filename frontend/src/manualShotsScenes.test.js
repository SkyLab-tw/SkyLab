import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, test } from "vitest";

// 截圖場景需要建置好的前端與瀏覽器才能實際重拍，無法在 Vitest 裡跑；
// 這裡只對照語系檔確認場景裡的欄位標籤與假資料標題還對得上現行語系。
const read = (path) => readFileSync(fileURLToPath(new URL(path, import.meta.url)), "utf8");

const gatewayScene = read("../../website/scripts/manual-shots/scenes/gateway.mjs");
const jobsScene = read("../../website/scripts/manual-shots/scenes/jobs.mjs");

describe("gateway s01 的中文欄位標籤對得上 zh-TW 語系", () => {
  test("場景以 field(s, 英, 中) 定位欄位，參數是語系標籤的開頭或等於標籤", () => {
    const zh = JSON.parse(read("../../frontend/src/locales/zh-TW/system.json"));
    const en = JSON.parse(read("../../frontend/src/locales/en/system.json"));
    const calls = [...gatewayScene.matchAll(/field\(s,\s*"([^"]*)",\s*"([^"]*)"\)/g)].map((match) => ({
      en: match[1],
      zh: match[2],
    }));
    for (const key of ["GatewayPage.hostLabel", "GatewayPage.sshPort"]) {
      expect(typeof zh[key]).toBe("string");
      expect(typeof en[key]).toBe("string");
      const matched = calls.some(
        (call) =>
          call.en.length > 0 &&
          call.zh.length > 0 &&
          (en[key] === call.en || en[key].startsWith(call.en)) &&
          (zh[key] === call.zh || zh[key].startsWith(call.zh)),
      );
      expect(matched).toBe(true);
    }
  });

  test("zh-TW 與 en 語系與 GatewayPage 用的是這些 key", () => {
    const zh = JSON.parse(read("../../frontend/src/locales/zh-TW/system.json"));
    const en = JSON.parse(read("../../frontend/src/locales/en/system.json"));
    for (const key of ["GatewayPage.hostLabel", "GatewayPage.sshPort"]) {
      expect(typeof zh[key]).toBe("string");
      expect(zh[key].length).toBeGreaterThan(0);
      expect(typeof en[key]).toBe("string");
      expect(en[key].length).toBeGreaterThan(0);
    }
    const page = read("../../frontend/src/pages/system/gateway/GatewayPage.jsx");
    expect(page).toContain('t("GatewayPage.hostLabel")');
    expect(page).toContain('t("GatewayPage.sshPort")');
  });
});

describe("jobs 的 vm_request 假資料標題對得上後端語系", () => {
  test("場景的標題格式與後端 jobs.vm_request_title 一致", () => {
    const zh = JSON.parse(read("../../backend/app/locales/zh-TW/classroom_jobs_monitor.json"));
    const en = JSON.parse(read("../../backend/app/locales/en/classroom_jobs_monitor.json"));
    expect(zh["jobs.vm_request_title"]).toBe("VM 申請：{hostname}（{cores} cores / {memory} MB）");
    expect(en["jobs.vm_request_title"]).toBe("VM request: {hostname} ({cores} cores / {memory} MB)");
    expect(jobsScene).toContain(
      "L(`VM request: ${host} (${cores} cores / ${mem} MB)`, `VM 申請：${host}（${cores} cores / ${mem} MB）`)",
    );
  });
});
