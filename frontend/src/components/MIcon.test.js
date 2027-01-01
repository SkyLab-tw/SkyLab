import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

/**
 * MIcon 用 ligature 顯示圖示：名稱寫錯不會報錯，只會靜靜渲染成一個豆腐方塊。
 * 「監控」分頁就是這樣壞了很久（icon: "monitoring" 不在這套字型裡）。
 *
 * 名稱會以好幾種寫法出現在原始碼裡：<MIcon name="x">、條件式的
 * name={條件 ? "a" : "b"}、物件裡的 icon: "x"、以及 EmptyState 這類元件的
 * icon="x" 屬性與 icon={...} 運算式。只掃其中一種寫法，寫錯的名稱照樣能
 * 通過測試，所以這裡把這幾種寫法都掃進來。
 */
const FONT_TYPES = "node_modules/@material-design-icons/font/index.d.ts";

function availableIcons() {
  return new Set(readFileSync(FONT_TYPES, "utf8").match(/"[a-z0-9_]+"/g).map((token) => token.slice(1, -1)));
}

function sourceFiles(dir, found = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) sourceFiles(path, found);
    else if (/\.jsx?$/.test(entry.name) && !/\.test\.jsx?$/.test(entry.name)) found.push(path);
  }
  return found;
}

/**
 * 從 openIndex（指向 { 的位置）讀出配對的 }，回傳括號內的運算式與
 * } 後面的位置。字串與範本字串裡的括號不算數，巢狀的 { } 照樣配對。
 */
function readBracedExpression(source, openIndex) {
  let depth = 0;
  let i = openIndex;
  while (i < source.length) {
    const ch = source[i];
    if (ch === '"' || ch === "'" || ch === "`") {
      i++;
      while (i < source.length && source[i] !== ch) {
        if (source[i] === "\\") i++;
        i++;
      }
    } else if (ch === "{") {
      depth++;
    } else if (ch === "}") {
      depth--;
      if (depth === 0) return { expression: source.slice(openIndex + 1, i), end: i + 1 };
    }
    i++;
  }
  throw new Error(`Unbalanced braces starting at ${openIndex}`);
}

/**
 * 運算式裡只有直接接在 ?、:、||、??、&& 後面的字串常值才是圖示名稱候選。
 * 括號 [...] 裡的字串是查表的鍵（例如 KIND_ICON[key ?? "other"]），
 * 比較式裡的字串是狀態值（例如 state === "copied"），都不是圖示名稱。
 */
function expressionIconNames(expression) {
  const trimmed = expression.trim();
  const wholeLiteral = /^"([^"]+)"$/.exec(trimmed) || /^'([^']+)'$/.exec(trimmed);
  if (wholeLiteral) return [wholeLiteral[1]];

  const names = [];
  let bracketDepth = 0;
  let expectLiteral = false;
  let i = 0;
  while (i < expression.length) {
    const ch = expression[i];
    if (ch === '"' || ch === "'" || ch === "`") {
      let end = i + 1;
      while (end < expression.length && expression[end] !== ch) {
        if (expression[end] === "\\") end++;
        end++;
      }
      if (expectLiteral && bracketDepth === 0) names.push(expression.slice(i + 1, end));
      expectLiteral = false;
      i = end + 1;
      continue;
    }
    if (ch === "[") {
      bracketDepth++;
      expectLiteral = false;
    } else if (ch === "]") {
      bracketDepth--;
      expectLiteral = false;
    } else if (ch === "?" && expression[i + 1] === "?") {
      expectLiteral = bracketDepth === 0;
      i++;
    } else if (ch === "?" && expression[i + 1] === ".") {
      // 選用鏈 ?.，不是三元運算式
      expectLiteral = false;
      i++;
    } else if (ch === "?" || ch === ":") {
      expectLiteral = bracketDepth === 0;
    } else if ((ch === "|" && expression[i + 1] === "|") || (ch === "&" && expression[i + 1] === "&")) {
      expectLiteral = bracketDepth === 0;
      i++;
    } else if (!/\s/.test(ch)) {
      expectLiteral = false;
    }
    i++;
  }
  return names;
}

/**
 * 掃出每個 <MIcon> 標籤的 name 屬性：name="x" 直接收，name={...} 用配對
 * 括號讀出運算式再取字串常值。標籤可能跨行，也可能前面有帶 { } 的屬性。
 */
function mIconNames(source) {
  const names = [];
  let from = 0;
  while (from < source.length) {
    const start = source.indexOf("<MIcon", from);
    if (start === -1) return names;
    const next = source[start + 6];
    if (next !== undefined && !/[\s/>]/.test(next)) {
      from = start + 6;
      continue;
    }
    let i = start + 6;
    let depth = 0;
    while (i < source.length) {
      const ch = source[i];
      if (ch === "{") {
        depth++;
      } else if (ch === "}") {
        depth--;
      } else if (ch === ">" && depth === 0) {
        break;
      } else if (depth === 0 && source.startsWith("name=", i)) {
        const valueAt = i + 5;
        if (source[valueAt] === '"') {
          const end = source.indexOf('"', valueAt + 1);
          names.push(source.slice(valueAt + 1, end));
          i = end + 1;
          continue;
        }
        if (source[valueAt] === "{") {
          const { expression, end } = readBracedExpression(source, valueAt);
          names.push(...expressionIconNames(expression));
          i = end;
          continue;
        }
      }
      i++;
    }
    from = i + 1;
  }
  return names;
}

/**
 * 掃出所有元件的 icon 屬性（EmptyState、ErrorState、StatusBadge 等），
 * 包括 icon="x" 與 icon={...} 兩種寫法。前面要求空白或行首，避免誤掃
 * data-icon 這類屬性。
 */
function iconPropNames(source) {
  const names = [];
  for (const match of source.matchAll(/(?:^|\s)icon=(?:"([^"]+)"|\{)/gm)) {
    if (match[1] !== undefined) {
      names.push(match[1]);
    } else {
      const { expression } = readBracedExpression(source, match.index + match[0].length - 1);
      names.push(...expressionIconNames(expression));
    }
  }
  return names;
}

describe("圖示名稱掃描", () => {
  it("條件式運算式取 ? 與 : 後面的字串，比較式裡的狀態值不算", () => {
    expect(expressionIconNames('copied ? "check" : "content_copy"')).toEqual(["check", "content_copy"]);
    expect(
      expressionIconNames('copyState === "copied" ? "check" : copyState === "selected" ? "select_all" : "content_copy"'),
    ).toEqual(["check", "select_all", "content_copy"]);
  });

  it("|| 與 ?? 後面的預設值算圖示名稱，查表鍵不算", () => {
    expect(expressionIconNames('reminder.icon || "notifications"')).toEqual(["notifications"]);
    expect(expressionIconNames('KIND_ICON[dev?.kind ?? "other"]')).toEqual([]);
    expect(expressionIconNames("STATE_ICONS[install.state] ?? STATE_ICONS.idle")).toEqual([]);
  });

  it("整個運算式就是一個字串常值時照樣收", () => {
    expect(expressionIconNames('"check"')).toEqual(["check"]);
  });

  it("mIconNames 掃得到跨行的標籤與 name={...} 運算式", () => {
    expect(mIconNames('<MIcon\n  name="warning"\n  size={16}\n/>')).toEqual(["warning"]);
    expect(mIconNames('<MIcon name={copied ? "check" : "content_copy"} size={16} />')).toEqual([
      "check",
      "content_copy",
    ]);
    expect(mIconNames('<MIcon size={16} name={KIND_ICON[dev?.kind ?? "other"]} />')).toEqual([]);
  });

  it("iconPropNames 掃得到 icon 屬性與 icon={...} 運算式，變數不算", () => {
    expect(iconPropNames('<EmptyState icon="monitoring" title="x" />')).toEqual(["monitoring"]);
    expect(iconPropNames('<Modal icon={hasFilter ? "search_off" : "receipt_long"} />')).toEqual([
      "search_off",
      "receipt_long",
    ]);
    expect(iconPropNames("<StatusBadge icon={info.icon} />")).toEqual([]);
    expect(iconPropNames('<i data-icon="warning" />')).toEqual([]);
  });
});

describe("MIcon 圖示名稱", () => {
  it("每個用到的名稱都存在於 material-icons-outlined", () => {
    const available = availableIcons();
    const unknown = new Map();
    const seen = new Set();

    for (const file of sourceFiles("src")) {
      const source = readFileSync(file, "utf8");
      const names = [
        ...mIconNames(source),
        ...iconPropNames(source),
        ...source.matchAll(/\bicon:\s*"([a-z0-9_]+)"/g).map((match) => match[1]),
      ];
      for (const name of names) {
        seen.add(name);
        if (available.has(name)) continue;
        if (!unknown.has(name)) unknown.set(name, file);
      }
    }

    // 掃描器壞掉時下面的檢查會空過：實際掃到的名稱數量遠高於這個下限，
    // 數量掉下來代表掃描邏輯壞了，不代表圖示真的都合法。
    expect(seen.size).toBeGreaterThanOrEqual(200);
    expect(Object.fromEntries(unknown)).toEqual({});
  });
});
