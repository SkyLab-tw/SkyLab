import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { beforeAll, expect, test } from "vitest";

import i18n from "../i18n";

/*
 * 英文單複數：數量是 1 時用 key_one（手寫的單數），其餘用沒有後綴的鍵（複數）。
 * 中文、日文沒有複數形，不加後綴。這裡檢查每個 _one 都有對應的基底鍵、都保留 {{count}}，
 * 而且 i18next 真的依數量挑到不同的句子。
 */
const EN_DIR = path.join(path.dirname(fileURLToPath(import.meta.url)), "en");
const PARAMS = { name: "x", host: "h", problem: 0, shown: 1, label: "L", version: 2, today: "T", week: 1, date: "D", className: "C", applicant: "A", machines: "m", nodes: 2, list: "a", storage: "s", page: 1, totalPages: 2, skipped: 0, selected: 0 };

const singulars = fs.readdirSync(EN_DIR)
  .filter((file) => file.endsWith(".json"))
  .flatMap((file) => {
    const ns = file.replace(/\.json$/, "");
    const strings = JSON.parse(fs.readFileSync(path.join(EN_DIR, file), "utf8"));
    return Object.keys(strings)
      .filter((key) => key.endsWith("_one"))
      .map((key) => [ns, key.slice(0, -"_one".length), strings]);
  });

beforeAll(() => i18n.loadLanguages(["en"]));

test("there are English singular forms to check", () => {
  expect(singulars.length).toBeGreaterThan(50);
});

test.each(singulars.map(([ns, key, strings]) => [ns, key, strings]))("%s %s", (ns, key, strings) => {
  const base = strings[key] ?? strings[`${key}_other`];
  expect(base, `${key} needs a plural (base or _other) next to ${key}_one`).toBeTypeOf("string");
  expect(strings[`${key}_one`]).toContain("{{count}}");
  const t = i18n.getFixedT("en", ns);
  const one = t(key, { ...PARAMS, count: 1 });
  const many = t(key, { ...PARAMS, count: 3 });
  expect(one).toContain("1");
  expect(many).toContain("3");
  expect(many).not.toBe(one.replace("1", "3"));
});

test("durations given as days or hours without a count never render a plural noun", () => {
  /* 呼叫端只傳 days／hours、不傳 count，i18next 不會挑 _one，所以單位要用不受數量影響的寫法 */
  const t = i18n.getFixedT("en", "system");
  expect(t("GatewayPage.certStatusExpiresValue", { date: "D", days: 1 })).toBe("D (1d left)");
  expect(t("GatewayPage.certStatusExpiresValue", { date: "D", days: 2 })).toBe("D (2d left)");
  expect(t("GatewayPage.certWarnExpiring", { days: 1 })).toBe("The certificate expires in 1d; get a new one ready.");
  expect(t("GatewayPage.wireGuardHours", { hours: 1 })).toBe("1h");
  expect(t("GatewayPage.wireGuardHours", { hours: 1.5 })).toBe("1.5h");
  expect(t("MiningIncidentsPanel.hoursValue", { hours: 1 })).toBe("1h");
  expect(t("MiningIncidentsPanel.hoursValue", { hours: 6 })).toBe("6h");
});

test("member summary does not pluralise the student count on its own", () => {
  const t = i18n.getFixedT("en", "system");
  expect(t("UserGroups.memberSummary", { count: 1, students: 1 })).toBe("Members: 1 · Students: 1");
  expect(t("UserGroups.memberSummary", { count: 3, students: 1 })).toBe("Members: 3 · Students: 1");
  expect(t("UserGroups.memberSummary", { count: 1, students: 2 })).toBe("Members: 1 · Students: 2");
});

test("label-style counts given without a count never render a plural noun when the value is 1", () => {
  expect(i18n.getFixedT("en", "teaching")("ClassWorkspacePage.subtitleTemplate", { students: 1, weeks: 1, schedule: "Mon 09:00" }))
    .toBe("Students: 1 · Sessions: 1 · Mon 09:00");
  expect(i18n.getFixedT("en", "teaching")("ClassSetupPage.addedStudentsMsg", { added: 1, problems: "P" }))
    .toBe("Students added: 1; P. Fix or remove these accounts in the box before continuing");
  expect(i18n.getFixedT("en", "login")("SetupPage.proxmoxSaved", { nodes: 1, storages: 1 }))
    .toBe("PVE connection created. Synced — nodes: 1, storages: 1");
  expect(i18n.getFixedT("en", "system")("SettingsPage.toastSyncComplete", { nodes: 1, storage: 1 }))
    .toBe("Sync complete: nodes: 1, storage: 1");
  expect(i18n.getFixedT("en", "system")("SettingsPage.toastSyncPartial", { nodes: 1, storage: 1, warnings: "n1" }))
    .toBe("Sync complete: nodes: 1, storage: 1, but storage could not be read for the following nodes:\nn1");
  expect(i18n.getFixedT("en", "ai")("AiApiPage.recordsPaginationInfo", { total: 1 })).toBe("Records: 1");
  expect(i18n.getFixedT("en", "ai")("AiApiPage.recordsPaginationInfo", { total: 5 })).toBe("Records: 5");
});

test("the background jobs page uses the same name as the sidebar entry", () => {
  expect(i18n.getFixedT("en", "system")("JobsPage.pageTitle")).toBe("Background Jobs");
  expect(i18n.getFixedT("en", "system")("JobsPage.loading")).toBe("Loading background jobs...");
  expect(i18n.getFixedT("en", "common")("UserGuide.jobs.title")).toBe("Background Jobs");
});

test("the English class-management manual uses Ready for class for the active filter", () => {
  const manual = fs.readFileSync(
    path.join(path.dirname(fileURLToPath(import.meta.url)), "../../../website/manual/class-management.md"),
    "utf8",
  );
  expect(manual).toContain("- **Ready for class** — the class is active.");
  expect(manual).not.toContain("Ready to teach");
});

test("the English manual calls the page Background Jobs too", () => {
  const manual = fs.readFileSync(
    path.join(path.dirname(fileURLToPath(import.meta.url)), "../../../website/manual/jobs.md"),
    "utf8",
  );
  expect(manual).toContain("The Background Jobs page");
  expect(manual).not.toContain("Background Tasks");
});
