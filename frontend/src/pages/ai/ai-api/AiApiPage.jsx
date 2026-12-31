import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import styles from "./AiApiPage.module.scss";
import MIcon from "../../../components/MIcon";
import Disclosure from "../../../components/Disclosure/Disclosure";
import DisclosureToggle from "../../../components/Disclosure/DisclosureToggle";
import Pagination from "../../../components/Pagination/Pagination";
import Modal from "../../../components/Modal/Modal";
import DataTable, { DataTableCells } from "../../../components/DataTable/DataTable";
import { baseFeatures } from "../../../components/DataTable/features";
import { useTableFitContext } from "../../../components/DataTable/TableFitContext";
import useTableFit from "../../../hooks/useTableFit";
import LoadingState from "../../../components/LoadingState/LoadingState";
import SharedEmptyState from "../../../components/EmptyState/EmptyState";
import ErrorState from "../../../components/ErrorState/ErrorState";
import SegmentedControl from "../../../components/SegmentedControl/SegmentedControl";
import Tabs from "../../../components/Tabs/Tabs";
import { AiApiService } from "../../../services/aiApi";
import { useAuth } from "../../../contexts/AuthContext";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { useToast } from "../../../hooks/useToast";
import useDialogPresence from "../../../hooks/useDialogPresence";
import { useLoadError, useQueryView } from "../../../hooks/useQueryLoadState";
import {
  useAiApiCacheUpdater,
  useAiCredentialQuery,
  useAvailableAiModelsQuery,
  useMyAiCredentialsQuery,
  useMyAiRequestsQuery,
  useMyAiUsageQuery,
  useMyAiUsageRecordsQuery,
} from "../../../queries/aiApi";
import { LIST_REFRESH_INTERVAL } from "../../../queries/queryClient";
import { focusInvalidField } from "../../../utils/focusField";
import PageHeader from "../../../components/PageHeader/PageHeader";
import RrdChart from "../../../components/RrdChart/RrdChart";
import { formatDate, formatDateTime, formatMonthDay } from "../../../utils/formatDate";
import useAnchoredMenu from "../../../hooks/useAnchoredMenu";
import { formatModelDisplay, formatTokens, formatTokensAxis, isOkStatus, presetToRange } from "../aiFormat";

const ReadOnlyCode = lazy(() => import("../../../components/ReadOnlyCode/ReadOnlyCode"));
const AiApiChatTab = lazy(() => import("./AiApiChatTab"));

/* ── helpers ── */

const EMPTY = Object.freeze([]);

/* listMyRequests 的回應裡有沒有待審的申請（決定要不要背景輪詢） */
function hasPendingRequest(response) {
  return (response?.data ?? []).some((item) => item.status === "pending");
}

function isExpired(value, now = new Date()) {
  if (!value) return false;
  return new Date(value) < now;
}

/* 距離最近一筆尚未到期的金鑰到期還有幾毫秒；沒有未到期金鑰時回傳 null。
   頁面以此排定下一次重算狀態的時器，不用輪詢重抓清單 */
export function nextCredentialExpiryDelay(credentials, now = new Date()) {
  let earliest = null;
  for (const item of credentials ?? []) {
    if (!item?.expires_at) continue;
    const time = new Date(item.expires_at).getTime();
    if (Number.isNaN(time) || time < now.getTime()) continue;
    const delay = time - now.getTime() + 1;
    if (earliest === null || delay < earliest) earliest = delay;
  }
  return earliest;
}

/* 清單只顯示前綴；完整金鑰在開啟詳細視窗後取得。 */
function maskPrefix(prefix) {
  return `${prefix ?? ""}••••••`;
}

/* 非安全環境（http 加 IP）瀏覽器不提供 navigator.clipboard，改用隱藏 textarea
   透過 execCommand 複製；必須在使用者按複製鈕的同步操作裡呼叫，否則瀏覽器會拒絕 */
function legacyCopyText(value) {
  if (typeof document === "undefined" || typeof document.execCommand !== "function") return false;
  const textarea = document.createElement("textarea");
  textarea.value = value;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.append(textarea);
  textarea.select();
  try {
    return document.execCommand("copy");
  } finally {
    textarea.remove();
  }
}

/* 複製到剪貼簿並以 toast 回報結果；label 是訊息裡顯示的項目名稱。
   Clipboard API 不可用或寫入失敗時改走舊式複製，兩種都失敗才跳錯誤：
   Clipboard API 缺席時說明是連線方式（非安全環境）造成的，不是內容的問題 */
function useCopyToClipboard() {
  const { t } = useTranslation("ai");
  const toast = useToast();
  return useCallback(async (label, value) => {
    const clipboard = globalThis.navigator?.clipboard;
    let copied = false;
    if (clipboard?.writeText) {
      try {
        await clipboard.writeText(value);
        copied = true;
      } catch {
        copied = false;
      }
    }
    if (!copied) copied = legacyCopyText(value);
    if (copied) {
      toast.success(t("AiApiPage.copiedSuccess", { label }));
    } else {
      toast.error(t(clipboard?.writeText ? "AiApiPage.copiedError" : "AiApiPage.copiedErrorInsecure", { label }));
    }
  }, [t, toast]);
}

export function buildAiProxyBaseUrl(baseUrl) {
  const root = String(baseUrl ?? "").trim().replace(/\/+$/, "");
  if (!root) return "";
  if (root.endsWith("/api/v1/ai-proxy")) return root;
  if (root.endsWith("/api/v1")) return `${root}/ai-proxy`;
  return `${root}/api/v1/ai-proxy`;
}

/* endpoint："responses"（預設）或 "chat"（Chat Completions）。代理兩種都支援，
   網路上多數教學用的是 Chat Completions，所以兩種範例都給 */
export function buildApiExample(language, baseUrl, endpoint = "responses") {
  const proxyBaseUrl = buildAiProxyBaseUrl(baseUrl) || "BASE_URL";
  const chat = endpoint === "chat";
  const url = `${proxyBaseUrl}/${chat ? "chat/completions" : "responses"}`;

  if (language === "python") {
    return chat
      ? `from openai import OpenAI

client = OpenAI(
    api_key="YOUR_API_KEY",
    base_url="${proxyBaseUrl}",
)

response = client.chat.completions.create(
    model="MODEL_NAME",
    messages=[{"role": "user", "content": "INPUT"}],
)

print(response.choices[0].message.content)`
      : `from openai import OpenAI

client = OpenAI(
    api_key="YOUR_API_KEY",
    base_url="${proxyBaseUrl}",
)

response = client.responses.create(
    model="MODEL_NAME",
    input="INPUT",
)

print(response.output_text)`;
  }

  if (language === "cmd") {
    /* CMD 用 ^ 續行，JSON 內層引號要以 \" 跳脫，否則整段會被當成多個引數 */
    const body = JSON.stringify(chat
      ? { model: "MODEL_NAME", messages: [{ role: "user", content: "INPUT" }] }
      : { model: "MODEL_NAME", input: "INPUT" }).replace(/\\/g, "\\\\").replace(/"/g, '\\"');
    return [
      `curl "${url}" ^`,
      '  -H "Authorization: Bearer YOUR_API_KEY" ^',
      '  -H "Content-Type: application/json" ^',
      `  -d "${body}"`,
    ].join("\n");
  }

  if (language === "bash") {
    const body = JSON.stringify(chat
      ? { model: "MODEL_NAME", messages: [{ role: "user", content: "INPUT" }] }
      : { model: "MODEL_NAME", input: "INPUT" }, null, 2);
    return [
      `curl "${url}" \\`,
      '  -H "Authorization: Bearer YOUR_API_KEY" \\',
      '  -H "Content-Type: application/json" \\',
      `  -d '${body}'`,
    ].join("\n");
  }

  return chat
    ? `import OpenAI from "openai";

const client = new OpenAI({
  apiKey: "YOUR_API_KEY",
  baseURL: "${proxyBaseUrl}",
});

const response = await client.chat.completions.create({
  model: "MODEL_NAME",
  messages: [{ role: "user", content: "INPUT" }],
});

console.log(response.choices[0].message.content);`
    : `import OpenAI from "openai";

const client = new OpenAI({
  apiKey: "YOUR_API_KEY",
  baseURL: "${proxyBaseUrl}",
});

const response = await client.responses.create({
  model: "MODEL_NAME",
  input: "INPUT",
});

console.log(response.output_text);`;
}

/* 查可用模型的指令；回傳清單的 id 就是範例裡的 MODEL_NAME */
export function buildModelsCommand(baseUrl) {
  const proxyBaseUrl = buildAiProxyBaseUrl(baseUrl) || "BASE_URL";
  return `curl "${proxyBaseUrl}/models" -H "Authorization: Bearer YOUR_API_KEY"`;
}

function statusStyle(status) {
  if (status === "approved") return "approved";
  if (status === "rejected") return "rejected";
  return "pending";
}

/* 使用者刪除的金鑰由後端排除，不會再進入這份清單；revoked_at 在這裡代表
   重新產生後被替換的舊金鑰或其他後端撤銷紀錄。 */
export function getCredentialState(item, credentials = [], now = new Date()) {
  if (item?.revoked_at) {
    const revokedAt = new Date(item.revoked_at).getTime();
    const replaced = credentials.some((other) => other.id !== item.id
      && other.request_id === item.request_id
      && new Date(other.created_at).getTime() >= revokedAt - 1000);
    return replaced ? "replaced" : "revoked";
  }
  if (isExpired(item?.expires_at, now)) return "expired";
  return "active";
}

const CREDENTIAL_STATE_LABEL_KEYS = {
  active: "AiApiPage.credStatusActive",
  expired: "AiApiPage.credStatusExpired",
  replaced: "AiApiPage.credStatusReplaced",
  revoked: "AiApiPage.credStatusRevoked",
};

/* 範例程式碼的語言：畫面上的名稱與編輯器語法（cmd 用 Monaco 的 bat） */
export const CODE_LANGUAGES = [
  { key: "javascript", labelKey: "AiApiPage.docsLangJavascript", editor: "javascript" },
  { key: "python", labelKey: "AiApiPage.docsLangPython", editor: "python" },
  { key: "bash", labelKey: "AiApiPage.docsLangBash", editor: "bash" },
  { key: "cmd", labelKey: "AiApiPage.docsLangCmd", editor: "bat" },
];

/* ── Empty：外層帶 data-guide，導覽才找得到這一塊 ── */
function EmptyState({ icon, title, description, action, guideId }) {
  return (
    <div data-guide={guideId}>
      <SharedEmptyState icon={icon} title={title} description={description} action={action} />
    </div>
  );
}


/* ── Credential 列的「⋮」操作選單 ──
   portal 到 body 並用 fixed 定位，做法同範本管理頁的 RowMenu */
const KEY_MENU_WIDTH = 220;

function KeyMenu({ state, busy, onRename, onRotate, onDelete, onClose, anchorRef, closing = false }) {
  const { t } = useTranslation("ai");
  const { ref, pos } = useAnchoredMenu({ anchorRef, onClose, width: KEY_MENU_WIDTH });
  const active = state === "active";

  return createPortal(
    <div
      ref={ref}
      role="menu"
      className={`${styles.keyMenu} ${closing ? styles.keyMenuOut : ""}`}
      style={pos ? { top: pos.top, left: pos.left } : { top: 0, left: 0, visibility: "hidden" }}
    >
      {active && (
        <>
          <button type="button" role="menuitem" className={styles.keyMenuItem} onClick={() => { onClose(); onRename(); }}>
            <MIcon name="edit" size={15} />
            {t("AiApiPage.actionRename")}
          </button>
          <div className={styles.keyMenuDivider} />
        </>
      )}
      {/* 重新產生金鑰是破壞性動作（舊金鑰立即失效），不叫「刷新」也不長得像刷新 */}
      <button
        type="button"
        role="menuitem"
        className={`${styles.keyMenuItem} ${styles.keyMenuItemDanger}`}
        disabled={!active || busy}
        onClick={() => { onClose(); onRotate(); }}
      >
        <MIcon name="autorenew" size={15} />
        <span className={styles.keyMenuLabel}>
          {t("AiApiPage.actionRotate")}
          {/* 停用要說原因：新金鑰會沿用舊的到期日，過期的輪替出來也不能用 */}
          {state === "expired" && <small>{t("AiApiPage.rotateExpiredHint")}</small>}
        </span>
      </button>
      <button
        type="button"
        role="menuitem"
        className={`${styles.keyMenuItem} ${styles.keyMenuItemDanger}`}
        disabled={busy}
        onClick={() => { onClose(); onDelete(); }}
      >
        <MIcon name="delete" size={15} />
        {t("AiApiPage.actionDelete")}
      </button>
    </div>,
    document.body,
  );
}

/* 完整金鑰只留在開啟中的詳細視窗，清單維持前綴；已失效的金鑰不再取回明文，也不給複製。
   外框交給共用 Modal（Esc、焦點、Tab 鎖定、捲動鎖都由它處理） */
function KeyDetailDialog({ credential, apiKey, state, closing = false, onClose, cancelOnClose = true }) {
  const { t } = useTranslation("ai");
  const copy = useCopyToClipboard();
  const usable = state === "active";
  /* 輪替剛拿到的明文直接顯示；其餘可用的金鑰開視窗時才向擁有者端點取回完整金鑰
     （查詢 gcTime 0，視窗一關就從快取丟掉）。已失效的不取回、也不給複製。
     關閉時只停用這支 observer（enabled 帶 !closing）；只有這支 observer 在取時
     （cancelOnClose，聊天分頁還沒看過）才取消請求，晚回來的金鑰不會再出現在畫面上。
     同一把金鑰的查詢也被 API 聊天分頁共用，取消會把那邊正在取的請求一起退回 pending
     且不會自動重抓，所以聊天看過之後不取消，改等卸載後由 gcTime 0 與 signal 收尾 */
  const needsFetch = usable && !apiKey;
  const keyQuery = useAiCredentialQuery(credential.id, { enabled: needsFetch && !closing });
  const { cancelCredential } = useAiApiCacheUpdater();
  const loadedKey = keyQuery.data?.api_key || "";
  const keyFetching = keyQuery.isFetching;
  const keyLoading = needsFetch && !loadedKey && (keyQuery.isPending || keyFetching);
  /* 回應裡沒有金鑰也算失敗：不能拿前綴當金鑰給人複製 */
  const keyError = needsFetch && !keyFetching
    && (keyQuery.isError || (keyQuery.data !== undefined && !keyQuery.data?.api_key));
  const displayApiKey = usable ? apiKey || loadedKey : "";
  const baseUrl = buildAiProxyBaseUrl(credential.base_url);

  useEffect(() => {
    if (closing && needsFetch && cancelOnClose) cancelCredential(credential.id);
  }, [closing, needsFetch, cancelOnClose, cancelCredential, credential.id]);

  return (
    <Modal
      closing={closing}
      onClose={onClose}
      closeButton
      size="md"
      title={t("AiApiPage.keyDetailTitle")}
      actions={usable && baseUrl ? (
        <button
          type="button"
          className={styles.btnSecondary}
          disabled={!displayApiKey}
          onClick={() => copy(t("AiApiPage.curlCommand"), buildModelsCommand(baseUrl).replace("YOUR_API_KEY", displayApiKey))}
        >
          {t("AiApiPage.copyCurlQuickstart")}
        </button>
      ) : undefined}
    >
      {!usable && (
        <p className={styles.keyDetailNotice} role="status">
          <MIcon name="block" size={16} />
          <span>{t(`AiApiPage.keyInactiveNotice_${state}`)}</span>
        </p>
      )}
      <dl className={styles.keyDetailList}>
        <div className={styles.keyDetailField}>
          <dt>{t("AiApiPage.fieldApiKey")}</dt>
          <dd className={styles.keyDetailValue}>
            <code aria-live="polite">
              {!usable
                ? maskPrefix(credential.api_key_prefix)
                : keyLoading ? t("AiApiPage.keyDetailLoading") : displayApiKey || "—"}
            </code>
            {usable && (
              <button
                type="button"
                className={styles.copyBtn}
                disabled={!displayApiKey}
                onClick={() => copy(t("AiApiPage.fieldApiKey"), displayApiKey)}
                aria-label={t("AiApiPage.actionCopyKey")}
                title={t("AiApiPage.actionCopyKey")}
              >
                <MIcon name="content_copy" size={16} />
              </button>
            )}
          </dd>
          {keyError && (
            <>
              <dd role="alert" className={styles.keyDetailError}>{t("AiApiPage.keyDetailLoadError")}</dd>
              <dd>
                <button type="button" className={styles.btnSecondary} onClick={() => keyQuery.refetch()}>
                  <MIcon name="refresh" size={16} />
                  {t("AiApiPage.retry")}
                </button>
              </dd>
            </>
          )}
        </div>
        <div className={styles.keyDetailField}>
          <dt>{t("AiApiPage.colKeyName")}</dt>
          <dd className={styles.keyDetailValue}>
            <span>{credential.api_key_name}</span>
            <button type="button" className={styles.copyBtn} onClick={() => copy(t("AiApiPage.colKeyName"), credential.api_key_name)} aria-label={t("AiApiPage.copyKeyName")} title={t("AiApiPage.copyKeyName")}><MIcon name="content_copy" size={16} /></button>
          </dd>
        </div>
        <div className={styles.keyDetailField}>
          <dt>{t("AiApiPage.fieldBaseUrl")}</dt>
          <dd className={styles.keyDetailValue}>
            <code>{baseUrl || "—"}</code>
            {baseUrl && <button type="button" className={styles.copyBtn} onClick={() => copy(t("AiApiPage.fieldBaseUrl"), baseUrl)} aria-label={t("AiApiPage.copyBaseUrl")} title={t("AiApiPage.copyBaseUrl")}><MIcon name="content_copy" size={16} /></button>}
          </dd>
        </div>
        <div className={styles.keyDetailMeta}>
          <div><dt>{t("AiApiPage.colStatus")}</dt><dd>{t(CREDENTIAL_STATE_LABEL_KEYS[state])}</dd></div>
          <div><dt>{t("AiApiPage.colCreated")}</dt><dd>{formatDateTime(credential.created_at)}</dd></div>
          <div><dt>{t("AiApiPage.colExpiry")}</dt><dd>{credential.expires_at ? formatDateTime(credential.expires_at) : t("AiApiPage.durationOptionNever")}</dd></div>
          <div><dt>{t("AiApiPage.keyDetailRateLimit")}</dt><dd>{credential.rate_limit == null ? t("AiApiPage.keyDetailRateUnlimited") : t("AiApiPage.keyDetailRateValue", { count: credential.rate_limit })}</dd></div>
          {credential.revoked_at && <div><dt>{t("AiApiPage.keyDetailRevoked")}</dt><dd>{formatDateTime(credential.revoked_at)}</dd></div>}
        </div>
      </dl>
    </Modal>
  );
}

/* ── 金鑰與申請紀錄的表格（TanStack Table）──
   欄位定義放模組層級：v9 的 FlexRender 把函式型的 header／cell 當元件掛載，render 裡新建會讓整格重新掛載
   （改名輸入框的焦點、選單都會掉）。表頭文字取 meta.headerKey 的翻譯。
   資料沒變時表格的列不會重繪，切換語言只會重繪有用 useTranslation 的元件，
   所以依語系格式化日期的格子（formatDateTime 讀 i18n.language）自己訂閱語系 */
const columnHelper = createColumnHelper();

function HeaderLabel({ column }) {
  const { t } = useTranslation("ai");
  return t(column.columnDef.meta.headerKey);
}

function DateTimeCell({ getValue }) {
  useTranslation("ai");
  return formatDateTime(getValue());
}

function columnMeta(headerKey, extra) {
  return { headerKey, thClassName: styles.th, tdClassName: styles.td, ...extra };
}

/* ── 金鑰表窄版收欄（useTableFit） ──
   表格區不夠寬時先收建立時間、再收到期時間，兩個時間一律排在一起：
   只收建立時間時，它接在到期時間欄底下；兩個都收時，依先後（建立→到期）排在狀態徽章底下。
   收起後只寫日期，完整時間在 title。全部欄 830px，1366 筆電（約 896～944px）不用收；
   收到只剩金鑰、狀態、操作 440px，1440 開著 AI 助手（約 567px）、約 500 寬的手機（表格區 448px）都放得下。
   狀態欄 150px 是為了收進來的「到期時間 2027/01/18」一行放得下。
   再窄（手機約 325～380px）改成卡片：名稱＋金鑰前綴、到期日各一行（兩項接成一行在手機上一定折行、分隔點會懸在行尾）、狀態徽章、⋮；
   建立時間、失效時間在金鑰詳細視窗（點卡片開，同點名稱） */
const KEY_FIT_COLUMNS = Object.freeze([
  { id: "key", width: 210 },
  { id: "status", width: 150 },
  { id: "created_at", width: 190, fold: 1 },
  { id: "expiry", width: 200, fold: 2 },
  { id: "actions", width: 80 },
]);

/* 到期欄的文字：永不過期／已過期（日期）／日期。
   compact（收進狀態底下的那一行）只寫日期：上面的狀態徽章已經寫了「已過期」，過期再用紅字標 */
function credentialExpiryText(value, t, compact = false) {
  if (!value) return t("AiApiPage.durationOptionNever");
  if (compact) return formatDate(value);
  const label = formatDateTime(value);
  return isExpired(value) ? t("AiApiPage.expiredFormat", { date: label }) : label;
}

/* 卡片上名稱底下的到期日：有期限寫「到期時間 2027/01/18」（只寫日期，完整時間在 title），
   沒有期限的「永不過期」本身看得懂，不加欄名；過期用紅字（狀態徽章已寫「已過期」） */
function CardExpiryChunk({ item, state }) {
  const { t } = useTranslation("ai");
  return (
    <span
      className={`${styles.metaChunk} ${state === "expired" ? styles.cellSublineDanger : ""}`}
      title={item.expires_at ? formatDateTime(item.expires_at) : undefined}
    >
      {item.expires_at ? `${t("AiApiPage.colExpiry")} ${credentialExpiryText(item.expires_at, t, true)}` : credentialExpiryText(null, t)}
    </span>
  );
}

/* 金鑰列的各欄：改名、選單、操作中等狀態由 CredentialRow 擁有，經 rowState 傳進來 */
function CredentialNameCell({ row, rowState }) {
  const { t } = useTranslation("ai");
  const fit = useTableFitContext();
  const item = row.original;
  const { state, deprecated, busy, editing, nameInput, nameInvalid, onNameInput, onRename, onCancelRename, onShowDetails } = rowState;
  return (
    <div className={styles.rowMain}>
      {editing ? (
        <div className={styles.renameRow}>
          <input
            type="text"
            className={`${styles.renameInput} ${nameInvalid ? styles.fieldInvalid : ""}`}
            value={nameInput}
            maxLength={20}
            aria-label={t("AiApiPage.formLabelKeyName")}
            aria-invalid={nameInvalid}
            title={nameInvalid ? t("AiApiPage.formErrorKeyName") : undefined}
            onChange={(e) => onNameInput(e.target.value)}
            onKeyDown={(e) => {
              /* 組字期間的 Enter／Escape 是輸入法在確認或取消選字，不是送出或取消改名 */
              if (e.nativeEvent.isComposing || e.keyCode === 229 || e.nativeEvent.keyCode === 229) return;
              /* 儲存中不接受鍵盤送出或取消：PATCH 送出後才關閉輸入框，期間按鍵不能重複送出 */
              if (busy) return;
              if (e.key === "Enter") onRename();
              if (e.key === "Escape") onCancelRename();
            }}
            readOnly={busy}
            autoFocus
          />
          <button type="button" className={styles.iconBtn} onClick={onRename} disabled={busy} aria-label={t("AiApiPage.actionRename")}>
            <MIcon name="check" size={16} />
          </button>
          <button type="button" className={styles.iconBtn} onClick={onCancelRename} disabled={busy} aria-label={t("AiApiPage.cancel")}>
            <MIcon name="close" size={16} />
          </button>
        </div>
      ) : (
        <button
          type="button"
          className={`${styles.rowName} ${styles.keyDetailLink} ${deprecated ? styles.rowNameDeprecated : ""}`}
          onClick={() => onShowDetails(item)}
          title={t("AiApiPage.openKeyDetails", { name: item.api_key_name })}
          aria-label={t("AiApiPage.openKeyDetails", { name: item.api_key_name })}
        >{item.api_key_name}</button>
      )}
      {fit.cards ? (
        <span className={styles.cardMeta}>
          <span className={`${styles.rowKey} ${deprecated ? styles.rowKeyDeprecated : ""}`}>{maskPrefix(item.api_key_prefix)}</span>
          <CardExpiryChunk item={item} state={state} />
        </span>
      ) : (
        <span
          className={`${styles.rowKey} ${deprecated ? styles.rowKeyDeprecated : ""}`}
          title={deprecated ? undefined : t("AiApiPage.keyHiddenHint")}
        >
          {maskPrefix(item.api_key_prefix)}
        </span>
      )}
    </div>
  );
}

/* 收進其他欄的時間：欄名＋日期，完整時間在 title（金鑰表的建立時間、申請紀錄表的申請／審核時間） */
function FoldedDateLine({ labelKey, value }) {
  const { t } = useTranslation("ai");
  return (
    <div className={styles.cellSubline} title={formatDateTime(value)}>
      {t(labelKey)} {formatDate(value)}
    </div>
  );
}

function FoldedCreatedLine({ item }) {
  return <FoldedDateLine labelKey="AiApiPage.colCreated" value={item.created_at} />;
}

function CredentialStatusCell({ row, rowState }) {
  const { t } = useTranslation("ai");
  const fit = useTableFitContext();
  const item = row.original;
  const { state, deprecated } = rowState;
  const badge = (
    <span className={`${styles.badge} ${deprecated ? styles.badge_muted : styles.badge_active}`}>
      <span className={styles.dot} />
      {t(CREDENTIAL_STATE_LABEL_KEYS[state])}
    </span>
  );
  /* 卡片只放徽章：到期日在名稱底下那一行，其餘在詳細視窗 */
  if (fit.cards) return badge;
  return (
    <>
      {badge}
      {fit.isFolded("expiry") && fit.isFolded("created_at") && <FoldedCreatedLine item={item} />}
      {fit.isFolded("expiry") && (
        <div
          className={`${styles.cellSubline} ${state === "expired" ? styles.cellSublineDanger : ""}`}
          title={item.expires_at ? formatDateTime(item.expires_at) : undefined}
        >
          {t("AiApiPage.colExpiry")} {credentialExpiryText(item.expires_at, t, true)}
        </div>
      )}
      {fit.isFolded("expiry") && item.revoked_at && (
        <div className={styles.cellSubline}>{t("AiApiPage.metaRevoked", { value: formatDate(item.revoked_at) })}</div>
      )}
    </>
  );
}

function CredentialExpiryCell({ row, rowState }) {
  const { t } = useTranslation("ai");
  const fit = useTableFitContext();
  const item = row.original;

  return (
    <>
      <span className={rowState.state === "expired" ? styles.textDanger : ""}>{credentialExpiryText(item.expires_at, t)}</span>
      {fit.isFolded("created_at") && <FoldedCreatedLine item={item} />}
      {item.revoked_at && (
        <div className={styles.cellSubline}>{t("AiApiPage.metaRevoked", { value: formatDateTime(item.revoked_at) })}</div>
      )}
    </>
  );
}

function CredentialActionsCell({ rowState }) {
  const { t } = useTranslation("ai");
  const {
    state, busy, hasMenu, menuOpen, menuMounted, menuClosing, menuBtnRef,
    onToggleMenu, onCloseMenu, onStartRename, onRotate, onDelete,
  } = rowState;
  if (!hasMenu) return null;
  return (
    <div className={styles.rowActions} data-guide="ai-key-actions">
      {menuMounted && (
        <KeyMenu
          state={state}
          busy={busy}
          onRename={onStartRename}
          onRotate={onRotate}
          onDelete={onDelete}
          onClose={onCloseMenu}
          anchorRef={menuBtnRef}
          closing={menuClosing}
        />
      )}
      <button
        ref={menuBtnRef}
        type="button"
        className={styles.menuBtn}
        onClick={onToggleMenu}
        title={t("AiApiPage.moreActions")}
        aria-label={t("AiApiPage.moreActions")}
        aria-haspopup="menu"
        aria-expanded={menuOpen}
      >
        <MIcon name="more_vert" size={18} />
      </button>
    </div>
  );
}

const credentialColumns = columnHelper.columns([
  columnHelper.display({ id: "key", header: HeaderLabel, cell: CredentialNameCell, meta: columnMeta("AiApiPage.colKey") }),
  columnHelper.display({ id: "status", header: HeaderLabel, cell: CredentialStatusCell, meta: columnMeta("AiApiPage.colStatus") }),
  columnHelper.accessor("created_at", { header: HeaderLabel, cell: DateTimeCell, meta: columnMeta("AiApiPage.colCreated") }),
  columnHelper.display({ id: "expiry", header: HeaderLabel, cell: CredentialExpiryCell, meta: columnMeta("AiApiPage.colExpiry") }),
  columnHelper.display({
    id: "actions",
    header: HeaderLabel,
    cell: CredentialActionsCell,
    meta: columnMeta("AiApiPage.colActions", { align: "end", thClassName: `${styles.th} ${styles.tdActions}`, tdClassName: `${styles.td} ${styles.tdActions}` }),
  }),
]);

/* 卡片上的按鈕、連結、輸入框、選單：點它們不算「點卡片開詳細視窗」 */
const CARD_CONTROLS = "a, button, input, select, textarea, label, [role='button'], [role='menu'], [role='menuitem']";

/* ── Credential row：一把金鑰一列，名稱開詳細視窗，其餘動作收進 ⋮ ──
   列自己畫 <tr> 並擁有改名、選單、操作中等狀態，儲存格由欄位定義畫（DataTableCells）。
   卡片模式整張卡都能點開詳細視窗（同點名稱）：手機上名稱那一小段字不好點 */
function CredentialRow({ row, item, state, onRefresh, onDeleted, onShowDetails, onRotated }) {
  const { t } = useTranslation("ai");
  const fit = useTableFitContext();
  const toast = useToast();
  const confirm = useConfirm();
  const [editing, setEditing] = useState(false);
  const [nameInput, setNameInput] = useState(item.api_key_name);
  const [nameInvalid, setNameInvalid] = useState(false);
  const [busy, setBusy] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const menu = useDialogPresence(menuOpen, 130);
  const menuBtnRef = useRef(null);
  const deprecated = state !== "active";
  // 被替換的金鑰沒有任何可做的事；過期的仍可刪除（重新產生會說明為什麼不行）
  const hasMenu = state === "active" || state === "expired";

  const doRotate = async () => {
    const ok = await confirm({
      title: t("AiApiPage.rotateDialogTitle"),
      message: t("AiApiPage.rotateDialogMessage"),
      confirmText: t("AiApiPage.rotateDialogConfirm"),
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      const created = await AiApiService.rotateCredential(item.id);
      toast.success(t("AiApiPage.rotateSuccess"));
      /* 頁面層保留新金鑰，列表重新載入時視窗仍會持續顯示。 */
      if (created?.id) onRotated(created);
      onRefresh();
    } catch (e) {
      toast.error(e?.message ?? t("AiApiPage.rotateError"));
    } finally {
      setBusy(false);
    }
  };

  const doDelete = async () => {
    const ok = await confirm({
      title: t("AiApiPage.deleteDialogTitle"),
      message: t("AiApiPage.deleteDialogMessage"),
      confirmText: t("AiApiPage.deleteDialogConfirm"),
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      await AiApiService.deleteCredential(item.id);
      toast.success(t("AiApiPage.deleteSuccess"));
      /* 先從快取拿掉再重抓：背景重抓失敗也不會把刪掉的金鑰放回來 */
      await onDeleted(item.id);
      onRefresh();
    } catch (e) {
      toast.error(e?.message ?? t("AiApiPage.deleteError"));
    } finally {
      setBusy(false);
    }
  };

  const doRename = async () => {
    /* 儲存中擋住重複送出：每次 PATCH 都會在後端留一筆改名稽核紀錄 */
    if (busy) return;
    if (!nameInput.trim()) {
      setNameInvalid(true);
      return;
    }
    setBusy(true);
    try {
      await AiApiService.updateCredential(item.id, { api_key_name: nameInput.trim() });
      toast.success(t("AiApiPage.renameSuccess"));
      setEditing(false);
      onRefresh();
    } catch (e) {
      toast.error(e?.message ?? t("AiApiPage.renameError"));
    } finally {
      setBusy(false);
    }
  };

  const startRename = () => { setNameInput(item.api_key_name); setNameInvalid(false); setEditing(true); };
  const cancelRename = () => { setNameInput(item.api_key_name); setNameInvalid(false); setEditing(false); };

  /* 只認 DOM 裡真的在這張卡上的點擊：⋮ 選單、確認對話框是 portal，React 事件會冒泡上來；
     剛選取一段字（例如複製金鑰前綴）也不算（同 DataTable 點卡片開合） */
  const openFromCard = (event) => {
    if (editing || !event.currentTarget.contains(event.target) || event.target.closest(CARD_CONTROLS)) return;
    if (globalThis.getSelection?.()?.toString()) return;
    onShowDetails(item);
  };
  const cardClickable = fit.cards && !editing;

  return (
    <tr
      className={`${styles.tr} ${deprecated ? styles.trDeprecated : ""} ${cardClickable ? styles.trClickable : ""}`}
      onClick={cardClickable ? openFromCard : undefined}
    >
      <DataTableCells
        row={row}
        rowState={{
          state,
          deprecated,
          busy,
          hasMenu,
          editing,
          nameInput,
          nameInvalid,
          onNameInput: (value) => { setNameInput(value); setNameInvalid(false); },
          onRename: doRename,
          onCancelRename: cancelRename,
          onShowDetails,
          menuOpen,
          menuMounted: menu.open,
          menuClosing: menu.closing,
          menuBtnRef,
          onToggleMenu: () => setMenuOpen((v) => !v),
          onCloseMenu: () => setMenuOpen(false),
          onStartRename: startRename,
          onRotate: doRotate,
          onDelete: doDelete,
        }}
      />
    </tr>
  );
}

/* ── API 快速開始的內容：對象是學生，只留「複製連線資訊 → 查模型 → 貼範例執行」三步，
   出錯才需要的對照表收在最下面 ── */
function ApiDocsContent({ credentials, publicBaseUrl }) {
  const { t } = useTranslation("ai");
  const toast = useToast();
  const copy = useCopyToClipboard();
  const [language, setLanguage] = useState("javascript");
  const [endpointKind, setEndpointKind] = useState("responses");
  const [copyingKey, setCopyingKey] = useState(false);
  const usable = credentials.filter((item) => getCredentialState(item, credentials) === "active");
  const [credentialId, setCredentialId] = useState(null);
  const credential = usable.find((item) => item.id === credentialId) ?? usable[0] ?? null;
  /* 寫入剪貼簿前要確認選的還是按複製當下的那把：金鑰取回要等網路，
     等待期間若選單被換掉，照舊寫入會讓使用者以為複製了畫面上那把 */
  const selectedCredentialRef = useRef(credential?.id ?? null);
  useEffect(() => {
    selectedCredentialRef.current = credential?.id ?? null;
  }, [credential?.id]);
  /* Base URL 不是機密：還沒有可用金鑰時用後端回傳的公開位址，範例才不會整段變成 BASE_URL */
  const baseUrl = buildAiProxyBaseUrl(credential?.base_url || publicBaseUrl || credentials[0]?.base_url);
  const languageInfo = CODE_LANGUAGES.find((item) => item.key === language) ?? CODE_LANGUAGES[0];
  const code = buildApiExample(language, baseUrl, endpointKind);
  const modelsCommand = buildModelsCommand(baseUrl);
  const endpointKinds = [
    { value: "responses", label: "Responses" },
    { value: "chat", label: "Chat Completions" },
  ];

  /* 清單只有前綴；按複製時才取回完整金鑰，不用關掉視窗回清單找。
     支援 ClipboardItem 時在使用者手勢當下就呼叫 clipboard.write，把取金鑰的
     Promise 交給它：Safari 不允許等過網路請求才寫剪貼簿。取不到金鑰時
     Promise 會拒絕、write 跟著失敗。沒有 ClipboardItem 時等金鑰回來再寫，
     但寫入前要確認選的還是按複製當下的那把，換過就放棄、不跳成功。 */
  async function copyFullKey() {
    if (!credential || copyingKey) return;
    const target = credential;
    const label = t("AiApiPage.fieldApiKeyNamed", { name: target.api_key_name });
    setCopyingKey(true);
    const fetchKey = async () => {
      const detail = await AiApiService.getCredential(target.id);
      if (!detail?.api_key) throw new Error("Missing API key");
      return detail.api_key;
    };
    try {
      const clipboard = globalThis.navigator?.clipboard;
      if (clipboard?.write && typeof globalThis.ClipboardItem === "function") {
        const item = new globalThis.ClipboardItem({ "text/plain": fetchKey() });
        await clipboard.write([item]);
        toast.success(t("AiApiPage.copiedSuccess", { label }));
        return;
      }
      const apiKey = await fetchKey();
      if (selectedCredentialRef.current !== target.id) return;
      await copy(label, apiKey);
    } catch {
      toast.error(t("AiApiPage.copiedError", { label }));
    } finally {
      setCopyingKey(false);
    }
  }

  return (
    <div className={styles.docsLayout}>
      {/* 1. 連線資訊：呼叫 API 只需要這兩個值，寬螢幕並排 */}
      <section className={styles.docsStep}>
        <span className={styles.docsStepNumber}>1</span>
        <div className={styles.docsStepBody}>
          <h3 className={styles.docsStepTitle}>{t("AiApiPage.docsConnTitle")}</h3>
          <div className={styles.docsConnGrid}>
            <div className={styles.docsField}>
              <span className={styles.docsFieldLabel}>{t("AiApiPage.fieldBaseUrl")}</span>
              <div className={styles.docsEndpointRow}>
                <code title={baseUrl || undefined}>{baseUrl || t("AiApiPage.docsBaseUrlUnavailable")}</code>
                <button type="button" className={styles.copyBtn} onClick={() => copy(t("AiApiPage.fieldBaseUrl"), baseUrl)} disabled={!baseUrl} aria-label={t("AiApiPage.copyBaseUrl")} title={t("AiApiPage.copyBaseUrl")}>
                  <MIcon name="content_copy" size={16} />
                </button>
              </div>
            </div>
            <div className={styles.docsField}>
              <span className={styles.docsFieldLabel}>{t("AiApiPage.fieldApiKey")}</span>
              {credential ? (
                <>
                  {usable.length > 1 && (
                    <select
                      className={styles.docsKeySelect}
                      value={credential.id}
                      disabled={copyingKey}
                      onChange={(event) => setCredentialId(event.target.value)}
                      aria-label={t("AiApiPage.docsKeySelectLabel")}
                    >
                      {usable.map((item) => <option key={item.id} value={item.id}>{item.api_key_name}</option>)}
                    </select>
                  )}
                  <div className={styles.docsEndpointRow}>
                    <code>{maskPrefix(credential.api_key_prefix)}</code>
                    <button type="button" className={styles.copyBtn} onClick={copyFullKey} disabled={copyingKey} aria-label={t("AiApiPage.actionCopyKey")} title={t("AiApiPage.actionCopyKey")}>
                      <MIcon name={copyingKey ? "hourglass_empty" : "content_copy"} size={16} />
                    </button>
                  </div>
                </>
              ) : (
                <p className={styles.docsNotice}>
                  <MIcon name="info" size={16} />
                  <span>{t("AiApiPage.docsNoActiveKey")}</span>
                </p>
              )}
            </div>
          </div>
        </div>
      </section>

      {/* 2. 查模型：MODEL_NAME 從這裡拿 */}
      <section className={styles.docsStep}>
        <span className={styles.docsStepNumber}>2</span>
        <div className={styles.docsStepBody}>
          <h3 className={styles.docsStepTitle}>{t("AiApiPage.docsModelsTitle")}</h3>
          <div className={styles.docsEndpointRow}>
            <code title={modelsCommand}>{modelsCommand}</code>
            <button type="button" className={styles.copyBtn} onClick={() => copy(t("AiApiPage.docsCommand"), modelsCommand)} aria-label={t("AiApiPage.copy")} title={t("AiApiPage.copy")}>
              <MIcon name="content_copy" size={16} />
            </button>
          </div>
        </div>
      </section>

      {/* 3. 送出第一個請求 */}
      <section className={styles.docsStep}>
        <span className={styles.docsStepNumber}>3</span>
        <div className={styles.docsStepBody}>
          <h3 className={styles.docsStepTitle}>{t("AiApiPage.docsExampleTitle")}</h3>
          <div className={styles.codeToolbar}>
            <SegmentedControl
              options={endpointKinds}
              value={endpointKind}
              onChange={setEndpointKind}
              ariaLabel={t("AiApiPage.docsEndpointKindLabel")}
              className={styles.codeTabs}
            />
            <SegmentedControl
              options={CODE_LANGUAGES.map((item) => ({ value: item.key, label: t(item.labelKey) }))}
              value={language}
              onChange={setLanguage}
              ariaLabel={t("AiApiPage.docsLanguageLabel")}
              className={styles.codeTabs}
            />
          </div>
          <div className={styles.codeCard}>
            <div className={styles.codePanelHeader}>
              <span>{t(languageInfo.labelKey)}</span>
              <button type="button" className={styles.codeCopyButton} onClick={() => copy(t("AiApiPage.docsCode"), code)} aria-label={t("AiApiPage.copyCode")} title={t("AiApiPage.copyCode")}>
                <MIcon name="content_copy" size={16} />
              </button>
            </div>
            <div className={styles.codeViewport}>
              <Suspense fallback={<pre className={styles.codeBlock}><code>{code}</code></pre>}>
                <ReadOnlyCode
                  code={code}
                  language={languageInfo.editor}
                  height="100%"
                  label={`${t("AiApiPage.docsCode")} (${t(languageInfo.labelKey)})`}
                  fallback={<pre className={styles.codeBlock}><code>{code}</code></pre>}
                />
              </Suspense>
            </div>
          </div>
        </div>
      </section>

      {/* 出錯時才需要看，預設收合，不佔主流程的版面 */}
      <Disclosure variant="inline" className={styles.docsErrors} label={t("AiApiPage.docsLimitsTitle")}>
        <div className={styles.docsErrorList}>
          <div><span className={styles.statusCode}>401</span><span>{t("AiApiPage.docsErr401")}</span></div>
          <div>
            <span className={styles.statusCode}>429</span>
            <span>
              {credential?.rate_limit
                ? t("AiApiPage.docsErr429WithLimit", { limit: credential.rate_limit })
                : t("AiApiPage.docsErr429")}
            </span>
          </div>
          <div><span className={styles.statusCode}>413</span><span>{t("AiApiPage.docsErr413")}</span></div>
          <div><span className={styles.statusCode}>502</span><span>{t("AiApiPage.docsErr502")}</span></div>
        </div>
      </Disclosure>

    </div>
  );
}

/* ── API 快速開始彈窗 ── */
function QuickStartModal({ closing = false, credentials, publicBaseUrl, onClose }) {
  const { t } = useTranslation("ai");

  /* 標題列固定、文件內容自己捲；寬度用規範的一般級（程式碼一行放得下） */
  return (
    <Modal closing={closing} onClose={onClose} closeButton size="lg" title={t("AiApiPage.quickStartButton")}>
      <ApiDocsContent credentials={credentials} publicBaseUrl={publicBaseUrl} />
    </Modal>
  );
}

/* ── 申請紀錄表窄版收欄（useTableFit） ──
   表格區不夠寬時依序收起申請時間、審核時間、申請用途、審核意見；金鑰名稱、狀態永遠在。
   兩個時間比照金鑰表排在一起：只收申請時間時接在審核時間底下，兩個都收時依先後排在狀態徽章底下；
   申請用途收到名稱底下（最多兩行），審核意見收到狀態底下（整段顯示，被拒絕的原因是下一步的依據）。
   全部欄 1090px：1440（約 1003px）只收申請時間（920px），1366 筆電（約 929px）也是；
   收到只剩名稱、狀態、審核意見 540px，1440 開著 AI 助手（約 567px）還留著審核意見，
   再收掉審核意見 330px，約 500 寬的手機（表格區 448px）也放得下。
   再窄（手機約 325px）改成卡片：名稱、狀態徽章；用途、兩個時間、審核意見點卡片展開（RECORD_CARD_DETAILS） */
const RECORD_FIT_COLUMNS = Object.freeze([
  { id: "name", width: 170 },
  { id: "purpose", width: 210, fold: 3 },
  { id: "status", width: 160 },
  { id: "created_at", width: 170, fold: 1 },
  { id: "reviewed", width: 170, fold: 2 },
  { id: "comment", width: 210, fold: 4 },
]);

/* 卡片點開後列出的欄（申請紀錄沒有詳細視窗，原地展開） */
const RECORD_CARD_DETAILS = Object.freeze(["purpose", "created_at", "reviewed", "comment"]);

/* 窄版收起申請用途時，改寫在名稱底下（最多兩行，全文在 title） */
function RequestNameCell({ row }) {
  const fit = useTableFitContext();
  const item = row.original;
  return (
    <div className={styles.rowMain}>
      <span className={styles.rowName} title={item.api_key_name || undefined}>{item.api_key_name || "—"}</span>
      {fit.isFolded("purpose") && !fit.cards && item.purpose && (
        <span className={`${styles.cellSubline} ${styles.cellSublineClamp}`} title={item.purpose}>{item.purpose}</span>
      )}
    </div>
  );
}

/* 卡片展開區（cardDetail）寫全文：表格裡最多兩行是為了不撐高整列，展開區本來就是要看完整內容 */
function RequestPurposeCell({ row, cardDetail }) {
  const item = row.original;
  return <span className={cardDetail ? styles.cellWrap : styles.cellClamp} title={item.purpose || undefined}>{item.purpose || "—"}</span>;
}

/* 窄版收欄時狀態欄多畫：審核意見（緊接狀態，是這個狀態的原因）、申請時間、審核時間（依先後） */
function RequestStatusCell({ row }) {
  const { t } = useTranslation("ai");
  const fit = useTableFitContext();
  const item = row.original;
  const status = item.status;

  function statusLabel() {
    if (status === "approved") return t("AiApiPage.statusApproved");
    if (status === "rejected") return t("AiApiPage.statusRejected");
    return t("AiApiPage.statusPending");
  }

  const badge = (
    <span className={`${styles.badge} ${styles[`badge_${statusStyle(status)}`]}`}>
      <span className={styles.dot} />
      {statusLabel()}
    </span>
  );
  /* 卡片只放徽章：審核意見、時間在卡片展開區 */
  if (fit.cards) return badge;
  return (
    <>
      {badge}
      {fit.isFolded("comment") && item.review_comment && (
        <div className={`${styles.cellSubline} ${styles.cellSublineWrap} ${statusStyle(status) === "rejected" ? styles.cellSublineDanger : ""}`}>
          {t("AiApiPage.colComment")} {item.review_comment}
        </div>
      )}
      {fit.isFolded("created_at") && fit.isFolded("reviewed") && (
        <FoldedDateLine labelKey="AiApiPage.colAppliedAt" value={item.created_at} />
      )}
      {/* 還沒審核時不寫審核時間：上面的「待審核」徽章已經說了 */}
      {fit.isFolded("reviewed") && item.reviewed_at && (
        <FoldedDateLine labelKey="AiApiPage.colReviewedAt" value={item.reviewed_at} />
      )}
    </>
  );
}

/* 只收起申請時間時，它接在審核時間底下 */
function RequestReviewedCell({ row }) {
  const { t } = useTranslation("ai");
  const fit = useTableFitContext();
  const item = row.original;
  const reviewedAt = item.reviewed_at;
  return (
    <>
      {reviewedAt
        ? formatDateTime(reviewedAt)
        : <span className={styles.cellMuted}>{t("AiApiPage.requestNotReviewed")}</span>}
      {fit.isFolded("created_at") && !fit.cards && <FoldedDateLine labelKey="AiApiPage.colAppliedAt" value={item.created_at} />}
    </>
  );
}

function RequestCommentCell({ row }) {
  const item = row.original;
  /* 審核意見整段顯示：被拒絕的原因是下一步的依據，觸控裝置看不到 title */
  return item.review_comment
    ? <span className={`${styles.cellWrap} ${statusStyle(item.status) === "rejected" ? styles.textDanger : ""}`}>{item.review_comment}</span>
    : <span className={styles.cellMuted}>—</span>;
}

const requestColumns = columnHelper.columns([
  columnHelper.display({ id: "name", header: HeaderLabel, cell: RequestNameCell, meta: columnMeta("AiApiPage.colKeyName") }),
  columnHelper.display({ id: "purpose", header: HeaderLabel, cell: RequestPurposeCell, meta: columnMeta("AiApiPage.colPurpose") }),
  columnHelper.display({ id: "status", header: HeaderLabel, cell: RequestStatusCell, meta: columnMeta("AiApiPage.colStatus") }),
  columnHelper.accessor("created_at", { header: HeaderLabel, cell: DateTimeCell, meta: columnMeta("AiApiPage.colAppliedAt") }),
  columnHelper.display({ id: "reviewed", header: HeaderLabel, cell: RequestReviewedCell, meta: columnMeta("AiApiPage.colReviewedAt") }),
  columnHelper.display({ id: "comment", header: HeaderLabel, cell: RequestCommentCell, meta: columnMeta("AiApiPage.colComment") }),
]);

const requestRowClassName = () => styles.tr;

/* ── Usage stat card ── */
function UsageStatCard({ label, value }) {
  return (
    <div className={styles.usageStatCard}>
      <span className={styles.usageStatLabel}>{label}</span>
      <span className={styles.usageStatValue}>{value}</span>
    </div>
  );
}

/* ── Usage: 逐日 Tokens 折線圖（#7）── */
function DailyUsageChart({ daily }) {
  const { t } = useTranslation("ai");
  const data = useMemo(
    () => (daily ?? []).map((point) => ({
      time: formatMonthDay(point.date),
      input: point.input_tokens,
      output: point.output_tokens,
    })),
    [daily],
  );
  /* 區間內完全沒用量就不畫（統計卡已是 0），有值才值得佔版面 */
  if (data.length === 0 || data.every((point) => !point.input && !point.output)) return null;
  return (
    <RrdChart
      title={t("AiApiPage.usageDailyTitle")}
      data={data}
      series={[
        { key: "input", label: t("AiApiPage.usageStatInputTokens"), color: "--color-info" },
        { key: "output", label: t("AiApiPage.usageStatOutputTokens"), color: "--color-success" },
      ]}
      height={180}
      /* 兩條線要有圖例；Tokens 是整數：刻度寫 45K（跟上面的統計一樣的寫法）、上限取整，滑過顯示完整數字 */
      legend
      niceScale
      formatTick={formatTokensAxis}
      formatValue={formatWholeNumber}
    />
  );
}

/* 圖表 tooltip 的 Tokens：完整數字加千分位，不帶小數 */
function formatWholeNumber(value) {
  return Math.round(Number(value) || 0).toLocaleString("en-US");
}

/* ── Usage: 按模型統計；欄位要有標題，箭頭符號學生看不懂 ── */
function UsageBreakdown({ entries, formatter }) {
  const { t } = useTranslation("ai");
  if (!entries || Object.keys(entries).length === 0) return null;
  return (
    <div className={styles.usageBreakdownList}>
      <div className={`${styles.usageBreakdownRow} ${styles.usageBreakdownHead}`}>
        <span>{t("AiApiPage.recordModel")}</span>
        <span>{t("AiApiPage.usageStatTotalCalls")}</span>
        <span>{t("AiApiPage.usageStatInputTokens")}</span>
        <span>{t("AiApiPage.usageStatOutputTokens")}</span>
      </div>
      {Object.entries(entries).map(([key, stats]) => {
        const name = formatter ? formatter(key) : key;
        return (
          <div key={key} className={styles.usageBreakdownRow}>
            <span className={styles.usageBreakdownKey} title={name}>{name}</span>
            {/* 寬的時候三個數字各佔一欄（這層 display: contents）；容器窄時模型名稱自己一行，
                三個數字接成第二行，沒有表頭可看，輸入、輸出前面帶上字（.usageBreakdownLabel） */}
            <span className={styles.usageBreakdownStats}>
              <span>{t("AiApiPage.callCount", { count: stats.calls ?? stats.requests ?? 0 })}</span>
              <span>
                <span className={styles.usageBreakdownLabel}>{t("AiApiPage.usageInputShort")} </span>
                {formatTokens(stats.input_tokens)}
              </span>
              <span>
                <span className={styles.usageBreakdownLabel}>{t("AiApiPage.usageOutputShort")} </span>
                {formatTokens(stats.output_tokens)}
              </span>
            </span>
          </div>
        );
      })}
    </div>
  );
}

/* call_type 來自 AI 代理記錄的 request_type（backend services/llm_gateway/relay_service.GENERATION_ENDPOINTS）：
   chat_completion、completion、response、embedding、decision。只放 locale 裡
   確實存在的 key，否則畫面會露出 key 字串本身；沒列到的型別直接顯示原字串。 */
export const CALL_TYPE_LABELS = {
  chat_completion: "AiApiPage.callTypeChatCompletion",
  completion: "AiApiPage.callTypeCompletion",
  response: "AiApiPage.callTypeResponse",
  embedding: "AiApiPage.callTypeEmbedding",
  decision: "AiApiPage.callTypeDecision",
};

/* 後端寫入的 error_message 多半是固定代碼（queue_*、*_timeout、upstream_http_* 等），
   不能直接印給使用者：先歸類成說明，畫面再附上原代碼方便對照。
   沒列到的值可能是自由文字，一律只顯示通用訊息、不原樣印出 */
export function usageErrorDescription(message) {
  const code = String(message ?? "").trim();
  if (!code) return null;
  if (code === "client_disconnected") return { key: "AiApiPage.usageErrorClientDisconnected" };
  if (code === "backend_shutdown") return { key: "AiApiPage.usageErrorBackendShutdown" };
  if (code === "queue_timeout") return { key: "AiApiPage.usageErrorQueueTimeout" };
  if (code.startsWith("queue_")) return { key: "AiApiPage.usageErrorServerBusy" };
  if (code.endsWith("_timeout")) return { key: "AiApiPage.usageErrorTimeout" };
  const http = code.match(/^upstream_http_(\d{3})$/);
  if (http) {
    return http[1] === "429"
      ? { key: "AiApiPage.usageErrorRateLimited" }
      : { key: "AiApiPage.usageErrorUpstreamHttp", params: { status: http[1] } };
  }
  if (code === "upstream_unavailable") return { key: "AiApiPage.usageErrorUpstreamUnavailable" };
  if (["upstream_stream_error", "incomplete_stream", "downstream_response_error", "empty_choices"].includes(code)) {
    return { key: "AiApiPage.usageErrorUpstreamStream" };
  }
  if (code === "invalid_json") return { key: "AiApiPage.usageErrorInvalidRequest" };
  if (code === "retry_exhausted") return { key: "AiApiPage.usageErrorRetryExhausted" };
  return { key: "AiApiPage.usageErrorGeneric", generic: true };
}

/* ── Usage record row ── */
function UsageRecordRow({ item }) {
  const { t } = useTranslation("ai");
  const [expanded, setExpanded] = useState(false);

  const succeeded = isOkStatus(item.status);
  const callTypeKey = CALL_TYPE_LABELS[item.call_type];
  const errorDescription = usageErrorDescription(item.error_message);
  const model = formatModelDisplay(item.model_name);
  const createdAt = formatDateTime(item.created_at);
  const detailId = `usage-record-${String(item.id).replace(/[^a-zA-Z0-9_-]/g, "-")}`;
  const totalTokens = item.total_tokens ?? ((item.input_tokens ?? 0) + (item.output_tokens ?? 0));

  return (
    <div className={`${styles.usageRecordRow} ${expanded ? styles.usageRecordRowExpanded : ""}`}>
      <button
        type="button"
        className={styles.usageRecordSummary}
        aria-expanded={expanded}
        aria-controls={detailId}
        aria-label={t(expanded ? "AiApiPage.recordCollapseAria" : "AiApiPage.recordExpandAria", {
          date: createdAt,
          model,
        })}
        onClick={() => setExpanded((value) => !value)}
      >
        {/* 容器變窄時依序收欄（見 .usageRecordScroll 的 @container）：收起的欄改畫在主欄底下（.usageRecordFold*）。
            最窄時（手機）主欄拆開排：第一行日期＋狀態徽章，底下模型、金鑰、Tokens 各佔整行 */}
        <span className={`${styles.usageRecordCell} ${styles.usageRecordMain}`}>
          <span className={styles.usageRecordPrimary}>{createdAt}</span>
          <span className={`${styles.usageRecordMeta} ${styles.usageRecordFoldModel}`} title={model}>{model}</span>
          <span className={`${styles.usageRecordSub} ${styles.usageRecordFoldKey}`} title={item.api_key_name || undefined}>
            {item.api_key_name || "—"}{item.api_key_prefix ? ` · ${item.api_key_prefix}…` : ""}
          </span>
          <span className={`${styles.usageRecordSub} ${styles.usageRecordFoldTokens}`}>
            {formatTokens(item.input_tokens)} / {formatTokens(item.output_tokens)} Tokens
          </span>
        </span>
        <span className={`${styles.usageRecordPrimary} ${styles.usageRecordModel} ${styles.usageRecordColModel}`} title={model}>{model}</span>
        <span className={`${styles.usageRecordCell} ${styles.usageRecordColKey}`}>
          <span className={styles.usageRecordPrimary} title={item.api_key_name || undefined}>{item.api_key_name || "—"}</span>
          {item.api_key_prefix && <span className={styles.usageRecordMeta}>{item.api_key_prefix}…</span>}
        </span>
        <span className={`${styles.usageRecordCell} ${styles.usageRecordColInput}`}>
          <span className={styles.usageRecordToken}>{formatTokens(item.input_tokens)}</span>
          <span className={`${styles.usageRecordSub} ${styles.usageRecordFoldOutput}`}>{t("AiApiPage.recordOutputTokens")} {formatTokens(item.output_tokens)}</span>
        </span>
        <span className={`${styles.usageRecordToken} ${styles.usageRecordColOutput}`}>{formatTokens(item.output_tokens)}</span>
        <span className={`${styles.usageRecordCell} ${styles.usageRecordStatusCell}`}>
          <span className={`${styles.badge} ${succeeded ? styles.badge_success : styles.badge_danger}`}>
            <span className={styles.dot} />
            {succeeded ? t("AiApiPage.recordStatusSuccess") : t("AiApiPage.recordStatusError")}
          </span>
        </span>
        <MIcon
          name="expand_more"
          size={20}
          className={styles.usageRecordChevron}
          aria-hidden="true"
        />
      </button>
      {expanded && (
        <div id={detailId} className={styles.usageRecordExpanded}>
          <dl className={styles.usageRecordDetails}>
            <div>
              <dt>{t("AiApiPage.recordRequestId")}</dt>
              <dd className={styles.usageRecordId}>{item.id}</dd>
            </div>
            <div>
              <dt>{t("AiApiPage.recordRequestType")}</dt>
              <dd>{callTypeKey ? t(callTypeKey) : item.call_type || "—"}</dd>
            </div>
            <div>
              <dt>{t("AiApiPage.recordTotalTokens")}</dt>
              <dd>{formatTokens(totalTokens)}</dd>
            </div>
            <div>
              <dt>{t("AiApiPage.recordLatency")}</dt>
              <dd>{item.request_duration_ms == null ? "—" : t("AiApiPage.recordDuration", { seconds: (item.request_duration_ms / 1000).toFixed(1) })}</dd>
            </div>
          </dl>
          {errorDescription && (
            <div className={styles.usageRecordError} role="alert">
              <MIcon name="error_outline" size={15} />
              <span>
                {t(errorDescription.key, errorDescription.params)}
                {!errorDescription.generic && ` (${item.error_message})`}
              </span>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/* ── My Usage Tab ── */
/* 細項紀錄分頁：每頁 10 筆。這張清單排在統計與圖表底下，一頁 50 筆在桌機約 3600px、手機約 5700px 高，
   分頁列要捲到最底才按得到；管理清單（稽核日誌等）是整頁只有一張表，才用 50 筆。
   頁數變多，所以配一個「全部／成功／失敗」的篩選：最常要找的是失敗那幾筆，不用一頁一頁翻 */
const USAGE_RECORD_PAGE_SIZE = 10;
const NO_RECORDS = Object.freeze([]);

function MyUsageTab() {
  const { t } = useTranslation("ai");
  const [preset, setPreset] = useState("30d");
  const [recordPage, setRecordPage] = useState(0);
  /* 細項紀錄的狀態篩選："all" 全部、"success" 成功、"failed" 失敗（錯誤與取消），後端的 status 參數 */
  const [recordFilter, setRecordFilter] = useState("all");
  const filtering = recordFilter !== "all";
  const recordsPanelRef = useRef(null);
  /* range 只依 preset 算的話，結束時間會凍結在進分頁當下：切回視窗的重抓
     送的還是同一段舊區間，新呼叫永遠不會出現。視窗重新取得焦點或分頁
     重新顯示時 bump 一次，讓 presetToRange 重新以現在換算起訖時間、
     查詢 key 跟著變；手動重試同理 */
  const [rangeEpoch, setRangeEpoch] = useState(0);
  useEffect(() => {
    const refreshRange = () => setRangeEpoch((value) => value + 1);
    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") refreshRange();
    };
    window.addEventListener("focus", refreshRange);
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      window.removeEventListener("focus", refreshRange);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, []);

  /* 區間存成 state、由 preset／rangeEpoch 變動時重新換算，不用 useMemo：
     換算只用到 preset，rangeEpoch 變動時 useMemo 可能被快取住算不出新時間 */
  const [range, setRange] = useState(() => {
    const { startDate, endDate } = presetToRange(preset);
    return { start_date: startDate, end_date: endDate };
  });
  const lastRangeKeyRef = useRef(`${preset}:${rangeEpoch}`);
  useEffect(() => {
    const key = `${preset}:${rangeEpoch}`;
    if (lastRangeKeyRef.current === key) return;
    lastRangeKeyRef.current = key;
    const { startDate, endDate } = presetToRange(preset);
    setRange({ start_date: startDate, end_date: endDate });
  }, [preset, rangeEpoch]);
  const start = range.start_date;
  const end = range.end_date;

  /* 統計與明細走 TanStack Query，以區間（明細再加頁碼）為 key：快速切換時較慢的舊回應只會進舊 key，
     不會蓋掉新的。換區間或換頁時先沿用上一份資料（不閃回載入動畫），背景刷新失敗保留畫面上的資料。 */
  const recordParams = useMemo(
    () => ({
      ...range,
      skip: recordPage * USAGE_RECORD_PAGE_SIZE,
      limit: USAGE_RECORD_PAGE_SIZE,
      /* 選「全部」時不帶這個鍵：快取的 key 跟原本一樣 */
      ...(filtering ? { status: recordFilter } : null),
    }),
    [range, recordPage, filtering, recordFilter],
  );
  const usageQuery = useMyAiUsageQuery(range);
  const recordsQuery = useMyAiUsageRecordsQuery(recordParams);

  const usageData = usageQuery.data;
  /* 錯誤畫面在背景重試期間不閃回載入動畫，按重試才回到載入中（見 useLoadError）。
     換區間時沿用上一個區間的資料照常顯示；但這個區間失敗後，沒有資料時每次重抓 TanStack 都會把
     上一個區間的資料放回來當佔位資料，所以判斷錯誤時佔位資料不算資料，錯誤畫面才不會閃成舊區間的數字 */
  const usageLoad = useLoadError(usageQuery);
  const usageError = Boolean(usageLoad.error);
  const usageLoading = usageData === undefined && !usageError && (usageQuery.isPending || usageQuery.isFetching);
  const recordsData = recordsQuery.data;
  const recordsLoad = useLoadError(recordsQuery);
  const recordsError = Boolean(recordsLoad.error);
  /* 換篩選／換頁時沿用的上一份資料是佔位資料：它屬於舊篩選，不能拿來對新篩選下空狀態結論 */
  const recordsPlaceholder = recordsQuery.isPlaceholderData;
  const recordsLoading = recordsData === undefined && !recordsError && (recordsQuery.isPending || recordsQuery.isFetching);
  const records = recordsData?.data ?? NO_RECORDS;
  const recordsCount = recordsData?.count ?? 0;
  const recordTotalPages = Math.max(Math.ceil(recordsCount / USAGE_RECORD_PAGE_SIZE), 1);
  const loading = usageLoading || recordsLoading;

  /* 重試：兩份一起重抓（與原本相同），沒資料的回到載入中；順便重新換算區間，
     免得重試還是查舊的結束時間 */
  function retryLoad() {
    setRangeEpoch((value) => value + 1);
    usageLoad.retry();
    recordsLoad.retry();
  }

  /* 換頁：清單捲回細項紀錄的開頭（分頁列在清單底下，不捲回去會停在下一頁的最後面） */
  function changeRecordPage(next) {
    setRecordPage(next);
    recordsPanelRef.current?.scrollIntoView({ block: "start", behavior: "smooth" });
  }

  /* 換區間回到第一頁：新區間的筆數不同，舊頁碼可能已經超出範圍 */
  function changePreset(next) {
    setPreset(next);
    setRecordPage(0);
  }

  /* 換篩選回到第一頁：筆數不同，舊頁碼可能已經超出範圍 */
  function changeRecordFilter(next) {
    setRecordFilter(next);
    setRecordPage(0);
  }

  const PRESETS = [
    { value: "7d", label: t("AiApiPage.preset7d") },
    { value: "30d", label: t("AiApiPage.preset30d") },
    { value: "90d", label: t("AiApiPage.preset90d") },
  ];
  const RECORD_FILTERS = [
    { value: "all", label: t("AiApiPage.recordFilterAll") },
    { value: "success", label: t("AiApiPage.recordFilterSuccess") },
    { value: "failed", label: t("AiApiPage.recordFilterFailed") },
  ];

  return (
    <div className={styles.usageTab}>
      <div className={styles.usageDateRow} data-guide="ai-usage-panel">
        <SegmentedControl
          options={PRESETS}
          value={preset}
          onChange={changePreset}
          ariaLabel={t("AiApiPage.usageRangeLabel")}
        />
        {/* 用本地日期顯示；toISOString 是 UTC，台灣凌晨會差一天 */}
        <span className={styles.usageDateRange}>{formatDate(start)} ~ {formatDate(end)}</span>
      </div>

      {loading ? (
        <LoadingState />
      ) : usageError && recordsError ? (
        <ErrorState onRetry={retryLoad} />
      ) : (
        <>
          {/* ── 申請金鑰 API 用量總覽 ── */}
          <div className={styles.usagePanel} data-guide="ai-route-usage">
            <div className={styles.usagePanelHeader}>
              <h3 className={styles.usagePanelTitle}>{t("AiApiPage.usageTitle")}</h3>
              <p className={styles.usagePanelDesc}>{t("AiApiPage.usageDesc")}</p>
            </div>
            {usageError ? (
              <ErrorState onRetry={retryLoad} />
            ) : (
              <>
                <div className={styles.usageStatsGrid}>
                  <UsageStatCard label={t("AiApiPage.usageStatTotalCalls")} value={usageData?.total_requests ?? 0} />
                  <UsageStatCard label={t("AiApiPage.usageStatInputTokens")} value={formatTokens(usageData?.total_input_tokens)} />
                  <UsageStatCard label={t("AiApiPage.usageStatOutputTokens")} value={formatTokens(usageData?.total_output_tokens)} />
                </div>
                <DailyUsageChart daily={usageData?.daily} />
                <UsageBreakdown entries={usageData?.by_model} formatter={formatModelDisplay} />
              </>
            )}
          </div>

          {/* ── 細項呼叫紀錄：沒有資料時只在這裡說一次 ── */}
          <div ref={recordsPanelRef} className={styles.usagePanel} data-guide="ai-usage-records">
            <div className={styles.usagePanelHeaderRow}>
              <h3 className={styles.usagePanelTitle}>{t("AiApiPage.usageRecordsTitle")}</h3>
              {/* 有紀錄（或正在篩選）才放篩選；這段期間完全沒有呼叫時沒有東西可篩。
                  佔位資料期間也保留：新篩選還沒回來，不能因舊清單是空的就把切換卸掉 */}
              {!recordsError && (filtering || records.length > 0 || recordsPlaceholder) && (
                <SegmentedControl
                  options={RECORD_FILTERS}
                  value={recordFilter}
                  onChange={changeRecordFilter}
                  ariaLabel={t("AiApiPage.recordFilterLabel")}
                />
              )}
            </div>
            {recordsError ? (
              <ErrorState onRetry={retryLoad} />
            ) : recordsPlaceholder && records.length === 0 ? (
              /* 上一個篩選的空清單只是佔位資料：新篩選還沒回來，先顯示載入中，不下結論 */
              <LoadingState />
            ) : records.length === 0 && filtering ? (
              /* 篩到沒有符合的呼叫：只說結果；要看全部，上面的切換就在旁邊，不重複放一顆鈕 */
              recordFilter === "failed"
                ? <SharedEmptyState icon="task_alt" title={t("AiApiPage.usageRecordsNoFailed")} />
                : <SharedEmptyState icon="receipt_long" title={t("AiApiPage.usageRecordsNoSuccess")} />
            ) : records.length === 0 ? (
              <SharedEmptyState
                icon="receipt_long"
                title={t("AiApiPage.usageRecordsEmpty")}
                description={t("AiApiPage.usageRecordsEmptyDesc")}
              />
            ) : (
              <>
                {/* 窄版先收次要欄進主欄（輸出→輸入、模型與金鑰→日期，最窄時 Tokens 也→日期），不橫捲（表格規則四） */}
                <div className={styles.usageRecordScroll}>
                  <div className={styles.usageRecordList}>
                    <div className={styles.usageRecordHeader} aria-hidden="true">
                      <span>{t("AiApiPage.recordDate")}</span>
                      <span className={styles.usageRecordColModel}>{t("AiApiPage.recordModel")}</span>
                      <span className={styles.usageRecordColKey}>{t("AiApiPage.recordKey")}</span>
                      <span className={styles.usageRecordColInput}>{t("AiApiPage.recordInputTokens")}</span>
                      <span className={styles.usageRecordColOutput}>{t("AiApiPage.recordOutputTokens")}</span>
                      <span>{t("AiApiPage.recordStatus")}</span>
                      <span />
                    </div>
                    {records.map((item) => (
                      <UsageRecordRow key={`${item.route}-${item.id}`} item={item} />
                    ))}
                  </div>
                </div>
                {/* 共用分頁列（表格規則五）；只有一頁時不畫 */}
                {recordTotalPages > 1 && (
                  <Pagination
                    page={recordPage}
                    totalPages={recordTotalPages}
                    info={t("AiApiPage.recordsPaginationInfo", { total: recordsCount })}
                    onChange={changeRecordPage}
                  />
                )}
              </>
            )}
          </div>
        </>
      )}
    </div>
  );
}

/* ── 可用模型分頁 ──
   用登入身分查（不需要金鑰），還沒申請的人也能先看有哪些模型；名稱就是呼叫 API 時 model 要填的值，
   所以照原樣顯示、不經 formatModelDisplay 改寫，旁邊給複製鈕 */
function ModelNameCell({ getValue }) {
  const { t } = useTranslation("ai");
  const copy = useCopyToClipboard();
  const id = getValue();
  return (
    <div className={styles.modelRow}>
      <code className={styles.modelName}>{id}</code>
      <button
        type="button"
        className={styles.copyBtn}
        onClick={() => copy(t("AiApiPage.colModelName"), id)}
        aria-label={t("AiApiPage.copyModelName", { name: id })}
        title={t("AiApiPage.copyModelName", { name: id })}
      >
        <MIcon name="content_copy" size={16} />
      </button>
    </div>
  );
}

const modelColumns = columnHelper.columns([
  columnHelper.accessor("id", { header: HeaderLabel, cell: ModelNameCell, meta: columnMeta("AiApiPage.colModelName") }),
]);

function ModelsTab() {
  const { t } = useTranslation("ai");
  const modelsQuery = useAvailableAiModelsQuery();
  const view = useQueryView(modelsQuery);
  const models = modelsQuery.data?.data ?? EMPTY;
  const modelsTable = useTable({
    features: baseFeatures,
    columns: modelColumns,
    data: models,
    getRowId: (item) => item.id,
  });

  if (view.loading) return <LoadingState />;
  /* 查不到（模型服務沒回應）跟「沒有模型」是兩回事：查不到給重試，不寫成空清單 */
  if (view.error) return <ErrorState onRetry={view.retry} />;
  if (models.length === 0) {
    return (
      <EmptyState
        icon="model_training"
        title={t("AiApiPage.modelsEmptyTitle")}
        description={t("AiApiPage.modelsEmptyDesc")}
        guideId="ai-models-content"
      />
    );
  }
  return (
    <div className={styles.tableWrap} data-guide="ai-models-content">
      <DataTable table={modelsTable} className={styles.table} rowClassName={requestRowClassName} />
    </div>
  );
}

/* ── Apply key dialog ── */
function ApplyKeyModal({
  closing = false,
  busy = false,
  apiKeyName,
  onApiKeyNameChange,
  nameInvalid,
  nameInputRef,
  purpose,
  onPurposeChange,
  purposeInvalid,
  purposeInputRef,
  duration,
  onDurationChange,
  durationOptions,
  onClose,
  onSubmit,
}) {
  const { t } = useTranslation("ai");
  const purposeLength = purpose.trim().length;

  /* 外框（遮罩、標題列、Esc、焦點、捲動鎖）交給共用 Modal；送出中 Esc／點遮罩／× 都不關 */
  return (
    <Modal
      closing={closing}
      onClose={onClose}
      busy={busy}
      closeButton
      size="md"
      title={t("AiApiPage.applyPanelTitle")}
      data-guide="ai-form"
      closeProps={{ "data-guide": "ai-apply-close" }}
      actions={
        <>
          <button type="button" className={styles.btnSecondary} onClick={onClose} disabled={busy}>
            {t("AiApiPage.cancel")}
          </button>
          <button type="button" className={styles.btnPrimary} onClick={onSubmit} disabled={busy} data-guide="ai-submit">
            <MIcon name="send" size={16} />
            {busy ? t("AiApiPage.submitButtonSubmitting") : t("AiApiPage.submitButton")}
          </button>
        </>
      }
    >
      <div className={styles.field}>
        <label htmlFor="ai-key-name">{t("AiApiPage.formLabelKeyName")}</label>
        <input
          id="ai-key-name"
          ref={nameInputRef}
          type="text"
          className={nameInvalid ? styles.fieldInvalid : undefined}
          value={apiKeyName}
          onChange={(e) => onApiKeyNameChange(e.target.value)}
          placeholder={t("AiApiPage.formPlaceholderKeyName")}
          maxLength={20}
          aria-invalid={nameInvalid}
          aria-describedby={nameInvalid ? "ai-key-name-error" : undefined}
          data-guide="ai-apply-name"
        />
        {nameInvalid && <small id="ai-key-name-error" className={styles.fieldError} role="alert">{t("AiApiPage.formErrorKeyName")}</small>}
      </div>

      <div className={styles.field}>
        <label htmlFor="ai-purpose">{t("AiApiPage.formLabelPurpose")}</label>
        <textarea
          id="ai-purpose"
          ref={purposeInputRef}
          className={purposeInvalid ? styles.fieldInvalid : undefined}
          value={purpose}
          onChange={(e) => onPurposeChange(e.target.value)}
          placeholder={t("AiApiPage.formPlaceholderPurpose")}
          rows={5}
          maxLength={2000}
          aria-invalid={purposeInvalid}
          aria-describedby="ai-purpose-hint"
          data-guide="ai-apply-purpose"
        />
        {/* 字數要求放在欄位正下方，不擠在按鈕列 */}
        <small
          id="ai-purpose-hint"
          className={purposeInvalid ? styles.fieldError : styles.fieldHint}
          role={purposeInvalid ? "alert" : undefined}
        >
          {t(purposeInvalid ? "AiApiPage.formErrorPurpose" : "AiApiPage.formHintPurpose", { count: purposeLength })}
        </small>
      </div>

      <div className={styles.field}>
        <label htmlFor="ai-duration">{t("AiApiPage.formLabelDuration")}</label>
        <select
          id="ai-duration"
          className={styles.durationSelect}
          value={duration}
          onChange={(e) => onDurationChange(e.target.value)}
          data-guide="ai-apply-duration"
        >
          {durationOptions.map((opt) => (
            <option key={opt.value} value={opt.value}>{opt.label}</option>
          ))}
        </select>
      </div>
    </Modal>
  );
}

/* ───────────────────────────── Main ───────────────────────────── */

export default function AiApiPage() {
  const { t } = useTranslation("ai");
  const { user } = useAuth();
  const isStudent = user?.role !== "teacher" && user?.role !== "admin";
  const defaultDuration = isStudent ? "30d" : "never";
  const toast = useToast();
  const [activeTab, setActiveTab] = useState("keys");
  /* API 聊天看過一次就保持掛著（切走只隱藏）：打到一半的草稿、正在產生的回覆不會因為切分頁而消失 */
  const [chatVisited, setChatVisited] = useState(false);
  function selectTab(key) {
    setActiveTab(key);
    if (key === "chat") setChatVisited(true);
  }

  const DURATION_OPTIONS = [
    { value: "1d", label: t("AiApiPage.durationOption1d") },
    { value: "7d", label: t("AiApiPage.durationOption7d") },
    { value: "30d", label: t("AiApiPage.durationOption30d") },
    isStudent
      ? { value: "90d", label: t("AiApiPage.durationOption90d") }
      : { value: "never", label: t("AiApiPage.durationOptionNever") },
  ];

  /* 「API 聊天」用登入者自己核准的金鑰（只在需要時向擁有者專用端點取回、留在記憶體），
     不再打包共用金鑰；絕不能改回讀 VITE_* 環境變數，那會公開在前端 bundle 裡 */
  const TABS = [
    /* 圖示沿用各分頁空狀態的圖示（金鑰 vpn_key、申請紀錄 history） */
    { key: "keys", label: t("AiApiPage.tabKeys"), icon: "vpn_key" },
    { key: "chat", label: t("AiApiPage.tabChat"), icon: "forum" },
    { key: "records", label: t("AiApiPage.tabRecords"), icon: "history" },
    { key: "usage", label: t("AiApiPage.tabUsage"), icon: "insights" },
    /* 排最後：窄螢幕分頁放不下時先收進「更多」的是它，原本四個分頁的位置不變 */
    { key: "models", label: t("AiApiPage.tabModels"), icon: "model_training" },
  ];

  /* ── Form state ── */
  const [apiKeyName, setApiKeyName] = useState("");
  const [nameInvalid, setNameInvalid] = useState(false);
  const nameInputRef = useRef(null);
  const [purpose, setPurpose] = useState("");
  const [duration, setDuration] = useState(defaultDuration);
  useEffect(() => { setDuration(defaultDuration); }, [defaultDuration]);
  const [submitting, setSubmitting] = useState(false);
  const [purposeInvalid, setPurposeInvalid] = useState(false);
  const purposeInputRef = useRef(null);
  const [showApplyModal, setShowApplyModal] = useState(false);
  const applyDialog = useDialogPresence(showApplyModal);
  const [showQuickStart, setShowQuickStart] = useState(false);
  const quickStartDialog = useDialogPresence(showQuickStart);

  /* ── Data ── */
  const [showInactive, setShowInactive] = useState(false);
  const [keyDetail, setKeyDetail] = useState(null);
  const keyDetailDialog = useDialogPresence(keyDetail);
  const closeKeyDetail = useCallback(() => setKeyDetail(null), []);
  const requestStatusRef = useRef(null);

  /* 我的申請與憑證走 TanStack Query。有待審申請時 30 秒背景刷新（審核結果不用整頁重新整理），
     沒有就不輪詢；背景刷新失敗保留畫面上的資料、不跳 toast（網路斷線時每 30 秒一則會轟炸）。
     重抓交錯時較早送出的舊清單會被取消，不會蓋掉新的，也不會讓已提醒過的審核結果再跳一次 */
  const requestsQuery = useMyAiRequestsQuery({
    refetchInterval: (query) => (hasPendingRequest(query.state.data) ? LIST_REFRESH_INTERVAL : false),
  });
  const requestsData = requestsQuery.data;
  const requests = requestsData?.data ?? EMPTY;
  const pendingCount = requests.filter((item) => item.status === "pending").length;
  const credentialsQuery = useMyAiCredentialsQuery({ refetchInterval: pendingCount > 0 ? LIST_REFRESH_INTERVAL : false });
  const credentialsData = credentialsQuery.data;
  const credentials = credentialsData?.data ?? EMPTY;
  const publicBaseUrl = credentialsData?.public_base_url ?? "";
  const aiCache = useAiApiCacheUpdater();
  /* 兩份都到齊才離開載入畫面；任一份首載失敗就顯示錯誤，按重試回到載入畫面。
     失敗看各自的 useLoadError：有待審申請時兩份都在輪詢，沒資料時 v5 每次重抓都清掉 error，
     看 isError／isFetching 的錯誤畫面會每 30 秒閃回載入中 */
  const credentialsLoad = useLoadError(credentialsQuery);
  const requestsLoad = useLoadError(requestsQuery);
  const noData = credentialsData === undefined || requestsData === undefined;
  const loadError = noData && Boolean(credentialsLoad.error || requestsLoad.error);
  const fetching = credentialsQuery.isFetching || requestsQuery.isFetching;
  const loading = noData && !loadError && (credentialsQuery.isPending || requestsQuery.isPending || fetching);

  // 待審的申請有了結果就提醒：學生常開著這頁等審核
  useEffect(() => {
    if (requestsData === undefined) return;
    const nextRequests = requestsData?.data ?? [];
    const previous = requestStatusRef.current;
    let approved = false;
    if (previous) {
      nextRequests.forEach((item) => {
        if (previous.get(item.id) !== "pending") return;
        if (item.status === "approved") {
          approved = true;
          toast.success(t("AiApiPage.requestApprovedToast", { name: item.api_key_name }));
        }
        if (item.status === "rejected") toast.error(t("AiApiPage.requestRejectedToast", { name: item.api_key_name }));
      });
    }
    requestStatusRef.current = new Map(nextRequests.map((item) => [item.id, item.status]));
    /* 核准會發新金鑰：金鑰的輪詢跟著待審數歸零而停，申請先抓回來時金鑰那份可能來不及重抓，這裡補抓一次 */
    if (approved) aiCache.refreshMyCredentials();
  }, [requestsData, toast, t, aiCache]);

  function retryLoad() {
    credentialsLoad.retry();
    requestsLoad.retry();
  }

  /* 操作後在背景重抓（不讓整張表閃成載入動畫），失敗時保留畫面上的資料並提醒 */
  function refreshAfterChange() {
    aiCache.invalidateMine({ throwOnError: true })
      .catch((e) => toast.error(e?.message ?? t("AiApiPage.loadError")));
  }

  /* 到期是依當下時間判斷的，清單內容不變時重抓也拿不到新狀態：
     排一個時器到最近的到期時間，到點更新 now 讓狀態重算，頁面不用重新整理 */
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const delay = nextCredentialExpiryDelay(credentials, new Date(now));
    if (delay === null) return undefined;
    const timer = setTimeout(() => setNow(Date.now()), Math.min(delay, 2147483647));
    return () => clearTimeout(timer);
  }, [credentials, now]);

  const credentialStates = useMemo(
    () => new Map(credentials.map((item) => [item.id, getCredentialState(item, credentials, new Date(now))])),
    [credentials, now],
  );
  const activeCredentials = credentials.filter((item) => credentialStates.get(item.id) === "active");
  const inactiveCredentials = credentials.filter((item) => credentialStates.get(item.id) !== "active");
  // 失效的金鑰預設收起來：每重新產生一次就多一列同名的舊金鑰
  const visibleCredentials = showInactive ? [...activeCredentials, ...inactiveCredentials] : activeCredentials;
  const credentialsTable = useTable({
    features: baseFeatures,
    columns: credentialColumns,
    data: visibleCredentials,
    getRowId: (item) => String(item.id),
  });
  const keysFit = useTableFit(KEY_FIT_COLUMNS);
  const requestsTable = useTable({
    features: baseFeatures,
    columns: requestColumns,
    data: requests,
    getRowId: (item) => String(item.id),
  });
  const recordsFit = useTableFit(RECORD_FIT_COLUMNS);
  /* 目前分頁正顯示帶「新增金鑰」的空狀態時，頁首那顆先藏起來，不要上下兩顆一樣的鈕；
     導覽的 ai-add-key 標記改掛在空狀態那顆上。金鑰／紀錄分頁載入中也先不放，免得閃一下 */
  const listTab = activeTab === "keys" || activeTab === "records";
  const emptyWithAddKey = !loading && !loadError && (
    (activeTab === "keys" && (credentials.length === 0 ? pendingCount === 0 : visibleCredentials.length === 0))
    || (activeTab === "records" && requests.length === 0)
  );
  const showHeaderAddKey = !(listTab && (loading || emptyWithAddKey));

  /* ── Submit request ── */
  const handleSubmit = async () => {
    const name = apiKeyName.trim();
    const nameMissing = !name;
    const purposeTooShort = purpose.trim().length < 10;
    setNameInvalid(nameMissing);
    setPurposeInvalid(purposeTooShort);
    if (nameMissing || purposeTooShort) {
      focusInvalidField((nameMissing ? nameInputRef : purposeInputRef).current);
      return;
    }
    if (!DURATION_OPTIONS.some((option) => option.value === duration)) {
      toast.error(t("AiApiPage.formErrorDuration"));
      return;
    }
    setSubmitting(true);
    try {
      await AiApiService.createRequest({
        purpose: purpose.trim(),
        api_key_name: name,
        duration,
      });
      setPurpose("");
      setApiKeyName("");
      setDuration(defaultDuration);
      setShowApplyModal(false);
      // 申請要等審核，送出後帶到申請紀錄，才看得到它在等
      setActiveTab("records");
      toast.success(t("AiApiPage.submitSuccess"));
      refreshAfterChange();
    } catch (e) {
      toast.error(e?.message ?? t("AiApiPage.submitError"));
    } finally {
      setSubmitting(false);
    }
  };

  const detailItem = keyDetailDialog.item;
  const detailCredential = detailItem
    ? detailItem.apiKey
      ? detailItem.credential
      : credentials.find((item) => item.id === detailItem.credential.id) ?? detailItem.credential
    : null;

  return (
    <div className={styles.page}>
      {/* ── Header：頁面層級的動作放標題右邊（同我的資源、機器範本），分頁自己一列 ── */}
      <PageHeader title={t("AiApiPage.pageTitle")}>
        <button
          type="button"
          className={styles.btnSecondary}
          onClick={() => setShowQuickStart(true)}
          data-guide="ai-quick-start"
        >
          <MIcon name="rocket_launch" size={16} />
          {t("AiApiPage.quickStartButton")}
        </button>
        {showHeaderAddKey && (
          <button
            type="button"
            className={styles.btnPrimary}
            onClick={() => setShowApplyModal(true)}
            data-guide="ai-add-key"
          >
            <MIcon name="add" size={16} />
            {t("AiApiPage.addKeyButton")}
          </button>
        )}
      </PageHeader>

      {/* ── 分頁切換 ── */}
      <div className={styles.tabsBar} data-guide="ai-tabs">
        <Tabs
          ariaLabel={t("AiApiPage.tabsAriaLabel")}
          value={activeTab}
          onChange={selectTab}
          options={TABS.map((tab) => ({
            value: tab.key,
            label: tab.label,
            icon: tab.icon,
            // 金鑰數跟清單一致（只算使用中）；申請紀錄只標待審的，0 就不顯示
            badge: tab.key === "keys"
              ? activeCredentials.length
              : tab.key === "records" && pendingCount > 0 ? pendingCount : undefined,
            buttonProps: {
              "data-guide-tab": tab.key,
              "data-guide-has-content": tab.key !== "keys" || credentials.length > 0 ? "true" : "false",
            },
          }))}
        />
      </div>

      {/* ── Content ── */}
      <div className={styles.content}>
        {/* ---- Tab: API 金鑰 ---- */}
        {activeTab === "keys" && (
          loading ? (
            <LoadingState />
          ) : loadError ? (
            <ErrorState onRetry={retryLoad} />
          ) : credentials.length === 0 ? (
            pendingCount > 0 ? (
              <EmptyState
                icon="hourglass_top"
                title={t("AiApiPage.keysPendingTitle")}
                description={t("AiApiPage.keysPendingDesc")}
                action={(
                  <button type="button" className={styles.btnSecondary} onClick={() => setActiveTab("records")}>
                    {t("AiApiPage.viewRecords")}
                  </button>
                )}
                guideId="ai-keys-content"
              />
            ) : (
              <EmptyState
                icon="vpn_key"
                title={t("AiApiPage.keysEmptyTitle")}
                description={t("AiApiPage.keysEmptyDesc")}
                action={(
                  <button type="button" className={styles.btnPrimary} onClick={() => setShowApplyModal(true)} data-guide="ai-add-key">
                    <MIcon name="add" size={16} />{t("AiApiPage.addKeyButton")}
                  </button>
                )}
                guideId="ai-keys-content"
              />
            )
          ) : (
            <div className={styles.keysSection} data-guide="ai-keys-content">
              {visibleCredentials.length === 0 ? (
                <SharedEmptyState
                  icon="key_off"
                  title={t("AiApiPage.keysNoActiveTitle")}
                  description={t("AiApiPage.keysNoActiveDesc")}
                  action={(
                  <button type="button" className={styles.btnPrimary} onClick={() => setShowApplyModal(true)} data-guide="ai-add-key">
                    <MIcon name="add" size={16} />{t("AiApiPage.addKeyButton")}
                  </button>
                )}
                />
              ) : (
                <div ref={keysFit.ref} className={styles.tableWrap}>
                  <DataTable
                    table={credentialsTable}
                    className={`${styles.table} ${styles.tableKeys}`}
                    fit={keysFit}
                    renderRow={(row) => (
                      <CredentialRow
                        key={row.id}
                        row={row}
                        item={row.original}
                        state={credentialStates.get(row.original.id)}
                        onRefresh={refreshAfterChange}
                        onDeleted={async (credentialId) => {
                          setKeyDetail((current) => current?.credential?.id === credentialId ? null : current);
                          await aiCache.removeMyCredential(credentialId);
                        }}
                        onShowDetails={(credential) => setKeyDetail({ credential, apiKey: null })}
                        onRotated={(credential) => setKeyDetail({ credential, apiKey: credential.api_key || null })}
                      />
                    )}
                  />
                </div>
              )}
              {/* 失效的金鑰併進上方表格，不是接在下面，所以用行內收合的按鈕版（樣子同 Disclosure inline） */}
              {inactiveCredentials.length > 0 && (
                <DisclosureToggle
                  className={styles.inactiveToggle}
                  open={showInactive}
                  onToggle={() => setShowInactive((value) => !value)}
                >
                  {showInactive
                    ? t("AiApiPage.hideInactive")
                    : t("AiApiPage.showInactive", { count: inactiveCredentials.length })}
                </DisclosureToggle>
              )}
            </div>
          )
        )}

        {/* ---- Tab: 申請紀錄 ---- */}
        {activeTab === "records" && (
          loading ? (
            <LoadingState />
          ) : loadError ? (
            <ErrorState onRetry={retryLoad} />
          ) : requests.length === 0 ? (
            <EmptyState
              icon="history"
              title={t("AiApiPage.recordsEmptyTitle")}
              description={t("AiApiPage.recordsEmptyDesc")}
              action={(
                  <button type="button" className={styles.btnPrimary} onClick={() => setShowApplyModal(true)} data-guide="ai-add-key">
                    <MIcon name="add" size={16} />{t("AiApiPage.addKeyButton")}
                  </button>
                )}
              guideId="ai-records-content"
            />
          ) : (
            <div ref={recordsFit.ref} className={styles.tableWrap} data-guide="ai-records-content">
              <DataTable
                table={requestsTable}
                className={`${styles.table} ${styles.tableRecords}`}
                fit={recordsFit}
                cardDetails={RECORD_CARD_DETAILS}
                rowClassName={requestRowClassName}
              />
            </div>
          )
        )}

        {/* ---- Tab: 我的用量 ---- */}
        {activeTab === "usage" && <MyUsageTab />}
        {/* ---- Tab: 可用模型 ---- */}
        {activeTab === "models" && <ModelsTab />}
        {(activeTab === "chat" || chatVisited) && (credentialsData === undefined && credentialsLoad.error ? (
          /* 憑證清單首載失敗時不掛聊天分頁：它只收到空清單，會誤以為沒有金鑰而顯示手動輸入欄位。
             先顯示錯誤與重試，重試成功再掛上聊天分頁 */
          <div hidden={activeTab !== "chat"}>
            <ErrorState onRetry={retryLoad} />
          </div>
        ) : (
          <div hidden={activeTab !== "chat"}>
            <Suspense fallback={<LoadingState />}>
              <AiApiChatTab credentials={activeCredentials} credentialsLoading={loading} active={activeTab === "chat"} />
            </Suspense>
          </div>
        ))}
      </div>

      {detailCredential && (
        <KeyDetailDialog
          key={detailCredential.id}
          credential={detailCredential}
          apiKey={detailItem.apiKey}
          state={detailItem.apiKey ? "active" : credentialStates.get(detailCredential.id) ?? getCredentialState(detailCredential, credentials, new Date(now))}
          closing={keyDetailDialog.closing}
          onClose={closeKeyDetail}
          cancelOnClose={!chatVisited}
        />
      )}

      {/* ── API 快速開始彈窗（原「API 文件」分頁） ── */}
      {quickStartDialog.open && (
        <QuickStartModal
          closing={quickStartDialog.closing}
          credentials={credentials}
          publicBaseUrl={publicBaseUrl}
          onClose={() => setShowQuickStart(false)}
        />
      )}

      {/* ── 申請金鑰彈窗 ── */}
      {applyDialog.open && (
        <ApplyKeyModal
          closing={applyDialog.closing}
          busy={submitting}
          apiKeyName={apiKeyName}
          onApiKeyNameChange={(value) => { setApiKeyName(value); setNameInvalid(false); }}
          nameInvalid={nameInvalid}
          nameInputRef={nameInputRef}
          purpose={purpose}
          onPurposeChange={(value) => { setPurpose(value); setPurposeInvalid(false); }}
          purposeInvalid={purposeInvalid}
          purposeInputRef={purposeInputRef}
          duration={duration}
          onDurationChange={setDuration}
          durationOptions={DURATION_OPTIONS}
          onClose={() => setShowApplyModal(false)}
          onSubmit={handleSubmit}
        />
      )}
    </div>
  );
}
