/**
 * Modal — 全站對話框外框
 * 統一處理：portal 到 body、遮罩與進出場動畫、role／aria-modal／aria-labelledby、
 * Esc 與點遮罩關閉（busy 時不關）、開啟時焦點移進對話框並在關閉後還原、Tab 鎖在對話框內、
 * 鎖住底下頁面捲動。各頁只負責放內容。
 *
 * 開關動畫沿用 useDialogPresence，由父層決定掛載：
 *   const presence = useDialogPresence(show);
 *   {presence.open && (
 *     <Modal closing={presence.closing} onClose={() => setShow(false)} title="…" actions={…}>…</Modal>
 *   )}
 *
 * 版型：
 *   - 預設精簡卡：標題、說明、內容、按鈕列排成一欄（確認框、命名框、小表單）
 *   - closeButton：標題列帶 ×，內容區獨立捲動，按鈕列固定在底部（欄位多的表單）
 *     內容只有一兩句的提醒可傳 dividers={false}，拿掉標題列與按鈕列的分隔線
 *   - bare：只給毛玻璃外框，標題列與內容全部自己排（終端機、VNC 這類畫面）
 *
 * @param {boolean} closing 離場動畫中（useDialogPresence 的 closing）
 * @param {() => void} onClose Esc、點遮罩、按 × 時呼叫
 * @param {boolean} busy 送出中：Esc、點遮罩、× 都不關，跟取消鈕的 disabled 一致
 * @param {boolean} backdropClose 點遮罩是否關閉，預設 true。誤點旁邊就會打斷操作的畫面（終端機）傳 false：
 *   點遮罩不關、焦點也留在原處，只能用畫面自己的 × 關
 * @param {"sm"|"log"|"md"|"lg"|"xl"} size 寬度四級 400／640／1100／1280，另有錯誤 log 等寬內容用的 560
 * @param {"dialog"|"screen"} layer screen＝終端機、VNC 這類 AI 讀不到的畫面：蓋過 AI 助手，
 *   鍵盤全部交給畫面（Esc 不關、Tab 不鎖，終端機的 Tab 補全與 vim 的 Esc 才能用）
 * @param {"dialog"|"alertdialog"} role 危險操作確認用 alertdialog
 * @param {"div"|"form"} as 表單型對話框傳 form，onSubmit 等屬性會掛在同一個元素上
 * @param {object} closeProps／actionsProps 額外掛在 × 與按鈕列上的屬性（例如導覽用的 data-guide）
 * @param ref 對話框本體（全螢幕要對它 requestFullscreen）
 */
import { useEffect, useId, useRef } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import MIcon from "../MIcon";
import useBodyScrollLock from "../../hooks/useBodyScrollLock";
import useDialogKeyboard from "../../hooks/useDialogKeyboard";
import styles from "./Modal.module.scss";

const SIZE_CLASS = {
  sm: styles.sizeSm,
  log: styles.sizeLog,
  md: styles.sizeMd,
  lg: styles.sizeLg,
  xl: styles.sizeXl,
};

export default function Modal({
  ref,
  closing = false,
  onClose,
  busy = false,
  backdropClose = true,
  title,
  icon,
  description,
  actions,
  closeButton = false,
  dividers = true,
  bare = false,
  size = "sm",
  layer = "dialog",
  role = "dialog",
  as: Tag = "div",
  className = "",
  closeProps,
  actionsProps,
  onKeyDown,
  children,
  ...rest
}) {
  const { t } = useTranslation("common");
  const dialogRef = useRef(null);
  const titleId = useId();
  const descId = useId();
  const isScreen = layer === "screen";
  const latest = useRef({ onClose, busy, closing, isScreen });

  useEffect(() => {
    latest.current = { onClose, busy, closing, isScreen };
  });

  useBodyScrollLock(true);

  const requestClose = () => {
    const state = latest.current;
    if (!state.busy && !state.closing) state.onClose?.();
  };

  const setDialogRef = (node) => {
    dialogRef.current = node;
    if (typeof ref === "function") ref(node);
    else if (ref) ref.current = node;
  };

  /* Esc 關閉（疊了兩層只關最上面那層）、焦點移進來並在關閉後還原、Tab 鎖在對話框內。
     畫面型（終端機、VNC）鍵盤全部交給畫面：Esc 不關、Tab 不鎖 */
  const trapKeys = useDialogKeyboard(dialogRef, {
    onEscape: () => {
      if (!latest.current.isScreen) requestClose();
    },
    trapTab: !isScreen,
  });

  const handleKeyDown = (event) => {
    onKeyDown?.(event);
    trapKeys(event);
  };

  const heading = title != null && (
    <div className={styles.titleRow}>
      {icon}
      <h2 id={titleId} className={styles.title}>{title}</h2>
    </div>
  );
  const desc = description != null && (
    <p id={descId} className={styles.description}>{description}</p>
  );
  const footer = actions != null && (
    <div {...actionsProps} className={`${styles.actions} ${actionsProps?.className ?? ""}`}>
      {actions}
    </div>
  );

  const layoutClass = bare ? styles.bare : closeButton ? styles.withHeader : styles.compact;
  const dividerClass = closeButton && !bare && !dividers ? styles.noDividers : "";
  const dialogClass = [styles.dialog, SIZE_CLASS[size] ?? styles.sizeSm, layoutClass, dividerClass, className]
    .filter(Boolean)
    .join(" ");

  let content;
  if (bare) {
    content = children;
  } else if (closeButton) {
    content = (
      <>
        <header className={styles.header}>
          {heading}
          <button
            type="button"
            className={styles.closeBtn}
            onClick={requestClose}
            disabled={busy}
            aria-label={t("Modal.close")}
            {...closeProps}
          >
            <MIcon name="close" size={20} />
          </button>
        </header>
        <div className={styles.body}>
          {desc}
          {children}
        </div>
        {footer}
      </>
    );
  } else {
    content = (
      <>
        {heading}
        {desc}
        {children}
        {footer}
      </>
    );
  }

  return createPortal(
    <div
      className={`${styles.overlay} ${isScreen ? styles.overlayScreen : ""} ${closing ? styles.overlayOut : ""}`}
      /* 用 mousedown 且只認遮罩本身：在對話框裡選字拖到外面放開，不會誤關 */
      onMouseDown={(event) => {
        if (event.target !== event.currentTarget) return;
        if (backdropClose) requestClose();
        /* 不關的畫面連焦點都不讓它跑掉，否則點了旁邊要再點一次畫面才能繼續打字 */
        else event.preventDefault();
      }}
    >
      <Tag
        ref={setDialogRef}
        className={dialogClass}
        role={role}
        aria-modal="true"
        aria-labelledby={title != null && !bare ? titleId : undefined}
        aria-describedby={description != null && !bare ? descId : undefined}
        tabIndex={-1}
        onKeyDown={handleKeyDown}
        {...rest}
      >
        {content}
      </Tag>
    </div>,
    document.body,
  );
}
