import * as monaco from "monaco-editor";
import { loader } from "@monaco-editor/react";
import EditorWorker from "monaco-editor/editor/editor.worker.js?worker";
import CssWorker from "monaco-editor/languages/features/css/css.worker.js?worker";
import HtmlWorker from "monaco-editor/languages/features/html/html.worker.js?worker";
import JsonWorker from "monaco-editor/languages/features/json/json.worker.js?worker";
import TypeScriptWorker from "monaco-editor/languages/features/typescript/ts.worker.js?worker";

/* Monaco 本地打包（不走 CDN，離線環境可用）。用到 Monaco 的元件一律從這裡匯入，
   不要直接匯入 monaco-editor，否則 worker 會走 Monaco 的預設做法而載入失敗：
   1. 它用 new URL("….js", import.meta.url) 指向編輯器 worker，Vite 只當成一般檔案，
      不會連同相依的模組一起打包；
   2. 它用 blob: 網址開 worker，被 nginx 的 CSP（worker-src 'self'）擋下。
   這裡用 Vite 的 ?worker 產生同網域的檔案，兩個問題都避開。 */

/* 標籤是 Monaco 的語言 id，來自各語言的 workerManager.js */
const LANGUAGE_WORKERS = {
  css: CssWorker,
  scss: CssWorker,
  less: CssWorker,
  html: HtmlWorker,
  handlebars: HtmlWorker,
  razor: HtmlWorker,
  json: JsonWorker,
  javascript: TypeScriptWorker,
  typescript: TypeScriptWorker,
};

globalThis.MonacoEnvironment = {
  getWorker(_workerId, label) {
    const WorkerClass = LANGUAGE_WORKERS[label] ?? EditorWorker;
    return new WorkerClass({ name: label });
  },
};

loader.config({ monaco });

export { monaco };
