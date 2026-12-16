import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import MIcon from "../../../components/MIcon";
import styles from "./DesktopClientPrompt.module.scss";

const SHOW_DELAY_MS = 600;
/* 卡片最寬 340px；視窗窄時縮到兩側各留 16px */
const CARD_MAX_WIDTH = 340;
const VIEWPORT_GUTTER = 16;
/* 箭頭中心離卡片左右緣至少這麼遠，不會跑到圓角上 */
const ARROW_INSET = 20;

function readStorage(storage, key) {
  try { return storage.getItem(key); } catch { return null; }
}

function writeStorage(storage, key) {
  try { storage.setItem(key, "1"); } catch { /* 瀏覽器不給存就只在這次頁面內關掉 */ }
}

/**
 * 頁首「下載連線 App」鈕下方的提示卡：不加遮罩、不搶焦點，頁面照常可操作。
 * 按下載或「不再提醒」後永久不再出現（存 localStorage）；不放關閉叉叉，鍵盤 Esc 只在這次瀏覽階段收起（sessionStorage）。
 * children 是被指向的下載鈕本身，卡片以它為錨點、箭頭對準它的中心。
 */
export default function DesktopClientPrompt({ enabled, userId, downloadUrl, children }) {
  const { t } = useTranslation("personal");
  const anchorRef = useRef(null);
  const [visible, setVisible] = useState(false);
  const [placement, setPlacement] = useState({ width: CARD_MAX_WIDTH, left: 0, arrow: ARROW_INSET });
  const dismissKey = userId ? `skylab:desktop-client-prompt:${userId}` : null;

  useEffect(() => {
    if (!enabled || !dismissKey) {
      setVisible(false);
      return undefined;
    }
    if (readStorage(localStorage, dismissKey) || readStorage(sessionStorage, dismissKey)) return undefined;
    const timer = window.setTimeout(() => setVisible(true), SHOW_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [enabled, dismissKey]);

  /* 預設跟按鈕右緣對齊往左長；左側放不下（窄版頁首換行、按鈕到了左邊）就往右推。
     不管按鈕在哪，整張卡片都留在視窗內、兩側各留 16px；箭頭照樣對準按鈕中心（不超出卡片圓角）。
     寬度用 clientWidth 算（不含直向捲軸）：用 100vw 的話，有捲軸時卡片右緣會貼到捲軸 */
  useLayoutEffect(() => {
    if (!visible) return undefined;
    const measure = () => {
      const anchor = anchorRef.current;
      if (!anchor) return;
      const rect = anchor.getBoundingClientRect();
      const viewport = document.documentElement.clientWidth;
      const width = Math.max(0, Math.min(CARD_MAX_WIDTH, viewport - VIEWPORT_GUTTER * 2));
      const cardLeft = Math.max(VIEWPORT_GUTTER, Math.min(rect.right - width, viewport - VIEWPORT_GUTTER - width));
      const arrow = Math.max(ARROW_INSET, Math.min(rect.left + rect.width / 2 - cardLeft, width - ARROW_INSET));
      setPlacement({ width, left: cardLeft - rect.left, arrow });
    };
    measure();
    window.addEventListener("resize", measure);
    return () => window.removeEventListener("resize", measure);
  }, [visible]);

  useEffect(() => {
    if (!visible) return undefined;
    const dismissForNow = () => {
      writeStorage(sessionStorage, dismissKey);
      setVisible(false);
    };
    const onKeyDown = (event) => {
      if (event.key === "Escape" && !document.querySelector('[aria-modal="true"]')) dismissForNow();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [visible, dismissKey]);

  function dismissForever() {
    writeStorage(localStorage, dismissKey);
    setVisible(false);
  }

  return (
    <span ref={anchorRef} className={styles.anchor}>
      {children}
      {visible && (
        <div
          role="dialog"
          aria-labelledby="desktop-client-prompt-title"
          aria-describedby="desktop-client-prompt-desc"
          className={styles.card}
          style={{
            "--prompt-width": `${placement.width}px`,
            "--prompt-left": `${placement.left}px`,
            "--prompt-arrow": `${placement.arrow}px`,
          }}
        >
          <div className={styles.head}>
            <span className={styles.icon} aria-hidden="true">
              <MIcon name="desktop_windows" size={20} />
            </span>
            <h2 id="desktop-client-prompt-title" className={styles.title}>
              {t("ResourcesPage.desktopPromptTitle")}
            </h2>
          </div>
          {/* 不裝的代價要一眼看到：「網頁上不能複製貼上」單獨一行加圖示、粗體；
              後面接解法，一句講完差別（不要拆成正反兩句講同一件事） */}
          <div id="desktop-client-prompt-desc">
            <p className={styles.warn}>
              <MIcon name="content_paste_off" size={18} />
              <strong>{t("ResourcesPage.desktopPromptWarn")}</strong>
            </p>
            <p className={styles.desc}>{t("ResourcesPage.desktopPromptDesc")}</p>
          </div>
          <div className={styles.actions}>
            <button type="button" className={styles.later} onClick={dismissForever}>
              {t("ResourcesPage.desktopPromptNever")}
            </button>
            <a className={styles.download} href={downloadUrl} onClick={dismissForever}>
              <MIcon name="download" size={16} />
              {t("ResourcesPage.desktopPromptDownload")}
            </a>
          </div>
        </div>
      )}
    </span>
  );
}
