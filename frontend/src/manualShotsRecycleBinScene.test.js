import { describe, expect, test } from "vitest";
import recycleBinScene from "../../website/scripts/manual-shots/scenes/recycle-bin.mjs";

// The source filter stopped being a native <select> when RecycleBinPage switched
// to SegmentedControl (2026-12-12): there is no <select> on the page, so the old
// s02 waited on a missing element and timed out in both languages. Drive s02
// against a fake page that has only the SegmentedControl shapes and no <select>,
// in both its expanded (segments) and collapsed (trigger + listbox) forms.
class FakeLocator {
  constructor(state, desc, meta = {}) {
    this.state = state;
    this.desc = desc;
    this.meta = meta;
  }

  locator(selector, opts) {
    return new FakeLocator(this.state, `${this.desc} > locator(${selector})`, { selector, opts });
  }

  first() {
    return new FakeLocator(this.state, `${this.desc}.first()`, this.meta);
  }

  nth(index) {
    return new FakeLocator(this.state, `${this.desc}.nth(${index})`, this.meta);
  }

  getByRole(role, opts = {}) {
    return new FakeLocator(this.state, `${this.desc} > getByRole(${role})`, { role, name: opts.name });
  }

  async count() {
    if (this.meta.selector?.includes('aria-haspopup="listbox"')) return this.state.collapsed ? 1 : 0;
    return 1;
  }

  async waitFor() {
    if (this.meta.role === "listbox" && !this.state.menuOpen) {
      throw new Error("Timeout 10000ms exceeded waiting for listbox");
    }
  }

  async boundingBox() {
    if (this.meta.selector === "select" || this.desc.includes('locator("select")')) {
      throw new Error("Timeout 10000ms exceeded waiting for locator('select')");
    }
    return { x: 340, y: 100, width: 1100, height: 600 };
  }

  async evaluateAll(fn, arg) {
    if (this.desc.includes("thead th")) {
      const headers = this.state.lang === "zh-TW"
        ? ["", "名稱", "來源", "刪除者", "刪除時間", "剩餘", "操作"]
        : ["", "Name", "Source", "Deleted by", "Deleted at", "Remaining", "Actions"];
      return fn(headers.map((textContent) => ({ textContent })), arg);
    }
    // No <select> exists, so an option list read from one is always empty.
    return [];
  }

  async click() {
    const { state } = this;
    if (this.meta.selector?.includes('aria-haspopup="listbox"')) {
      state.menuOpen = true;
      state.clicks.push({ kind: "trigger" });
      return;
    }
    if (this.meta.role === "option" || this.meta.role === "button") {
      // Playwright strict mode: a name filter must resolve to exactly one
      // element. Resolve it against the real option names (label + count
      // badge), so a prefix-only pattern such as /^機器/ matches both
      // "機器 4" and "機器範本 1" and throws, like the real page.
      const pattern = this.meta.name;
      const matches = state.optionNames.filter((candidate) =>
        pattern instanceof RegExp ? pattern.test(candidate) : candidate === pattern,
      );
      if (matches.length !== 1) {
        throw new Error(
          `strict mode violation: getByRole("${this.meta.role}", { name: ${pattern} }) ` +
            `resolved to ${matches.length} elements: ${matches.join(", ")}`,
        );
      }
      state.clicks.push({
        kind: this.meta.role === "option" ? "option" : "segment",
        name: matches[0],
      });
      return;
    }
    state.clicks.push({ kind: "other", desc: this.desc });
  }
}

// Real segment/listbox names: kind label + count badge, in first-seen order
// for the admin's 13 mock rows (RecycleBinPage passes badge: counts).
const SOURCE_OPTIONS = {
  "zh-TW": [
    "全部 13", "機器 4", "備份 1", "任務檔案 1", "機器範本 1", "範本附件 1",
    "教學環境 1", "教學環境文件 1", "使用者群組 1", "使用者 1", "使用者回饋 1",
  ],
  en: [
    "All 13", "Machine 4", "Backup 1", "Task file 1", "Template 1",
    "Template attachment 1", "Teaching environment 1", "Environment document 1",
    "User group 1", "User 1", "User feedback 1",
  ],
};

function fakeScene({ lang = "en", collapsed = false } = {}) {
  const state = {
    lang, collapsed, menuOpen: false, clicks: [], shots: [], locatorSelectors: [],
    optionNames: SOURCE_OPTIONS[lang],
  };
  const page = {
    locator(selector, opts) {
      state.locatorSelectors.push(selector);
      return new FakeLocator(state, `page.locator(${selector})`, { selector, opts });
    },
    getByRole(role, opts = {}) {
      return new FakeLocator(state, `page.getByRole(${role})`, { role, name: opts.name });
    },
    setViewportSize: async () => {},
    addStyleTag: async () => {},
    waitForTimeout: async () => {},
    evaluate: async () => {
      throw new Error("s02 must not draw a fake option list");
    },
  };
  const s = {
    lang,
    t: (en, zh) => (lang === "en" ? en : zh),
    page,
    go: async () => {},
    settle: async () => {},
    click: async (target) => {
      await target.click();
    },
    shot: async (n, targets) => {
      state.shots.push({ n, targets: Array.isArray(targets) ? targets : [targets] });
    },
  };
  return { s, state };
}

describe("manual-shots recycle-bin s02 只看一種來源", () => {
  // Both languages, both SegmentedControl forms. The machine entry must be
  // resolved by its full name + count badge: in zh-TW "機器" is a prefix of
  // "機器範本", so a prefix-only pattern hits strict mode (see click()).
  const CASES = [
    { lang: "en", collapsed: false, expected: "Machine 4" },
    { lang: "en", collapsed: true, expected: "Machine 4" },
    { lang: "zh-TW", collapsed: false, expected: "機器 4" },
    { lang: "zh-TW", collapsed: true, expected: "機器 4" },
  ];

  for (const { lang, collapsed, expected } of CASES) {
    test(`${collapsed ? "收合" : "展開"}（${lang}）最後點到「${expected}」，不碰 select`, async () => {
      const { s, state } = fakeScene({ lang, collapsed });
      await recycleBinScene.sections[1].run(s);

      expect(state.locatorSelectors).not.toContain("select");
      if (collapsed) {
        expect(state.clicks).toEqual([
          { kind: "trigger" },
          { kind: "option", name: expected },
        ]);
        // Step 1 marks the trigger and the open listbox, step 2 the control and the badges.
        expect(state.shots[0].targets).toHaveLength(2);
      } else {
        expect(state.clicks).toEqual([{ kind: "segment", name: expected }]);
        // Step 1 marks the whole control, step 2 the control plus the four machine badges.
        expect(state.shots[0].targets).toHaveLength(1);
      }
      expect(state.shots.map((shot) => shot.n)).toEqual([1, 2]);
      expect(state.shots[1].targets).toHaveLength(5);
    });
  }
});
