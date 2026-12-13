import { Fragment, useEffect, useLayoutEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import MIcon from "../MIcon";
import styles from "./Stepper.module.scss";

/**
 * 標籤全部排開放不下時收成精簡版（只留目前步驟的標籤，其他只剩圓點），跟手機版同一個樣子。
 * 看的是步驟列自己的寬度而不是視窗寬度：桌機開著 AI 助手時內容區只剩一半，
 * 英文的五個步驟排不下，目前步驟會被捲到看不見的地方。
 * 直接改 DOM 屬性、不走 state：量與改在同一個 layout effect／ResizeObserver 回呼內做完，畫面不會先閃一次溢出的樣子。
 */
function fitTrack(track) {
  if (!track) return;
  /* 先恢復完整標籤，把寬度壓到 0 量「連線縮到最短時最少要多寬」，再跟實際寬度比 */
  track.removeAttribute("data-compact");
  const width = track.style.width;
  track.style.width = "0";
  const needed = track.scrollWidth;
  track.style.width = width;
  const compact = needed > track.clientWidth + 1;
  if (compact) track.setAttribute("data-compact", "");
  /* 精簡時其他步驟只剩圓點：滑鼠移上去用 title 說出是哪一步（標籤仍留給螢幕報讀）。
     標籤看得到時不放，免得同一段字再跳一次提示 */
  track.querySelectorAll("button[data-step-label]").forEach((button) => {
    if (compact && !button.hasAttribute("aria-current")) button.title = button.dataset.stepLabel;
    else button.removeAttribute("title");
  });
}

/**
 * 全站共用的步驟列（圓點連線 stepper）。
 * 每一步是可點的圓點＋標籤，步與步之間以連線相接；兩端都「走到了」（已完成或目前）的連線以主色標示。
 * 不算步驟的分頁（例如班級啟用後的上課進度、AI）放 extras：接在分隔線後面，圓點改放圖示、不連線。
 *
 * @param {Array}    steps     [{ key, label, done?, disabled? }]，圓點依序顯示 1、2、3…，done 時換成 ✓；
 *                             disabled 用在精靈式流程「還不能跳過去」的步驟（例如只能往回跳）
 * @param {Array}    extras    [{ key, label, icon }]，選填，icon 為 MIcon 名稱
 * @param {string}   activeKey 目前所在的 key（steps 或 extras 皆可）
 * @param {Function} onSelect  (key) => void
 * @param {string}   ariaLabel 導覽區塊的無障礙名稱
 * @param {string}   className 額外樣式
 */
export default function Stepper({ steps, extras = [], activeKey, onSelect, ariaLabel, className }) {
  const { t } = useTranslation("components");
  const reached = (step) => step.done || step.key === activeKey;
  const trackRef = useRef(null);

  /* 會改變「排開要多寬」的東西：有哪些步驟、標籤文字（換語言）、哪一步是目前步驟（字較粗） */
  const layoutSignature = `${activeKey}|${[...steps, ...extras].map((item) => `${item.key}:${item.label}`).join("|")}`;
  useLayoutEffect(() => {
    fitTrack(trackRef.current);
  }, [layoutSignature]);
  /* 外層變寬變窄（開關 AI 助手、縮放視窗）與字型載入完成後再量一次 */
  useEffect(() => {
    const track = trackRef.current;
    if (!track || typeof ResizeObserver === "undefined") return undefined;
    let alive = true;
    const observer = new ResizeObserver(() => fitTrack(track));
    observer.observe(track);
    document.fonts?.ready?.then(() => { if (alive) fitTrack(track); });
    return () => {
      alive = false;
      observer.disconnect();
    };
  }, []);

  return (
    <nav className={`${styles.stepper}${className ? ` ${className}` : ""}`} aria-label={ariaLabel}>
      <ol ref={trackRef} className={styles.track}>
        {steps.map((step, index) => {
          const active = step.key === activeKey;
          return (
            <Fragment key={step.key}>
              {index > 0 && (
                <li
                  aria-hidden="true"
                  className={`${styles.connector} ${reached(steps[index - 1]) && reached(step) ? styles.connectorReached : ""}`}
                />
              )}
              <li className={styles.item}>
                <button
                  type="button"
                  className={`${styles.step} ${active ? styles.stepActive : ""} ${step.done ? styles.stepDone : ""}`}
                  aria-current={active ? "step" : undefined}
                  data-step-label={step.label}
                  disabled={step.disabled}
                  onClick={() => onSelect(step.key)}
                >
                  <span className={styles.dot} aria-hidden="true">
                    {step.done ? <MIcon name="check" size={15} /> : index + 1}
                  </span>
                  <span className={styles.label}>
                    {step.label}
                    {step.done && <span className={styles.srOnly}>{t("Stepper.doneSuffix")}</span>}
                  </span>
                </button>
              </li>
            </Fragment>
          );
        })}
        {extras.length > 0 && <li aria-hidden="true" className={styles.divider} />}
        {extras.map((extra) => {
          const active = extra.key === activeKey;
          return (
            <li key={extra.key} className={styles.item}>
              <button
                type="button"
                className={`${styles.step} ${active ? styles.stepActive : ""}`}
                aria-current={active ? "page" : undefined}
                data-step-label={extra.label}
                onClick={() => onSelect(extra.key)}
              >
                <span className={styles.dot} aria-hidden="true">
                  <MIcon name={extra.icon} size={15} />
                </span>
                <span className={styles.label}>{extra.label}</span>
              </button>
            </li>
          );
        })}
      </ol>
    </nav>
  );
}
