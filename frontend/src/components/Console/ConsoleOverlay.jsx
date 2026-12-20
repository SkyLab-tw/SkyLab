import MIcon from "../MIcon";
import styles from "./Console.module.scss";

/**
 * 遠端畫面還沒有畫面可看時（連線中、連不上、斷線）蓋在畫面區上的置中說明。
 * 終端機與控制台同一套；連不上、斷線時帶「重新連線」，不必重新整理整頁。
 * 外層（畫面區）要是定位基準（position: relative）。
 *
 * @param {string} icon  圖示
 * @param {"default"|"error"|"muted"} tone 圖示顏色
 * @param {string} title 一句話講現在的狀態
 * @param {string} description 補充（可省略）
 * @param {{ label: string, onClick: () => void }} action 動作鈕（可省略）
 */
export default function ConsoleOverlay({ icon, tone = "default", title, description, action }) {
  const toneClass = tone === "error" ? styles.overlayIconError : tone === "muted" ? styles.overlayIconMuted : "";
  return (
    <div className={styles.overlay} role="status">
      <span className={`${styles.overlayIcon} ${toneClass}`}><MIcon name={icon} size={40} /></span>
      <span className={styles.overlayTitle}>{title}</span>
      {description && <span className={styles.overlayDesc}>{description}</span>}
      {action && (
        <button type="button" className={styles.overlayBtn} onClick={action.onClick}>
          <MIcon name="refresh" size={18} />
          {action.label}
        </button>
      )}
    </div>
  );
}
