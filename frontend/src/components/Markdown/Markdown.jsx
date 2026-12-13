import { useRef } from "react";
import { useTranslation } from "react-i18next";
import ReactMarkdown from "react-markdown";
import rehypeSanitize from "rehype-sanitize";
import remarkGfm from "remark-gfm";
import CopyButton from "../CopyButton/CopyButton";
import styles from "./Markdown.module.scss";

/* 站內路徑（/my-resources）才可以點；「//evil.com」是協定相對網址，等於外站 */
export function isInternalHref(href) {
  return typeof href === "string" && href.startsWith("/") && !href.startsWith("//");
}

/* 助手類的回覆可能被使用者輸入或畫面資料帶歪（prompt injection），所以輸出端也要收：
   - 圖片一律不顯示：![](https://外站/?資料) 一渲染瀏覽器就會自己送出請求，
     是把對話內容偷帶出去最常見的管道。
   - 外部連結不給點：只顯示文字與網址，避免被引導到釣魚頁。站內路徑照常可點。
   - 原始 HTML 與 javascript: 連結由 rehype-sanitize 擋掉（trusted 也一樣）。 */
function SafeLink({ href, children }) {
  if (isInternalHref(href)) return <a href={href}>{children}</a>;
  const label = typeof children === "string" ? children : null;
  return (
    <span>
      {children}
      {href && label !== href ? ` (${href})` : null}
    </span>
  );
}

/* 使用者自己的模型（trusted）：外部連結可點，但開在新分頁，不把正在進行的對話換掉 */
function TrustedLink({ href, children }) {
  if (isInternalHref(href)) return <a href={href}>{children}</a>;
  return <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>;
}

/* 程式碼區塊右上角的複製鈕（copyCode）：滑過或聚焦區塊才浮出，觸控裝置常駐。
   鈕放在外層，不放進 <pre>：程式碼橫向捲動時鈕不跟著捲走 */
function codeBlock(tone) {
  return function CodeBlock({ children, node: _node, ...rest }) {
    const { t } = useTranslation("components");
    const preRef = useRef(null);
    return (
      <div className={styles.codeBlock}>
        <pre ref={preRef} {...rest}>{children}</pre>
        <CopyButton
          text={() => preRef.current?.textContent ?? ""}
          label={t("Markdown.copyCode")}
          tone={tone}
          className={styles.codeCopy}
        />
      </div>
    );
  };
}

/* page 的程式碼區塊是深色底，compact 是白底 */
const CODE_BLOCKS = { page: codeBlock("onCode"), compact: codeBlock("default") };

const SAFE_COMPONENTS = { a: SafeLink };
const TRUSTED_COMPONENTS = { a: TrustedLink };
const NO_IMAGES = ["img"];

/**
 * AI 回覆的 markdown：內建 AI 助手、PVE 診斷助手、AI API 聊天共用同一份渲染與樣式，
 * 清單符號、程式碼、表格、引用在三處長得一樣，不要在頁面裡再寫一套。
 *
 * 字級、行高、文字顏色跟著外層（訊息框）走，這裡只排段落與各種元素。
 * 浮動助手掛在每一頁上，要用 lazy 載入（markdown 解析器很大）。
 *
 * props
 * - children    markdown 字串
 * - variant     "compact"：側欄、卡片裡的聊天（標題跟內文同大小、白底程式碼）；
 *               "page"：整頁的聊天（標題分級、段落間距大、深色程式碼區塊）
 * - trusted     使用者自己的模型（AI API 聊天）：外部連結可點、顯示圖片。
 *               助手類讀得到畫面與機器裡的資料，可能被帶歪，一律 false
 * - copyCode    程式碼區塊右上角放複製鈕（AI API 聊天）
 * - components  額外的元素渲染（例如 PVE 診斷表格的格子轉成徽章），會蓋過預設的連結處理以外的元素
 * - className   外層 class
 */
export default function Markdown({ children, variant = "compact", trusted = false, copyCode = false, components, className = "" }) {
  const links = trusted ? TRUSTED_COMPONENTS : SAFE_COMPONENTS;
  const base = copyCode ? { ...links, pre: CODE_BLOCKS[variant] ?? CODE_BLOCKS.compact } : links;
  return (
    <div className={[styles.markdown, styles[variant], className].filter(Boolean).join(" ")}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        rehypePlugins={[rehypeSanitize]}
        disallowedElements={trusted ? undefined : NO_IMAGES}
        components={components ? { ...base, ...components } : base}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}
