import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  formatDuration,
  formatModelDisplay,
  formatTokens,
  formatTokensAxis,
  usageEvidence,
} from "./aiFormat";

const tokenCount = fc.oneof(
  fc.integer({ min: 0, max: 999 }),
  fc.integer({ min: 1_000, max: 999_999 }),
  fc.integer({ min: 1_000_000, max: 50_000_000_000 }),
);

describe("formatTokensAxis properties", () => {
  // Regression: ba69c919 刻度跟統計數字同一套 K／M 寫法，只是整數不帶「.0」
  it("matches formatTokens except that a trailing .0 is dropped", async () => {
    await fc.assert(
      fc.property(tokenCount, (n) => {
        expect(formatTokensAxis(n)).toBe(formatTokens(n).replace(/\.0(?=[KM]$)/, ""));
      }),
    );
  });

  it("never shows a .0 before the unit", async () => {
    await fc.assert(
      fc.property(fc.double({ min: 0, max: 1e12, noNaN: true }), (n) => {
        expect(formatTokensAxis(n)).not.toMatch(/\.0[KM]?$/);
      }),
    );
  });
});

describe("formatTokens properties", () => {
  it("shows a mantissa of at most one decimal and never NaN for any count", async () => {
    await fc.assert(
      fc.property(tokenCount, (n) => {
        expect(formatTokens(n)).toMatch(/^\d+(\.\d)?[KM]?$/);
      }),
    );
  });

  /* 999,950 這種接近一百萬的數：toFixed(1) 進位成 1000.0，寫成「1000.0K」而不是「1.0M」。
     K／M 寫法的慣例是 K 的數字小於 1000（沒有註解明寫，屬於慣例） */
  // 修正前的反例：formatTokens(999950) 回 "1000.0K"
  it("keeps the K mantissa below 1000 (switches to M instead of 1000.0K)", async () => {
    await fc.assert(
      fc.property(fc.integer({ min: 1_000, max: 999_999 }), (n) => {
        const label = formatTokens(n);
        if (label.endsWith("K")) expect(Number(label.slice(0, -1))).toBeLessThan(1000);
      }),
    );
  });

  it("returns the placeholder for null or undefined", async () => {
    await fc.assert(
      fc.property(fc.constantFrom(null, undefined), (n) => {
        expect(formatTokens(n)).toBe("—");
        expect(formatDuration(n)).toBe("—");
      }),
    );
  });
});

/* 伺服器目錄名稱（不會出現 / \ 與 models-- 的一段） */
const segment = fc.stringMatching(/^[A-Za-z0-9_.][A-Za-z0-9_.-]{0,11}$/).filter((s) => !s.includes("models--") && !s.includes("--"));
const hfName = fc.stringMatching(/^[A-Za-z0-9][A-Za-z0-9_.]{0,11}$/);

describe("formatModelDisplay properties", () => {
  it("shows only the last path segment of a POSIX or Windows absolute path", async () => {
    await fc.assert(
      fc.property(
        fc.constantFrom("/", "C:\\", "D:/", "\\"),
        fc.array(segment, { minLength: 1, maxLength: 5 }),
        fc.constantFrom("/", "\\"),
        (root, segments, separator) => {
          const path = root + segments.join(separator);
          expect(formatModelDisplay(path)).toBe(segments.at(-1));
        },
      ),
    );
  });

  it("turns a POSIX Hugging Face cache path into org/name without leaking directories", async () => {
    await fc.assert(
      fc.property(fc.array(segment, { maxLength: 4 }), hfName, hfName, fc.array(segment, { maxLength: 3 }), (before, org, name, after) => {
        const path = `/${[...before, `models--${org}--${name}`, ...after].join("/")}`;
        expect(formatModelDisplay(path)).toBe(`${org}/${name}`);
      }),
    );
  });

  /* 註解：「模型名稱只顯示公開可辨識的部分：HF 快取目錄 models--org--name → org/name，
     絕對路徑只留最後一段，不把伺服器路徑露給使用者」；函式本身也認得 Windows 絕對路徑。
     但比對 models-- 的正規表示式只排除「/」，Windows 的「\」路徑會把後面的目錄一起帶出來 */
  // 已知不符：C:\a\models--a--a\b 顯示成 "a/a\b"，漏出 snapshots 之類的目錄
  it.fails("turns a Windows Hugging Face cache path into org/name without leaking directories", async () => {
    await fc.assert(
      fc.property(fc.array(segment, { maxLength: 4 }), hfName, hfName, fc.array(segment, { maxLength: 3 }), (before, org, name, after) => {
        const path = `C:\\${[...before, `models--${org}--${name}`, ...after].join("\\")}`;
        expect(formatModelDisplay(path)).toBe(`${org}/${name}`);
      }),
    );
  });

  it("is total over strings and blank input and is stable under surrounding whitespace", async () => {
    await fc.assert(
      fc.property(fc.string({ unit: "binary", maxLength: 40 }), fc.stringMatching(/^[ \t\n]{0,3}$/), (name, pad) => {
        const shown = formatModelDisplay(name);
        expect(typeof shown).toBe("string");
        expect(shown.length).toBeGreaterThan(0);
        expect(formatModelDisplay(pad + name + pad)).toBe(shown);
      }),
    );
  });
});

const KNOWN_EVIDENCE = new Set([
  "success",
  null,
  "cancelled",
  "429 rate_limit",
  "server_busy",
  "timeout",
  "error",
  "upstream_unavailable",
  "upstream_stream_error",
  "incomplete_stream",
  "downstream_response_error",
  "empty_choices",
]);

describe("usageEvidence properties", () => {
  it("never echoes free-form exception text: only fixed codes or HTTP nnn", async () => {
    const status = fc.oneof(fc.constantFrom("success", 200, "200", "ok", "error", "failed", "cancelled", 500), fc.string());
    const message = fc.oneof(
      fc.string({ unit: "binary", maxLength: 40 }),
      fc.stringMatching(/^upstream_http_\d{3}$/),
      fc.constantFrom("queue_full", "read_timeout", "upstream_unavailable", "empty_choices", null, undefined),
    );
    await fc.assert(
      fc.property(status, message, fc.boolean(), (callStatus, errorMessage, reported) => {
        const evidence = usageEvidence({ status: callStatus, error_message: errorMessage, usage_reported: reported });
        if (typeof evidence === "string" && /^HTTP \d{3}$/.test(evidence)) {
          expect(errorMessage).toBe(`upstream_http_${evidence.slice(5)}`);
        } else {
          expect(KNOWN_EVIDENCE.has(evidence)).toBe(true);
        }
      }),
    );
  });
});
