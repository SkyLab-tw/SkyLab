import fs from "node:fs";
import path from "node:path";
import { describe, expect, it, vi } from "vitest";

/* happy-dom 沒有 Worker，也不需要真的載入 Monaco：只看哪個標籤拿到哪支 worker */
const { fakeWorker } = vi.hoisted(() => ({
  fakeWorker: (file) => ({
    default: class {
      constructor(options) {
        this.file = file;
        this.options = options;
      }
    },
  }),
}));
/* 匯入時就會呼叫；不用 vi.fn()，它的紀錄在每支測試前會被清掉 */
const { configured } = vi.hoisted(() => ({ configured: [] }));
vi.mock("monaco-editor", () => ({ editor: {} }));
vi.mock("@monaco-editor/react", () => ({ loader: { config: (options) => configured.push(options) } }));
vi.mock("monaco-editor/editor/editor.worker.js?worker", () => fakeWorker("editor"));
vi.mock("monaco-editor/languages/features/css/css.worker.js?worker", () => fakeWorker("css"));
vi.mock("monaco-editor/languages/features/html/html.worker.js?worker", () => fakeWorker("html"));
vi.mock("monaco-editor/languages/features/json/json.worker.js?worker", () => fakeWorker("json"));
vi.mock("monaco-editor/languages/features/typescript/ts.worker.js?worker", () => fakeWorker("ts"));

const { monaco } = await import("./monaco");

describe("Monaco 的 worker", () => {
  it("用本地打包的 Monaco，不從 CDN 載入", () => {
    expect(configured).toEqual([{ monaco }]);
  });

  it.each([
    ["editorWorkerService", "editor"],
    ["javascript", "ts"],
    ["typescript", "ts"],
    ["json", "json"],
    ["scss", "css"],
    ["handlebars", "html"],
  ])("標籤 %s 用 %s 的 worker", (label, file) => {
    const worker = globalThis.MonacoEnvironment.getWorker("workerMain.js", label);
    expect(worker.file).toBe(file);
    expect(worker.options).toEqual({ name: label });
  });

  it("其他檔案不直接匯入 monaco-editor：繞過這裡的設定，worker 會被 CSP 擋下", () => {
    const src = path.resolve(import.meta.dirname, "..");
    const offenders = fs
      .readdirSync(src, { recursive: true })
      .filter((file) => /\.jsx?$/.test(file) && !/\.test\.jsx?$/.test(file))
      .filter((file) => /from\s+["']monaco-editor/.test(fs.readFileSync(path.join(src, file), "utf8")))
      .map((file) => file.replaceAll("\\", "/"));
    expect(offenders).toEqual(["utils/monaco.js"]);
  });
});
