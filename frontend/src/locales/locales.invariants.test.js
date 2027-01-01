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

/* 日文所有命名空間裡含有指定文字的 key，清單給測試用來確認舊用詞已全數清除 */
const jaValuesContaining = (text) => {
  const found = [];
  for (const [ns, entries] of Object.entries(catalogs.ja ?? {})) {
    for (const [key, value] of Object.entries(entries)) {
      if (typeof value === "string" && value.includes(text)) found.push(`ja/${ns}:${key}`);
    }
  }
  return found;
};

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

  it("calls a vm_request job a VM request, not a boot request", () => {
    /* vm_request 是建立機器的申請單，不是電源開機；三語都應與 JobsPage 一致。 */
    expect(catalogs.en.components["JobRow.kindVmRequest"]).toBe("VM request");
    expect(catalogs.ja.components["JobRow.kindVmRequest"]).toBe("VM 申請");
    expect(catalogs["zh-TW"].components["JobRow.kindVmRequest"]).toBe("VM 申請");
  });

  it("leave no value empty", () => {
    const empty = [];
    for (const lang of LANGS) {
      for (const [ns, entries] of Object.entries(catalogs[lang])) {
        for (const [key, value] of Object.entries(entries)) {
          if (typeof value === "string" && value.trim() === "") empty.push(`${lang}/${ns}:${key}`);
        }
      }
    }
    expect(empty).toEqual([]);
  });

  it("uses an English unit for concurrent requests instead of falling back to the Chinese counter", () => {
    /* 英文沒有量詞時留空會被 i18next 的 fallback 換成 zh-TW 的「個」，所以英文也要給實際單位字 */
    const unit = catalogs.en.system["AdminPage.aiInProgressUnit"];
    expect(unit.trim()).not.toBe("");
    expect(unit).not.toBe("個");
  });

  it("uses 却下 for the Japanese request review reject button, matching the rest of the page", () => {
    /* 同一頁的分頁、狀態、toast 與批次標題都用「却下」，按鈕與導覽文字也要跟著用 */
    expect(catalogs.ja.resource["RequestReviewPage.reject"]).toBe("却下");
    expect(catalogs.ja.resource["RequestReviewPage.reject"]).toBe(
      catalogs.ja.resource["BatchReviewPage.reject"],
    );
    expect(catalogs.ja.common["UserGuide.requestReview.batch.text"]).toContain("「却下」");
    expect(catalogs.ja.common["UserGuide.requestReview.decision.title"]).toContain("却下");
  });

  it("calls quick practice クイック練習 in every Japanese namespace", () => {
    /* 側欄、頁面標題與來源徽章用的都是「クイック練習」，資源管理頁的群組標籤也要一致 */
    expect(jaValuesContaining("クイック演習")).toEqual([]);
    expect(catalogs.ja.resource["ResourceMgmtPage.quickPracticeEnvironment"]).toBe("クイック練習環境");
    expect(catalogs.ja.personal["QuickCreatePage.title"]).toBe("クイック練習");
    expect(catalogs.ja.components["MachineKind.quickPractice"]).toBe("クイック練習");
  });

  it("names the Japanese LDAP login tab as the actual login page tab", () => {
    /* 說明引用的分頁名稱必須和登入頁實際顯示的一致 */
    const tab = catalogs.ja.login["LoginPage.campusAccount"];
    expect(tab).toBe("学内アカウント");
    expect(catalogs.ja.system["LdapTab.loginSectionDesc"]).toContain(`「${tab}」`);
    expect(catalogs.ja.common["UserGuide.ldap.intro.text"]).toContain(`「${tab}」`);
    expect(jaValuesContaining("キャンパスアカウント")).toEqual([]);
  });

  it("does not use 停権 for account suspension in Japanese", () => {
    /* 挖礦事件的停權動作要用日文一般的「利用停止」，按鈕、狀態與 toast 要一致 */
    expect(jaValuesContaining("停権")).toEqual([]);
    expect(catalogs.ja.system["MiningIncidentsPanel.ban"]).toBe("利用停止");
    expect(catalogs.ja.system["MiningIncidentsPanel.banConfirmTitle"]).toBe(
      "アカウントを利用停止にしますか？",
    );
    expect(catalogs.ja.system["MiningIncidentsPanel.confirmBan"]).toBe("利用停止を確定");
    expect(catalogs.ja.system["MiningIncidentsPanel.statusBanned"]).toBe("利用停止済み");
    expect(catalogs.ja.system["GovernanceTab.miningDesc"]).toContain("利用停止");
  });

  it("uses 一時停止 consistently in the Japanese detected mining ban message", () => {
    /* 尚未暫停的事件要說 VM 的一時停止，括號不能插在動詞中間 */
    expect(catalogs.ja.system["MiningIncidentsPanel.banConfirmMessageDetected"]).toBe(
      "VMID {{vmid}} の所有者アカウントは停止されます（サインイン不可）。この事件はまだ一時停止されていないため、VM が稼働している可能性があります。利用停止時に VM の一時停止を試みますが、失敗した場合は VM が稼働し続けるため、別途手動で停止してください。この操作はユーザー管理画面から管理者が元に戻せます。",
    );
  });

  it("points the Japanese feedback empty state at the real About tab name", () => {
    /* 「SkyLab について」是分頁內的卡片標題，不是分頁列的名稱 */
    const tabAbout = catalogs.ja.personal["AccountSettingsPage.tabAbout"];
    expect(tabAbout).toBe("このアプリについて");
    const hint = catalogs.ja.system["FeedbackPage.emptyNoneHint"];
    expect(hint).toContain(`アカウント設定 › ${tabAbout}`);
    expect(hint).not.toContain("SkyLab について");
    expect(catalogs.ja.personal["AboutTab.title"]).toBe("SkyLab について");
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

  /* i18n/index.js 的 defaultNS；i18n.t 沒帶 ns 選項時只查這個命名空間 */
  const DEFAULT_NS = "common";

  const byNamespace = {};
  const rawKeysByNamespace = {};
  const anywhere = new Set();
  const anywhereRawKeys = [];
  const knownFirstSegments = new Set();
  for (const [ns, entries] of Object.entries(catalogs[REFERENCE])) {
    byNamespace[ns] = new Set(Object.keys(entries).map(baseKey));
    rawKeysByNamespace[ns] = Object.keys(entries);
    for (const key of byNamespace[ns]) anywhere.add(key);
    for (const key of rawKeysByNamespace[ns]) {
      anywhereRawKeys.push(key);
      knownFirstSegments.add(key.split(".")[0]);
    }
  }

  /* { ns } 要查指定的命名空間；{ anywhere: true } 只能確認在某個命名空間存在 */
  function keyExists(resolved, key) {
    if (resolved.anywhere || !resolved.ns) return anywhere.has(baseKey(key));
    return byNamespace[resolved.ns]?.has(baseKey(key)) ?? false;
  }

  /* 模板字串 `Prefix.${變數}` 只知道前綴：至少要有一個 key 以它開頭 */
  function prefixExists(resolved, prefix) {
    const pool = resolved.anywhere || !resolved.ns || !rawKeysByNamespace[resolved.ns]
      ? anywhereRawKeys
      : rawKeysByNamespace[resolved.ns];
    return pool.some((key) => key.startsWith(prefix));
  }

  function splitNamespace(raw) {
    const colon = raw.indexOf(":");
    return colon > 0
      ? { ns: raw.slice(0, colon), key: raw.slice(colon + 1) }
      : { ns: null, key: raw };
  }

  /* 檔案只宣告一組 useTranslation 命名空間時回傳它；變數、陣列或多組都無法判定 */
  function fileNamespace(text) {
    const found = new Set();
    for (const match of text.matchAll(/useTranslation\(\s*(["'])([^"']+)\1/g)) found.add(match[2]);
    for (const match of text.matchAll(/useTranslation\(\s*\)/g)) found.add(DEFAULT_NS);
    if (/useTranslation\(\s*[^"'\s\)]/.test(text)) return null;
    return found.size === 1 ? [...found][0] : null;
  }

  /* 檔案內把 i18n.t 包成 t／defaultT 這類函式的命名空間；同名有多組時回傳 null */
  function wrapperNamespaces(text) {
    const byName = new Map();
    const record = (name, start) => {
      const windowText = text.slice(start, start + 600);
      const callAt = windowText.indexOf("i18n.t(");
      if (callAt < 0) return;
      const nsMatch = windowText.slice(callAt).match(/\bns:\s*(["'])([^"']+)\1/);
      if (nsMatch) {
        const set = byName.get(name) ?? new Set();
        set.add(nsMatch[2]);
        byName.set(name, set);
      }
    };
    for (const match of text.matchAll(/(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*(?:\([^)]*\)|[A-Za-z_]\w*)\s*=>/g)) {
      record(match[1], match.index);
    }
    for (const match of text.matchAll(/function\s+([A-Za-z_]\w*)\s*\([^)]*\)\s*\{/g)) {
      record(match[1], match.index);
    }
    const resolved = new Map();
    for (const [name, set] of byName) resolved.set(name, set.size === 1 ? [...set][0] : null);
    return resolved;
  }

  /* 從開括號掃到對應的閉括號，字串與模板字串裡的括號不算數 */
  function callEndIndex(text, openParenIndex) {
    let depth = 0;
    const stack = [{ kind: "code", braces: 0, fromTemplate: false }];
    for (let i = openParenIndex; i < text.length; i++) {
      const ch = text[i];
      const top = stack[stack.length - 1];
      if (top.kind === "string") {
        if (ch === "\\") i++;
        else if (ch === top.quote) stack.pop();
        continue;
      }
      if (top.kind === "template") {
        if (ch === "\\") i++;
        else if (ch === "`") stack.pop();
        else if (ch === "$" && text[i + 1] === "{") {
          stack.push({ kind: "code", braces: 1, fromTemplate: true });
          i++;
        }
        continue;
      }
      if (ch === '"' || ch === "'") stack.push({ kind: "string", quote: ch });
      else if (ch === "`") stack.push({ kind: "template" });
      else if (ch === "(") depth += 1;
      else if (ch === ")") {
        depth -= 1;
        if (depth === 0) return i;
      } else if (top.fromTemplate && ch === "{") top.braces += 1;
      else if (top.fromTemplate && ch === "}") {
        top.braces -= 1;
        if (top.braces === 0) stack.pop();
      }
    }
    return text.length - 1;
  }

  /* 只認呼叫最外層的 ns 選項：巢狀 t(...) 裡的 ns 屬於內層呼叫，不適用外層 key */
  function findNsOption(optionsText) {
    let quote = null;
    let paren = 0;
    for (let i = 0; i < optionsText.length; i++) {
      const ch = optionsText[i];
      if (quote) {
        if (ch === "\\") i++;
        else if (ch === quote) quote = null;
        continue;
      }
      if (ch === '"' || ch === "'") {
        quote = ch;
        continue;
      }
      if (ch === "(") paren += 1;
      else if (ch === ")") paren -= 1;
      else if (paren === 0 && ch === "n" && optionsText.startsWith("ns", i)
        && !/[A-Za-z0-9_$]/.test(optionsText[i - 1] ?? "")) {
        let j = i + 2;
        while (optionsText[j] === " " || optionsText[j] === "\t") j++;
        if (optionsText[j] !== ":") continue;
        j++;
        while (optionsText[j] === " " || optionsText[j] === "\t") j++;
        const q = optionsText[j];
        if (q === '"' || q === "'") {
          return { found: true, value: optionsText.slice(j + 1, optionsText.indexOf(q, j + 1)) };
        }
        return { found: true, value: null };
      }
    }
    return { found: false };
  }

  /* 呼叫帶 ns 選項、i18n.t 沒帶選項、包好的 t、檔案單一命名空間，
     依序決定要查哪個命名空間；t 由參數傳入或有多組命名空間時只能退回 anywhere */
  function resolveCallNamespace(callee, optionsText, singleNs, wrappers) {
    const nsOption = findNsOption(optionsText);
    if (nsOption.found) return nsOption.value ? { ns: nsOption.value } : { anywhere: true };
    if (callee === "i18n.t") return { ns: DEFAULT_NS };
    const wrapperNs = wrappers.get(callee);
    if (wrapperNs) return { ns: wrapperNs };
    if (singleNs) return { ns: singleNs };
    return { anywhere: true };
  }

  /* 回傳第一個參數的文字與它在原文結束的位置（最上層逗號或呼叫的閉括號） */
  function splitFirstArgument(text, openParenIndex, endIndex) {
    let paren = 0;
    let brace = 0;
    let bracket = 0;
    const stack = [{ kind: "code", interp: false, braces: 0 }];
    for (let i = openParenIndex + 1; i < endIndex; i++) {
      const ch = text[i];
      const top = stack[stack.length - 1];
      if (top.kind === "string") {
        if (ch === "\\") i++;
        else if (ch === top.quote) stack.pop();
        continue;
      }
      if (top.kind === "template") {
        if (ch === "\\") i++;
        else if (ch === "`") stack.pop();
        else if (ch === "$" && text[i + 1] === "{") {
          stack.push({ kind: "code", interp: true, braces: 1 });
          i++;
        }
        continue;
      }
      if (ch === '"' || ch === "'") stack.push({ kind: "string", quote: ch });
      else if (ch === "`") stack.push({ kind: "template" });
      else if (ch === "(") paren += 1;
      else if (ch === ")") paren -= 1;
      else if (ch === "[") bracket += 1;
      else if (ch === "]") bracket -= 1;
      else if (ch === "{") {
        if (top.interp) top.braces += 1;
        else brace += 1;
      } else if (ch === "}") {
        if (top.interp) {
          top.braces -= 1;
          if (top.braces === 0) stack.pop();
        } else brace -= 1;
      } else if (ch === "," && paren === 0 && brace === 0 && bracket === 0) {
        return { first: text.slice(openParenIndex + 1, i), restStart: i + 1 };
      }
    }
    return { first: text.slice(openParenIndex + 1, endIndex), restStart: endIndex };
  }

  function inCommentLine(text, index) {
    const lineStart = text.lastIndexOf("\n", index - 1) + 1;
    return /^\s*(\/\/|\*|\/\*)/.test(text.slice(lineStart, index));
  }

  function relativePath(file) {
    return path.relative(srcDir, file).replace(/\\/g, "/");
  }

  it("all exist in the catalog", () => {
    let checked = 0;
    const missing = [];
    const callPattern = /(?<![A-Za-z0-9_$.])(i18n\.)?t\(/g;
    const literalPattern = /("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`)/g;
    for (const file of sourceFiles(srcDir)) {
      const text = readFileSync(file, "utf8");
      const singleNs = fileNamespace(text);
      const wrappers = wrapperNamespaces(text);
      for (const match of text.matchAll(callPattern)) {
        if (inCommentLine(text, match.index)) continue;
        const callee = match[1] ? "i18n.t" : "t";
        const openParen = match.index + match[0].length - 1;
        const end = callEndIndex(text, openParen);
        const { first, restStart } = splitFirstArgument(text, openParen, end);
        const resolved = resolveCallNamespace(callee, text.slice(restStart, end), singleNs, wrappers);
        /* 第一參數可能是常值、三元運算式或模板字串：裡面的每個字串常值都要查，
           但比較運算元（如 action === "approved"）不是 key，不算 */
        for (const literal of first.matchAll(literalPattern)) {
          const before = first.slice(0, literal.index).trimEnd();
          const after = first.slice(literal.index + literal[0].length).trimStart();
          const prevOk = before === "" || before.endsWith("?") || before.endsWith(":")
            || before.endsWith("||") || before.endsWith("&&") || before.endsWith("(") || before.endsWith("[");
          const nextOk = after === "" || after.startsWith("?") || after.startsWith(":")
            || after.startsWith("||") || after.startsWith("&&") || after.startsWith("??")
            || after.startsWith(")") || after.startsWith("+") || after.startsWith("]") || after.startsWith("}");
          if (!prevOk || !nextOk) continue;
          const raw = literal[1];
          const content = raw.slice(1, -1);
          if (!content) continue;
          const dollar = raw.startsWith("`") ? content.indexOf("${") : -1;
          if (dollar >= 0 || content.endsWith(".")) {
            const prefix = dollar >= 0 ? content.slice(0, dollar) : content;
            if (!prefix) continue;
            const { ns: colonNs, key } = splitNamespace(prefix);
            checked += 1;
            if (!prefixExists(colonNs ? { ns: colonNs } : resolved, key)) {
              missing.push(`${relativePath(file)}: ${raw}`);
            }
            continue;
          }
          const { ns: colonNs, key } = splitNamespace(content);
          checked += 1;
          if (!keyExists(colonNs ? { ns: colonNs } : resolved, key)) {
            missing.push(`${relativePath(file)}: ${content}`);
          }
        }
      }
      for (const match of text.matchAll(/i18nKey=(["'])([^"']+)\1/g)) {
        if (inCommentLine(text, match.index)) continue;
        /* RotatingWelcome 自己用 ns 預設 login 讀 key，呼叫端的命名空間不適用；
           其他 i18nKey 元件（Trans、ColTitle）用同檔的 t */
        const tags = [...text.slice(0, match.index).matchAll(/<([A-Z][A-Za-z0-9]*)/g)];
        const tag = tags.length ? tags[tags.length - 1][1] : null;
        const resolved = tag === "RotatingWelcome"
          ? { ns: "login" }
          : singleNs
            ? { ns: singleNs }
            : { anywhere: true };
        checked += 1;
        if (!keyExists(resolved, match[2])) missing.push(`${relativePath(file)}: ${match[2]}`);
      }
    }
    /* 掃描器真的有在掃（否則永遠通過） */
    expect(checked).toBeGreaterThan(4000);
    expect(missing).toEqual([]);
  });

  it("string constants that look like translation keys exist", () => {
    /* 對照表（CALL_TYPE_LABELS 這種）裡的 key 不經 t(常值)，上面的檢查看不到：
       前綴是語系檔既有前綴、形狀是 Prefix.suffix 的字串常值一律要存在。
       檔案只用一組命名空間時照該組查，否則只能確認在某個命名空間存在。 */
    let checked = 0;
    const missing = [];
    /* 前綴是語系檔既有前綴的形狀，但用途不是翻譯：欄寬存在 localStorage 的 key */
    const nonTranslationConstants = new Set(["aiJudge.weekColumnWidth", "aiJudge.chatColumnWidth"]);
    const stringPattern = /("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')/g;
    const stripLineComment = (line) => {
      let quote = null;
      for (let i = 0; i < line.length; i++) {
        const ch = line[i];
        if (quote) {
          if (ch === "\\") i++;
          else if (ch === quote) quote = null;
        } else if (ch === '"' || ch === "'") {
          quote = ch;
        } else if (ch === "/" && line[i + 1] === "/") {
          return line.slice(0, i);
        }
      }
      return line;
    };
    for (const file of sourceFiles(srcDir)) {
      const text = readFileSync(file, "utf8");
      const singleNs = fileNamespace(text);
      /* t(...) 呼叫內的字串（連三元運算式裡的分支）與 i18nKey 已由上面的檢查重複查過，
         且要看呼叫端的 ns 選項，這裡不重複查 */
      const coveredRanges = [];
      const callPattern = /(?<![A-Za-z0-9_$.])(i18n\.)?t\(/g;
      for (const match of text.matchAll(callPattern)) {
        if (inCommentLine(text, match.index)) continue;
        coveredRanges.push([match.index, callEndIndex(text, match.index + match[0].length - 1)]);
      }
      for (const match of text.matchAll(/i18nKey=(["'])([^"']+)\1/g)) {
        coveredRanges.push([match.index, match.index + match[0].length]);
      }
      const lines = text.split("\n");
      let lineOffset = 0;
      for (let lineNo = 0; lineNo < lines.length; lineNo++) {
        /* 註解裡的範例不算 */
        if (/^\s*(\/\/|\*|\/\*)/.test(lines[lineNo])) {
          lineOffset += lines[lineNo].length + 1;
          continue;
        }
        const code = stripLineComment(lines[lineNo]);
        for (const match of code.matchAll(stringPattern)) {
          if (coveredRanges.some(([start, end]) => lineOffset + match.index >= start && lineOffset + match.index <= end)) continue;
          const value = match[1].slice(1, -1);
          if (!/^[A-Za-z][\w]*(\.[\w]+)+$/.test(value)) continue;
          if (!knownFirstSegments.has(value.split(".")[0])) continue;
          if (nonTranslationConstants.has(value)) continue;
          checked += 1;
          const resolved = singleNs ? { ns: singleNs } : { anywhere: true };
          if (keyExists(resolved, value)) continue;
          /* 前綴常值（如 const P = "UserGuide.classWorkspace"，後面接 `.xxx` 組 key）：
             只要該命名空間有以它為前綴的 key 就算通過 */
          const pool = resolved.anywhere || !resolved.ns || !rawKeysByNamespace[resolved.ns]
            ? anywhereRawKeys
            : rawKeysByNamespace[resolved.ns];
          if (pool.some((key) => key.startsWith(`${value}.`))) continue;
          missing.push(`${relativePath(file)}:${lineNo + 1}: ${value}`);
        }
        lineOffset += lines[lineNo].length + 1;
      }
    }
    /* 掃描器真的有在掃（否則永遠通過） */
    expect(checked).toBeGreaterThan(1000);
    expect(missing).toEqual([]);
  });

  /* 動態前綴至少要有一個點：沒有點的模板字串（如 SVG 路徑 `M${x}`、編號 `P${n}`、
     React key `s${i}`）不是翻譯 key 的前綴，收進來會讓所有以該單一字母開頭的
     key 都被誤認有引用，死字串檢查就抓不到 */
  function collectDynamicPrefixes(contents) {
    const prefixes = new Set();
    for (const text of contents) {
      for (const match of text.matchAll(/`([A-Za-z][A-Za-z0-9_]*\.[A-Za-z0-9_.]*)\$\{/g)) {
        prefixes.add(match[1]);
      }
    }
    return prefixes;
  }

  it("collects only dotted dynamic prefixes, not single-letter template prefixes", () => {
    const prefixes = collectDynamicPrefixes([
      "`M${corner} ${tabHeight}`",
      "`L${a} ${b}`",
      "`C${x} ${y}`",
      "`Q${w} ${h}`",
      "`M${x0},${y0} C${x1},${y1}`",
      "`P${sortOrder + 1}`",
      "`s${i}`",
      "`UserGuide.${section}.${id}`",
      "`QuickTemplateFormPage.${field}`",
    ]);
    expect([...prefixes].sort()).toEqual(["QuickTemplateFormPage.", "UserGuide."]);
  });

  it("every personal key is referenced, literally or through a dynamic prefix", () => {
    /* 死字串會讓維護者照舊翻譯、也可能誤以為功能還存在（例如已移除的檢查流程）。
     * 引用形式有兩種：字面 key（包括先存成常數再傳給 t），以及 `Prefix.${...}` 這種
     * 樣板字串組出的 key；後者的靜態前綴從原始碼收集，不另外維護白名單。 */
    const files = sourceFiles(srcDir);
    expect(files.length).toBeGreaterThan(100);
    const contents = files.map((file) => readFileSync(file, "utf8"));
    const joined = contents.join("\n");
    const prefixes = collectDynamicPrefixes(contents);
    const unused = [];
    for (const key of Object.keys(catalogs[REFERENCE].personal)) {
      const base = baseKey(key);
      const literal = [`"${base}"`, `'${base}'`, `\`${base}\``].some((quoted) => joined.includes(quoted));
      const dynamic = [...prefixes].some((prefix) => base.startsWith(prefix));
      if (!literal && !dynamic) unused.push(key);
    }
    expect(unused).toEqual([]);
  });
});
