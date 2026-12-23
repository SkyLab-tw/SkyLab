/* 介面翻譯檔的不變量：三個語系的每一個 key 逐一檢查（不是抽樣）。
 *
 * 這些規則沒有寫在任何地方，但畫面靠它們成立：少一個 key 會直接顯示 key 的名字，
 * 參數名稱對不上會顯示空白或 {{name}}。 */
import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const modules = import.meta.glob("./*/*.json", { eager: true, import: "default" });

/* { "zh-TW": { personal: {...}, ... }, en: {...}, ja: {...} } */
const catalogs = {};
for (const [path, data] of Object.entries(modules)) {
  const [, lang, file] = path.match(/^\.\/([^/]+)\/([^/]+)\.json$/);
  (catalogs[lang] ??= {})[file] = data;
}
const LANGS = Object.keys(catalogs).sort();
const REFERENCE = "zh-TW";

const PLURAL = /_(zero|one|two|few|many|other)$/;
const baseKey = (key) => key.replace(PLURAL, "");
const placeholders = (text) =>
  new Set([...String(text).matchAll(/\{\{\s*([A-Za-z0-9_.]+)\s*(?:,[^}]*)?\}\}/g)].map((m) => m[1]));

describe("locale files", () => {
  it("exist for the three supported languages with the same namespaces", () => {
    expect(LANGS).toEqual(["en", "ja", "zh-TW"]);
    for (const lang of LANGS) {
      expect(Object.keys(catalogs[lang]).sort()).toEqual(Object.keys(catalogs[REFERENCE]).sort());
    }
  });

  it("are flat: every value is a string", () => {
    const nested = [];
    for (const lang of LANGS) {
      for (const [ns, entries] of Object.entries(catalogs[lang])) {
        for (const [key, value] of Object.entries(entries)) {
          if (typeof value !== "string") nested.push(`${lang}/${ns}:${key}`);
        }
      }
    }
    expect(nested).toEqual([]);
  });

  it("have the same keys in every language (plural forms aside)", () => {
    const problems = [];
    for (const lang of LANGS) {
      if (lang === REFERENCE) continue;
      for (const ns of Object.keys(catalogs[REFERENCE])) {
        const expected = new Set(Object.keys(catalogs[REFERENCE][ns]).map(baseKey));
        const actual = new Set(Object.keys(catalogs[lang][ns]).map(baseKey));
        for (const key of expected) if (!actual.has(key)) problems.push(`${lang}/${ns} 少 ${key}`);
        for (const key of actual) if (!expected.has(key)) problems.push(`${lang}/${ns} 多 ${key}`);
      }
    }
    expect(problems).toEqual([]);
  });

  it("never define the same key in two namespaces with different text", () => {
    /* 元件用哪個命名空間由 useTranslation 決定；同名 key 落在兩個命名空間而文字不同時，
     * 換一個命名空間就會無聲換掉文字。 */
    const problems = [];
    for (const lang of LANGS) {
      const seen = new Map();
      for (const [ns, entries] of Object.entries(catalogs[lang])) {
        for (const [key, value] of Object.entries(entries)) {
          const first = seen.get(key);
          if (first && first.value !== value) problems.push(`${lang}: ${key}（${first.ns}／${ns}）`);
          else if (!first) seen.set(key, { ns, value });
        }
      }
    }
    expect(problems).toEqual([]);
  });

  it("use the same interpolation parameters in every language", () => {
    const problems = [];
    for (const ns of Object.keys(catalogs[REFERENCE])) {
      /* 同一個 key 的各個複數形式合起來算：英文的 _one 常常不寫 {{count}} */
      const collect = (lang) => {
        const byBase = new Map();
        for (const [key, value] of Object.entries(catalogs[lang][ns])) {
          const names = byBase.get(baseKey(key)) ?? new Set();
          for (const name of placeholders(value)) names.add(name);
          byBase.set(baseKey(key), names);
        }
        return byBase;
      };
      const expected = collect(REFERENCE);
      for (const lang of LANGS) {
        if (lang === REFERENCE) continue;
        for (const [key, names] of collect(lang)) {
          const want = expected.get(key);
          if (!want) continue;
          const a = [...want].sort().join(",");
          const b = [...names].sort().join(",");
          if (a !== b) problems.push(`${lang}/${ns}:${key} ${REFERENCE}=[${a}] ${lang}=[${b}]`);
        }
      }
    }
    expect(problems).toEqual([]);
  });

  it("leave no value empty, except the unit words English does not have", () => {
    /* 中文「個」、日文「件」這種量詞英文沒有對應的字，刻意留空 */
    const intentionallyEmpty = ["en/system:AdminPage.aiInProgressUnit"];
    const empty = [];
    for (const lang of LANGS) {
      for (const [ns, entries] of Object.entries(catalogs[lang])) {
        for (const [key, value] of Object.entries(entries)) {
          if (typeof value === "string" && value.trim() === "") empty.push(`${lang}/${ns}:${key}`);
        }
      }
    }
    expect(empty).toEqual(intentionallyEmpty);
  });
});

describe("translation keys used in source", () => {
  const srcDir = fileURLToPath(new URL("..", import.meta.url));

  function sourceFiles(dir, out = []) {
    for (const name of readdirSync(dir)) {
      const full = path.join(dir, name);
      if (statSync(full).isDirectory()) {
        if (name !== "locales") sourceFiles(full, out);
      } else if (/\.(js|jsx)$/.test(name) && !/\.test\./.test(name)) {
        out.push(full);
      }
    }
    return out;
  }

  it("all exist in the catalog", () => {
    const byNamespace = {};
    const anywhere = new Set();
    for (const [ns, entries] of Object.entries(catalogs[REFERENCE])) {
      byNamespace[ns] = new Set(Object.keys(entries).map(baseKey));
      for (const key of byNamespace[ns]) anywhere.add(key);
    }
    /* 第一個參數是不含 ${} 的字串常值的 t(...)，以及 <Trans i18nKey="..."> */
    const patterns = [
      /(?<![A-Za-z0-9_$.])t\(\s*(["'`])([^"'`$\n]+)\1\s*[,)]/g,
      /i18nKey=(["'])([^"']+)\1/g,
    ];
    let checked = 0;
    const missing = [];
    for (const file of sourceFiles(srcDir)) {
      for (const line of readFileSync(file, "utf8").split("\n")) {
        /* 註解裡的範例不算 */
        if (/^\s*(\/\/|\*|\/\*)/.test(line)) continue;
        for (const pattern of patterns) {
          for (const match of line.matchAll(pattern)) {
            const raw = match[2];
            const colon = raw.indexOf(":");
            const ns = colon > 0 ? raw.slice(0, colon) : null;
            const key = colon > 0 ? raw.slice(colon + 1) : raw;
            checked += 1;
            const found = ns && byNamespace[ns] ? byNamespace[ns].has(key) : anywhere.has(key);
            if (!found) missing.push(`${path.relative(srcDir, file).replace(/\\/g, "/")}: ${raw}`);
          }
        }
      }
    }
    /* 掃描器真的有在掃（否則永遠通過） */
    expect(checked).toBeGreaterThan(4000);
    expect(missing).toEqual([]);
  });
});
