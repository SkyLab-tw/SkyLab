import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import MIcon from "../MIcon";
import Disclosure from "../Disclosure/Disclosure";
import Markdown from "../Markdown/Markdown";
import OctoAvatar from "../OctoPet/OctoAvatar";
import { useToast } from "../../hooks/useToast";
import { AiPveLogService } from "../../services/aiPveLog";
import { AI_PVE_MARKDOWN_COMPONENTS } from "./aiPveRichText";
import styles from "./AiPveChat.module.scss";

/** 從 openIndex（必須是 "{"）起找出對應的 "}" 位置；會略過 JSON 字串內的括號。
 *  找不到（呼叫被截斷）時回傳 -1。 */
function findBalancedBraceEnd(text, openIndex) {
  let depth = 0;
  let inString = false;
  for (let i = openIndex; i < text.length; i += 1) {
    const ch = text[i];
    if (inString) {
      if (ch === "\\") i += 1;
      else if (ch === "\"") inString = false;
      continue;
    }
    if (ch === "\"") inString = true;
    else if (ch === "{") depth += 1;
    else if (ch === "}") {
      depth -= 1;
      if (depth === 0) return i;
    }
  }
  return -1;
}

/** 移除沒有結尾標記的 `<|tool_call>call:name{...}`：只切掉緊接著的那一個
 *  平衡 JSON 物件，後面的正文（例如另一段 JSON 範例）不受影響。 */
function stripUnpairedToolCalls(text) {
  // 開頭標記只接受左側有直線（右側可有可無）或兩側都沒有直線的寫法；
  // 只有右側直線的 <tool_call|> 是結尾標記，不可當成開頭，否則落單的
  // 結尾會被誤認成下一個呼叫的開頭，中間的正文會被一起刪掉。
  const marker = /<\s*(?:\|\s*tool_call\s*\|?\s*>|tool_call\s*>)\s*call:[a-zA-Z0-9_]+\s*\{/g;
  let out = "";
  let last = 0;
  let match;
  while ((match = marker.exec(text))) {
    const end = findBalancedBraceEnd(text, marker.lastIndex - 1);
    out += text.slice(last, match.index);
    // 被截斷、沒有收尾的呼叫：其後都是呼叫參數，整段去掉。
    last = end < 0 ? text.length : end + 1;
    marker.lastIndex = last;
  }
  return out + text.slice(last);
}

// 開頭標記只接受左側有直線（右側可有可無）或兩側都沒有直線的寫法；
// 只有右側直線的 <tool_call|> 是結尾標記，誤認成開頭會把兩段正文之間的
// 落單結尾配成一組，刪掉中間的正文。
const TOOL_CALL_OPEN = /<\s*(?:\|\s*tool_call\s*\|?\s*>|tool_call\s*>)/g;
// 結尾只接受帶斜線的寫法，或以直線收尾且不緊跟呼叫內容的寫法；
// 下一個開頭標記不能被誤認成結尾，否則中間的正文會被一起刪掉。
const TOOL_CALL_CLOSE = /<\s*\|?\s*\/\s*tool_call\s*\|?\s*>|<\s*tool_call\s*\|>(?!\s*call:)/g;

function stripPairedToolCalls(text) {
  let out = "";
  let cursor = 0;
  while (cursor < text.length) {
    TOOL_CALL_OPEN.lastIndex = cursor;
    const open = TOOL_CALL_OPEN.exec(text);
    if (!open) {
      out += text.slice(cursor);
      break;
    }
    TOOL_CALL_CLOSE.lastIndex = open.index + open[0].length;
    const close = TOOL_CALL_CLOSE.exec(text);
    if (!close) {
      // 沒有結尾：只去掉這個落單的開頭標記，後面的正文保留。
      out += text.slice(cursor, open.index);
      cursor = open.index + open[0].length;
      continue;
    }
    TOOL_CALL_OPEN.lastIndex = open.index + open[0].length;
    const nextOpen = TOOL_CALL_OPEN.exec(text);
    if (nextOpen && nextOpen.index < close.index) {
      // 中間又出現開頭標記，這個開頭沒有自己的結尾：只去掉標記本身，
      // 讓下一個開頭自己配對或被落單處理，正文不被連帶刪除。
      out += text.slice(cursor, open.index);
      cursor = open.index + open[0].length;
      continue;
    }
    out += text.slice(cursor, open.index);
    cursor = close.index + close[0].length;
  }
  return out;
}

/** 清除模型殘留的 tool call 與思考標記，避免原始標記顯示在對話框中。 */
export function sanitizeAiPveContent(value) {
  // 先處理 `call:name{...}` 形式的未收尾呼叫（依平衡括號只切呼叫本身），
  // 再清成對的區塊與落單標記，避免配對清理由下一個開頭誤當結尾。
  return stripPairedToolCalls(stripUnpairedToolCalls(String(value ?? "")))
    .replace(/<think>[\s\S]*?<\/think>/g, "")
    .replace(/<\s*\|[^>]*\|>/g, "")
    .replace(/<\s*\|?\s*\/?\s*tool_call\s*\|?\s*>/g, "")
    .trim();
}

/** 對話的起始訊息。帶著問題進來的（首頁是先打字才展開對話）不要再開場
 *  自我介紹一次：使用者已經問了，開場白只是白佔一格，模型自己通常也會
 *  再問候一次。沒帶問題時才需要開場白說明能問什麼。 */
export function initialAiPveMessages(initialPrompt, introMessage) {
  if (String(initialPrompt ?? "").trim()) return [];
  return [{ role: "assistant", content: introMessage }];
}

export function shouldSubmitAiPveInput(event, composing = false) {
  const native = event.nativeEvent ?? event;
  return event.key === "Enter" && !event.shiftKey && !event.ctrlKey
    && !event.altKey && !event.metaKey && !event.repeat
    && !composing && !native.isComposing && native.keyCode !== 229;
}

export function isAiPveLogNearBottom(element) {
  return element.scrollHeight - element.clientHeight - element.scrollTop <= 48;
}

function aiPveHistoryChars(history) {
  return JSON.stringify(history ?? []).length;
}

function aiPveToolContentHasConfirmation(content) {
  try {
    const parsed = JSON.parse(String(content ?? ""));
    return Boolean(parsed && typeof parsed === "object" && "confirmation_token" in parsed);
  } catch {
    return false;
  }
}

function aiPveTruncateToolContent(content, previewChars = 1024) {
  const text = String(content ?? "");
  return JSON.stringify({
    truncated: true,
    original_chars: text.length,
    preview: text.slice(0, previewChars),
  });
}

function aiPveDropOldestAssistantSegment(history) {
  const start = history.findIndex(
    (message) => message?.role === "assistant" && Array.isArray(message.tool_calls) && message.tool_calls.length,
  );
  if (start === -1) return null;
  let end = start + 1;
  while (end < history.length && history[end]?.role === "tool") end += 1;
  // 最後一段工具輪要留下來，否則使用者問題後面沒有回應可接。
  const hasLaterAssistant = history.slice(end).some((message) => message?.role === "assistant");
  if (!hasLaterAssistant) return null;
  return [...history.slice(0, start), ...history.slice(end)];
}

/** 把要送回 server 的對話歷史控制在上限內（server 端上限 120 筆、64K 字元）。
 *  - system 訊息一律去掉：server 每次都會自己補上系統提示。
 *  - 從最前面整輪整輪地砍（每次砍到下一個 user 訊息），assistant 的
 *    tool_calls 永遠不會和它的 tool 結果分開，結果也一定從 user 訊息開始。
 *  - 找不到下一個 user 訊息（只剩一輪）就停手，不拆開那一輪。
 *  - 字元上限留 8K 餘裕：先整輪砍最舊的；只剩一輪時改砍最舊的工具輪，
 *    再縮短較舊的 tool 結果。帶 confirmation_token 的結果是 server
 *    驗證要逐字比對的，不能改動。 */
export function trimAiPveHistory(history, max = 38, maxChars = 56 * 1024) {
  let trimmed = (Array.isArray(history) ? history : [])
    .filter((message) => message?.role !== "system");
  const firstUser = trimmed.findIndex((message) => message?.role === "user");
  if (firstUser > 0) trimmed = trimmed.slice(firstUser);
  while (trimmed.length > max) {
    const nextUser = trimmed.findIndex((message, index) => index > 0 && message?.role === "user");
    if (nextUser === -1) break;
    trimmed = trimmed.slice(nextUser);
  }
  while (trimmed.length && aiPveHistoryChars(trimmed) > maxChars) {
    const nextUser = trimmed.findIndex((message, index) => index > 0 && message?.role === "user");
    if (nextUser !== -1) {
      trimmed = trimmed.slice(nextUser);
      continue;
    }
    const withoutOldestSegment = aiPveDropOldestAssistantSegment(trimmed);
    if (withoutOldestSegment) {
      trimmed = withoutOldestSegment;
      continue;
    }
    const toolIndex = trimmed.findIndex((message, index) => {
      if (message?.role !== "tool" || typeof message.content !== "string") return false;
      if (aiPveToolContentHasConfirmation(message.content)) return false;
      try {
        const parsed = JSON.parse(message.content);
        if (parsed && typeof parsed === "object" && parsed.truncated === true && typeof parsed.preview === "string") {
          return false;
        }
      } catch {
        // 非 JSON 的 tool 內容也可以直接截短。
      }
      return message.content.length > 1024;
    });
    if (toolIndex === -1) break;
    trimmed = trimmed.map((message, index) => (index === toolIndex
      ? { ...message, content: aiPveTruncateToolContent(message.content) }
      : message));
  }
  return trimmed;
}

/** 找出發出 pending ssh_exec 的那個 assistant tool-call 訊息位置。
 *  先依 tool_call_id 找；舊回應沒有 id 時改找內容帶有該 token 的 tool 結果，
 *  再往前找到發出它的 assistant。找不到回傳 -1。 */
export function findAiPvePendingRoundIndex(history, { toolCallId, token } = {}) {
  const list = Array.isArray(history) ? history : [];
  if (toolCallId) {
    const index = list.findIndex(
      (message) => message?.role === "assistant"
        && Array.isArray(message.tool_calls)
        && message.tool_calls.some((call) => call?.id === toolCallId),
    );
    if (index !== -1) return index;
  }
  if (!token) return -1;
  const toolIndex = list.findIndex(
    (message) => message?.role === "tool"
      && typeof message.content === "string"
      && message.content.includes(token),
  );
  for (let index = toolIndex - 1; index >= 0; index -= 1) {
    const message = list[index];
    if (message?.role === "assistant" && Array.isArray(message.tool_calls) && message.tool_calls.length) {
      return index;
    }
  }
  return -1;
}

/** confirmSsh 結果是否表示指令真的送到遠端執行過。後端只有在真的執行時
 *  才回遠端結束碼；連不上、查不到 IP 或金鑰、逾時時回 exit_code -1
 *  並帶 error，指令並沒有正常完成，不可說成已執行。被攔截、被拒絕與
 *  權杖無效時一律是 null。 */
export function isAiPveConfirmExecuted(result) {
  if (!result || typeof result !== "object") return false;
  if (result.error) return false;
  return result.exit_code != null || Boolean(String(result.stdout ?? "").trim() || String(result.stderr ?? "").trim());
}

/** 權杖無效等「指令沒執行、server 也沒有留下可接續紀錄」的結果：
 *  接續 chat 必然被拒絕，不該再呼叫。帶 exit_code -1 的失敗結果
 *  （連線失敗、逾時）後端有存完成紀錄，仍要照常接續，不屬於這一類。 */
export function isAiPveConfirmNotExecuted(result) {
  if (!result?.error || result?.blocked || result?.exit_code != null) return false;
  return !String(result?.stdout ?? "").trim() && !String(result?.stderr ?? "").trim();
}

function aiPveConfirmOutput(result) {
  const parts = [String(result?.stdout ?? "").trim(), String(result?.stderr ?? "").trim()]
    .filter(Boolean)
    .join("\n");
  if (!parts) return "";
  return parts.length > 500 ? `${parts.slice(0, 500)}…` : parts;
}

function aiPveLongestBacktickRun(value) {
  let longestRun = 0;
  let currentRun = 0;
  for (const ch of String(value ?? "")) {
    if (ch === "`") {
      currentRun += 1;
      longestRun = Math.max(longestRun, currentRun);
    } else {
      currentRun = 0;
    }
  }
  return longestRun;
}

/** 把指令輸出包進程式碼區塊呈現：直接接在訊息後面時，換行會被
 *  Markdown 併成一段，`*`、`#`、`_`、`<none>` 也會被當成格式標記
 *  或被移除。圍欄長度要大於輸出裡最長的連續反引號，否則輸出裡的
 *  反引號會把區塊提早關掉。 */
function aiPveFencedOutput(output) {
  const fence = "`".repeat(Math.max(3, aiPveLongestBacktickRun(output) + 1));
  return `${fence}\n${output}\n${fence}`;
}

/** 把單行文字包成 Markdown 行內程式碼再代入翻譯，`*`、`_`、`<none>`
 *  等字元才不會被當成格式標記或被移除。反引號數量要大於文字裡最長的
 *  連續反引號；文字以反引號開頭或結尾時內側補一個空白，否則反引號
 *  會和外層的界定符黏在一起。 */
function aiPveInlineCode(value) {
  const text = String(value ?? "");
  if (!text) return "";
  const delimiter = "`".repeat(Math.max(1, aiPveLongestBacktickRun(text) + 1));
  return text.startsWith("`") || text.endsWith("`")
    ? `${delimiter} ${text} ${delimiter}`
    : `${delimiter}${text}${delimiter}`;
}

function aiPveHasLineBreak(value) {
  return /[\r\n]/.test(String(value ?? ""));
}

/** 含換行的文字不能放進行內程式碼：翻譯模板是單行句子，換行會被
 *  Markdown 併成一段。回傳空字串讓模板先留空，真正的內容改由
 *  aiPveAppendFencedBlocks 以程式碼區塊補在訊息後面。 */
function aiPveInlineCodeParam(value) {
  return aiPveHasLineBreak(value) ? "" : aiPveInlineCode(value);
}

function aiPveAppendFencedBlocks(message, values) {
  let result = message;
  for (const value of values) {
    const text = String(value ?? "");
    if (text && aiPveHasLineBreak(text)) {
      result += `\n\n${aiPveFencedOutput(text)}`;
    }
  }
  return result;
}

/** 把 confirmSsh 的結果變成對話裡看得見的一則訊息，讓管理員不用靠
 *  瞬間消失的通知判斷指令到底有沒有跑。 */
export function describeAiPveConfirmResult(result, t, fallbackCommand = "") {
  const command = String(result?.command || fallbackCommand || "").trim();
  if (result?.blocked) {
    const reason = String(result?.block_reason || result?.error || "").trim();
    return aiPveAppendFencedBlocks(
      t("AiPveChat.commandBlocked", {
        command: aiPveInlineCodeParam(command),
        reason: aiPveInlineCodeParam(reason),
      }),
      [command, reason],
    );
  }
  if (result?.error && result?.exit_code != null) {
    // 連不上、查不到 IP 或金鑰、逾時：exit_code 是 -1 這個失敗
    // 哨兵值，不是遠端真正的結束碼，指令並沒有正常完成。
    const detail = String(result.error);
    return aiPveAppendFencedBlocks(
      t("AiPveChat.commandFailed", {
        command: aiPveInlineCodeParam(command),
        detail: aiPveInlineCodeParam(detail),
      }),
      [command, detail],
    );
  }
  if (isAiPveConfirmExecuted(result)) {
    const output = aiPveConfirmOutput(result);
    const header = aiPveAppendFencedBlocks(
      t("AiPveChat.commandExecuted", {
        command: aiPveInlineCodeParam(command),
        exitCode: result?.exit_code ?? "",
      }),
      [command],
    );
    return output ? `${header}\n\n${aiPveFencedOutput(output)}` : header;
  }
  if (result?.error) {
    const detail = String(result.error);
    return aiPveAppendFencedBlocks(
      t("AiPveChat.commandNotExecuted", { detail: aiPveInlineCodeParam(detail) }),
      [detail],
    );
  }
  return "";
}

export function describeAiPveConfirmContinuationFailure(result, t, fallbackCommand = "") {
  const command = String(result?.command || fallbackCommand || "").trim();
  if (result?.error && result?.exit_code != null) {
    // 指令根本沒有正常完成，接續失敗也不該說成「指令已執行」。
    const detail = String(result.error);
    return aiPveAppendFencedBlocks(
      t("AiPveChat.commandFailed", {
        command: aiPveInlineCodeParam(command),
        detail: aiPveInlineCodeParam(detail),
      }),
      [command, detail],
    );
  }
  const output = aiPveConfirmOutput(result);
  const header = aiPveAppendFencedBlocks(
    t("AiPveChat.commandContinuationFailed", {
      command: aiPveInlineCodeParam(command),
      exitCode: result?.exit_code ?? "",
    }),
    [command],
  );
  return output ? `${header}\n\n${aiPveFencedOutput(output)}` : header;
}

const TOOL_LABELS = {
  get_nodes: "AiPveChat.toolNodes",
  get_resources: "AiPveChat.toolResources",
  get_storage: "AiPveChat.toolStorage",
  get_resource_detail: "AiPveChat.toolResourceDetail",
  get_cluster: "AiPveChat.toolCluster",
  get_guest_diagnostic_summary: "AiPveChat.toolGuestDiagnostic",
  ssh_exec: "AiPveChat.toolSsh",
};

export function AiPveToolHistory({ tools, t }) {
  if (!tools?.length) return null;
  return <Disclosure variant="inline" className={styles.toolHistory} label={t("AiPveChat.toolHistory", { count: tools.length })}>
    <ul>
      {tools.map((tool, index) => <li key={tool.tool_call_id || `${tool.name}-${index}`}>
        <span>{t(TOOL_LABELS[tool.name] ?? "AiPveChat.toolOther")}</span>
        {tool.args?.vmid != null && <small>VMID {String(tool.args.vmid)}</small>}
        {tool.args?.node && <small>{String(tool.args.node)}</small>}
      </li>)}
    </ul>
  </Disclosure>;
}

/** 將 AI 回覆以共用 Markdown 呈現，避免格式標記以原始文字顯示。
 *  表格內的狀態標記、分層標籤與百分比再轉成徽章／晶片／量表，見 aiPveRichText。
 *  不用 trusted：模型讀得到學生機器內的服務與日誌（prompt injection），
 *  圖片一律不顯示、外部連結不能點，避免把診斷內容帶出去或被引到釣魚頁。 */
export function AiPveMarkdownContent({ content }) {
  return (
    <Markdown className={`${styles.msgContent} ${styles.msgMarkdown}`} components={AI_PVE_MARKDOWN_COMPONENTS}>
      {sanitizeAiPveContent(content)}
    </Markdown>
  );
}

export default function AiPveChat({ initialPrompt = "", compact = false, fill = false }) {
  const { t } = useTranslation("components");
  const toast = useToast();
  const initialPromptRef = useRef(String(initialPrompt ?? "").trim());
  const initialPromptHandledRef = useRef(false);
  const [input, setInput] = useState("");
  const [isSending, setIsSending] = useState(false);
  const [messages, setMessages] = useState(
    () => initialAiPveMessages(initialPromptRef.current, t("AiPveChat.introMessage")),
  );
  const [chatHistory, setChatHistory] = useState([]);
  const [pendingTool, setPendingTool] = useState(null);
  const [pendingCommand, setPendingCommand] = useState("");
  const logRef = useRef(null);
  const logContentRef = useRef(null);
  const composerRef = useRef(null);
  const composingRef = useRef(false);
  const followLatestRef = useRef(true);
  const [hasNewMessages, setHasNewMessages] = useState(false);

  function scrollToLatest() {
    const log = logRef.current;
    if (!log) return;
    followLatestRef.current = true;
    // 只捲動對話區，不讓外層首頁也被 scrollIntoView 拉動。
    log.scrollTop = log.scrollHeight;
    setHasNewMessages(false);
  }

  function handleLogScroll() {
    const log = logRef.current;
    if (!log) return;
    followLatestRef.current = isAiPveLogNearBottom(log);
    if (followLatestRef.current) setHasNewMessages(false);
  }

  useLayoutEffect(() => {
    if (followLatestRef.current) scrollToLatest();
    else setHasNewMessages(true);
  }, [messages, isSending, pendingTool]);

  useLayoutEffect(() => {
    const textarea = composerRef.current;
    if (!textarea) return;
    const resize = () => {
      const style = window.getComputedStyle(textarea);
      const padding = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
      const maxHeight = parseFloat(style.lineHeight) * 4 + padding;
      textarea.style.height = "0px";
      const height = textarea.scrollHeight;
      textarea.style.height = `${Math.min(height, maxHeight)}px`;
      textarea.style.overflowY = height > maxHeight ? "auto" : "hidden";
      if (followLatestRef.current) scrollToLatest();
    };
    resize();
    // 切換放大模式或視窗寬度後，文字換行數也會改變。
    let previousWidth = textarea.clientWidth;
    const observer = new ResizeObserver(() => {
      if (textarea.clientWidth !== previousWidth) {
        previousWidth = textarea.clientWidth;
        resize();
      }
    });
    observer.observe(textarea);
    return () => observer.disconnect();
  }, [input]);

  useEffect(() => {
    const observer = new ResizeObserver(() => {
      if (followLatestRef.current) scrollToLatest();
    });
    if (logRef.current) observer.observe(logRef.current);
    if (logContentRef.current) observer.observe(logContentRef.current);
    return () => observer.disconnect();
  }, []);

  const canSend = input.trim().length > 0 && !isSending && !pendingTool;

  function handleChatResponse(response) {
    if (response.error) toast.error(response.error);
    setChatHistory(trimAiPveHistory(response.messages || []));
    setMessages((previous) => [
      ...previous,
      {
        role: "assistant",
        content: response.reply || response.error || t("AiPveChat.commandDoneFallback"),
        tools: response.tools_called,
      },
    ]);

    if (response.needs_confirmation) {
      const sshTool = response.tools_called?.find(
        (tool) => tool.name === "ssh_exec" && tool.result?.pending,
      );
      if (sshTool?.result?.confirm_token) {
        const command = sshTool.args?.command || "";
        setPendingTool({
          token: sshTool.result.confirm_token,
          toolCallId: sshTool.tool_call_id || null,
          command,
          reason: sshTool.args?.reason || t("AiPveChat.defaultConfirmReason"),
        });
        setPendingCommand(command);
      }
    }
  }

  async function sendMessage(rawMessage) {
    const message = String(rawMessage ?? "").trim();
    if (!message || isSending || pendingTool) return;

    followLatestRef.current = true;
    setHasNewMessages(false);
    setInput("");
    setIsSending(true);
    setMessages((previous) => [...previous, { role: "user", content: message }]);

    // 第一輪也走 messages：{ message } 有 2000 字元上限，{ messages } 沒有，
    // 兩種寫法限制不一致會讓第一句貼長日誌時莫名 422。
    const newHistory = trimAiPveHistory([...chatHistory, { role: "user", content: message }]);

    try {
      const response = await AiPveLogService.chat({ messages: newHistory });
      handleChatResponse(response);
    } catch (error) {
      const detail = error?.message ?? t("AiPveChat.chatFailedFallback");
      toast.error(detail);
      setMessages((previous) => [
        ...previous,
        { role: "assistant", content: t("AiPveChat.errorOccurred", { detail }) },
      ]);
    } finally {
      setIsSending(false);
    }
  }

  useEffect(() => {
    const prompt = initialPromptRef.current;
    if (!prompt || initialPromptHandledRef.current) return;
    initialPromptHandledRef.current = true;
    sendMessage(prompt);
  }, []);

  function handleSubmit(event) {
    event.preventDefault();
    sendMessage(input);
  }

  function handleComposerKeyDown(event) {
    if (!shouldSubmitAiPveInput(event, composingRef.current)) return;
    event.preventDefault();
    if (canSend) sendMessage(input);
  }

  async function handleConfirm(approved) {
    if (!pendingTool) return;
    const command = pendingCommand.trim();
    if (approved && !command) {
      toast.error(t("AiPveChat.enterCommandFirst"));
      return;
    }
    setIsSending(true);
    // 先把目前的待確認指令存成區域變數：下面 await 之後 state 已被清掉。
    const pending = pendingTool;
    const currentToken = pending.token;

    // 把那一整輪 tool-call 從歷史拿掉，只留到觸發它的 user 訊息為止，
    // 下一則訊息才不會帶著 server 不接受的 pending 結果。
    const dropPendingRound = () => {
      setPendingTool(null);
      setPendingCommand("");
      setChatHistory((previous) => {
        const roundIndex = findAiPvePendingRoundIndex(previous, {
          toolCallId: pending.toolCallId,
          token: currentToken,
        });
        return roundIndex === -1 ? previous : previous.slice(0, roundIndex);
      });
    };

    let result;
    try {
      result = await AiPveLogService.confirmSsh({
        token: currentToken,
        approved,
        command: approved ? command : undefined,
      });
    } catch (error) {
      toast.error(error?.message ?? t("AiPveChat.confirmFailed"));
      dropPendingRound();
      setIsSending(false);
      return;
    }
    setPendingTool(null);
    setPendingCommand("");

    if (!approved) {
      setMessages((previous) => [
        ...previous,
        { role: "assistant", content: t("AiPveChat.commandCancelled") },
      ]);
    } else {
      // 確認結果先留在對話裡：指令可能已經在機器上跑過，接續失敗或
      // 權杖無效時，管理員也要看得出它到底有沒有執行。
      const summary = describeAiPveConfirmResult(result, t, command);
      if (summary) {
        setMessages((previous) => [...previous, { role: "assistant", content: summary }]);
      }
      if (isAiPveConfirmNotExecuted(result)) {
        // 權杖無效或已過期時 server 沒有留下可接續的紀錄，再帶著
        // confirmation_token 呼叫 chat 只會換回一則 history 的技術錯誤。
        dropPendingRound();
        setIsSending(false);
        return;
      }
    }

    // 允許或拒絕都要把 server 的確認結果寫回 pending 的 tool 訊息並立刻接續：
    // server 會消耗 token、模型回應這次結果，同一輪其餘 deferred 的指令
    // 也會接著變成下一個待確認項目。歷史裡留著 {"pending": true} 的話，
    // 之後每一則訊息都會被 server 以 422 拒絕。
    const updatedHistory = [...chatHistory];
    let targetIndex = pending.toolCallId
      ? updatedHistory.findIndex(
        (message) => message.role === "tool"
          && message.tool_call_id === pending.toolCallId,
      )
      : -1;
    if (targetIndex === -1) {
      targetIndex = updatedHistory.findIndex(
        (message) => message.role === "tool"
          && typeof message.content === "string"
          && message.content.includes(currentToken),
      );
    }
    if (targetIndex !== -1) {
      const canonicalResult = {
        ...result,
        confirmation_token: currentToken,
      };
      updatedHistory[targetIndex] = {
        ...updatedHistory[targetIndex],
        content: JSON.stringify(canonicalResult),
      };
    }

    try {
      const response = await AiPveLogService.chat({
        messages: trimAiPveHistory(updatedHistory),
      });
      handleChatResponse(response);
    } catch (error) {
      toast.error(error?.message ?? t("AiPveChat.confirmFailed"));
      if (approved && isAiPveConfirmExecuted(result)) {
        setMessages((previous) => [
          ...previous,
          {
            role: "assistant",
            content: describeAiPveConfirmContinuationFailure(result, t, command),
          },
        ]);
      }
      dropPendingRound();
    } finally {
      setIsSending(false);
    }
  }

  return (
    <div className={`${styles.chatCard} ${compact ? styles.compact : ""} ${fill ? styles.fill : ""}`}>
      <div className={styles.chatViewport}>
      <div ref={logRef} className={styles.chatLog} onScroll={handleLogScroll} aria-live="polite" role="log" aria-label={t("AiPveChat.conversationLabel")}>
        <div ref={logContentRef} className={styles.chatLogContent}>
        {messages.map((message, index) => {
          const isUser = message.role === "user";
          return (
            <div
              key={`${message.role}-${index}`}
              className={`${styles.msg} ${isUser ? styles.msg_user : styles.msg_assistant}`}
            >
              {/* 助理有頭像、回覆不加框；使用者是靠右的實心氣泡——
                  與站上另一個對話元件 AiFloatingChat 用同一套語彙。
                  頭像也一樣是章魚學士，這裡一律用圓框靜態頭像（首頁卡片裡不放會動的章魚） */}
              {!isUser && (
                <span className={styles.avatar}><OctoAvatar /></span>
              )}
              <div className={styles.msgBody}>
                {isUser ? (
                  <p className={`${styles.msgContent} ${styles.msgPlain}`}>
                    {sanitizeAiPveContent(message.content)}
                  </p>
                ) : (
                  <AiPveMarkdownContent content={message.content} />
                )}
                <AiPveToolHistory tools={message.tools} t={t} />
              </div>
            </div>
          );
        })}

        {pendingTool && (
          <div className={styles.pendingBox}>
            <div className={styles.pendingHead}>
              <MIcon name="warning" size={18} />
              {t("AiPveChat.pendingHeading")}
            </div>
            <p className={styles.pendingReason}>
              <strong>{t("AiPveChat.pendingReasonLabel")}</strong>
              {pendingTool.reason}
            </p>
            <textarea
              value={pendingCommand}
              onChange={(event) => setPendingCommand(event.target.value)}
              placeholder={t("AiPveChat.pendingCommandPlaceholder")}
              disabled={isSending}
            />
            <p className={styles.pendingHint}>{t("AiPveChat.pendingHint")}</p>
            <div className={styles.pendingActions}>
              <button
                type="button"
                className={styles.btnAllow}
                onClick={() => handleConfirm(true)}
                disabled={isSending || pendingCommand.trim().length === 0}
              >
                <MIcon name="check" size={16} />
                {t("AiPveChat.allowButton")}
              </button>
              <button
                type="button"
                className={styles.btnSecondary}
                onClick={() => handleConfirm(false)}
                disabled={isSending}
              >
                <MIcon name="close" size={16} />
                {t("AiPveChat.rejectButton")}
              </button>
            </div>
          </div>
        )}

        {isSending && (
          <div className={`${styles.msg} ${styles.msg_assistant}`}>
            <span className={styles.avatar}><OctoAvatar /></span>
            <div className={styles.thinking}>
              <span className={styles.pulse} />
              {t("AiPveChat.thinking")}
            </div>
          </div>
        )}
        </div>
      </div>
      {hasNewMessages && <button type="button" className={styles.latestMessage} onClick={scrollToLatest}>
        <MIcon name="arrow_downward" size={15} />{t("AiPveChat.latestMessage")}
      </button>}
      </div>

      <form className={styles.composer} onSubmit={handleSubmit}>
        <textarea
          ref={composerRef}
          rows={1}
          value={input}
          onChange={(event) => setInput(event.target.value)}
          onKeyDown={handleComposerKeyDown}
          onCompositionStart={() => { composingRef.current = true; }}
          onCompositionEnd={() => { composingRef.current = false; }}
          aria-label={t("AiPveChat.composerLabel")}
          title={t("AiPveChat.composerKeyboardHint")}
          placeholder={t("AiPveChat.composerPlaceholder")}
        />
        <div className={styles.composerActions}>
          <button type="submit" className={styles.btnPrimary} disabled={!canSend}>
            <MIcon name="send" size={16} />
            {t("AiPveChat.sendButton")}
          </button>
        </div>
      </form>
    </div>
  );
}
