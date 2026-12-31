import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import MIcon from "../MIcon";
import { useToast } from "../../hooks/useToast";
import { copyText } from "../../utils/copyText";
import styles from "./CopyButton.module.scss";

const COPIED_MS = 2000;

/**
 * 複製鈕（只有圖示）：按下把文字放進剪貼簿，圖示換成打勾約 2 秒，
 * 名稱（aria-label／title）同時換成「已複製」；複製失敗才跳 toast。
 * 不另外跳成功 toast：打勾就在按的位置，連按幾次也不會疊一排通知。
 *
 * props
 * - text       要複製的文字，或回傳文字的函式（例如按下時才讀程式碼區塊的 textContent）
 * - label      平常的名稱，例如「複製回覆」「複製程式碼」
 * - tone       "default"：一般底色上；"onCode"：深色程式碼區塊上（--color-code-*）
 * - className  呼叫端的定位與浮出規則
 */
export default function CopyButton({ text, label, tone = "default", className = "" }) {
  const { t } = useTranslation("components");
  const toast = useToast();
  const [copied, setCopied] = useState(false);
  const timerRef = useRef(null);

  /* 卸載時清掉還原計時器，不讓已消失的元件被 setState */
  useEffect(() => () => clearTimeout(timerRef.current), []);

  async function copy() {
    let copied = false;
    try {
      copied = await copyText(typeof text === "function" ? text() : text);
    } catch {
      copied = false;
    }
    if (copied) {
      setCopied(true);
      clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => setCopied(false), COPIED_MS);
    } else {
      toast.error(t("CopyButton.failed"));
    }
  }

  const name = copied ? t("CopyButton.copied") : label;
  const classes = [styles.copy, tone === "onCode" ? styles.onCode : "", copied ? styles.done : "", className];
  return (
    <button type="button" className={classes.filter(Boolean).join(" ")} onClick={copy} aria-label={name} title={name}>
      <MIcon name={copied ? "check" : "content_copy"} size={16} />
    </button>
  );
}
