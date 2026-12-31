import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import MIcon from "../MIcon";
import ActionMenu from "../ActionMenu/ActionMenu";
import useDialogPresence from "../../hooks/useDialogPresence";
import styles from "./Console.module.scss";

/**
 * 遠端畫面（網頁終端機、VM 控制台、教室觀看）共用的標題列：類型圖示、機器名稱、連線狀態、動作鈕、×。
 *
 * 動作鈕一律是規範款：只有圖示的用 32×32 圖示鈕（帶 aria-label），帶字的用 32px 次要鈕；danger 的改紅字細框（同 btn-danger-outline）。
 * 寬度不夠時（機器名稱被擠到要截字），標了 collapsible 的動作收進最後一顆 ⋮，名稱放得下再自動展開回來。
 * 做法同 SegmentedControl：先照常排、量名稱有沒有被截（畫面更新前），收起後標題列寬度變了再試著展開。
 *
 * @param {string} icon        類型圖示（terminal、desktop_windows、cast）
 * @param {"primary"|"success"} tone 圖示底色
 * @param {string} kind        類型名稱（「終端機」）：滑過圖示看得到，報讀時接在名稱前面；畫面上只寫名稱
 * @param {string} title       機器名稱
 * @param {string} titleId     標題的 id，外框用 aria-labelledby 指過來時傳
 * @param {"connecting"|"connected"|"disconnected"|"error"} status
 * @param {string} statusLabel 狀態文字
 * @param {Array}  actions     [{ key, icon, label, onClick, showLabel?, collapsible?, danger?, disabled?, title?, active?, testId? }]
 *                             showLabel：圖示加字的次要鈕（否則是圖示鈕）；danger：紅色（終端機的清除畫面、重設終端機）；
 *                             active：按下中的切換鈕（接管控制）
 * @param {boolean} keepFocus  按鈕用滑鼠按時不搶走畫面的鍵盤焦點（按完直接繼續打字）
 * @param {() => void} onClose 有傳才顯示 ×（彈出視窗用；分頁沒有關閉這回事）
 * @param {string} closeLabel  × 的說明，預設「關閉」
 */
export default function ConsoleHeader({
  icon,
  tone = "primary",
  kind,
  title,
  titleId,
  status,
  statusLabel,
  actions = [],
  keepFocus = false,
  onClose,
  closeLabel,
}) {
  const { t } = useTranslation("components");
  const headerRef = useRef(null);
  const titleRef = useRef(null);
  const moreRef = useRef(null);
  const menuId = useId();
  const [collapsed, setCollapsed] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const collapsedRef = useRef(false);
  const menuOpenRef = useRef(false);
  /* 選單開著期間被略過的量測（寬度或文字變過）：關閉時才補量一次 */
  const remeasureOnCloseRef = useRef(false);
  collapsedRef.current = collapsed;
  menuOpenRef.current = menuOpen;

  const collapsible = actions.filter((action) => action.collapsible);
  const showMore = collapsed && collapsible.length > 0;
  const menu = useDialogPresence(menuOpen && showMore, 130);

  /* 名稱被截字＝標題列放不下 */
  const cramped = () => {
    const el = titleRef.current;
    return Boolean(el) && el.scrollWidth > el.clientWidth + 1;
  };

  /* 影響放不下判斷的文字：名稱、狀態文字與各動作的圖示、標籤、是否帶字與可否收進 ⋮ */
  const fitSignature = JSON.stringify([
    title,
    statusLabel,
    actions.map((action) => [action.key, action.icon, action.label, action.showLabel, action.collapsible]),
  ]);

  // ⋮ 不見時（例如斷線拿掉可收進的動作）選單不可能再開：把開著的狀態歸零，
  // 否則重連時選單會自己彈出來，menuOpenRef 也會一直擋住重新量測
  useEffect(() => {
    if (!showMore) setMenuOpen(false);
  }, [showMore]);

  // 文字變短時標題列外框寬度不變，ResizeObserver 不會觸發：簽章變了就試著展開，
  // layout effect 會在放不下時收回去。選單開著時先不動，關閉時下面的 effect 補量
  useEffect(() => {
    if (menuOpenRef.current) {
      remeasureOnCloseRef.current = true;
      return;
    }
    if (!collapsedRef.current) return;
    setCollapsed(false);
  }, [fitSignature]);

  // 選單關著之後再量一次：開著選單期間寬度或文字變過的量測被略過，關閉時補上，
  // 免得收合狀態一直留到下一次視窗寬度變化；沒變過就不動
  useEffect(() => {
    if (menuOpen || !remeasureOnCloseRef.current) return;
    remeasureOnCloseRef.current = false;
    if (collapsedRef.current) setCollapsed(false);
    else if (cramped()) setCollapsed(true);
  }, [menuOpen]);

  // 每次照常排出來之後量一次：放不下就收（在畫面更新前完成，不會先閃出被擠掉的名稱）
  useLayoutEffect(() => {
    if (!collapsed && collapsible.length > 0 && cramped()) setCollapsed(true);
  });

  // 標題列寬度變了：展開狀態直接量（變窄放不下就收）；收起狀態就試著展開，放不下上面會在畫面更新前收回去。
  // 選單開著時不動，免得選到一半觸發鈕不見
  useEffect(() => {
    const header = headerRef.current;
    if (!header || typeof ResizeObserver === "undefined") return undefined;
    let lastWidth = null;
    const observer = new ResizeObserver((entries = []) => {
      const width = Math.round(entries[0]?.contentRect?.width ?? header.clientWidth);
      if (width === lastWidth) return;
      // 選單開著時不量，但記下有變過：關閉時由上面的 effect 補量一次
      if (menuOpenRef.current) {
        remeasureOnCloseRef.current = true;
        return;
      }
      lastWidth = width;
      if (collapsedRef.current) setCollapsed(false);
      else if (cramped()) setCollapsed(true);
    });
    observer.observe(header);
    return () => observer.disconnect();
  }, []);

  // 字型（含圖示字型）載完再量一次：載入前圖示是一串英文字，量到的寬度偏大、可能被誤收
  useEffect(() => {
    const fonts = typeof document !== "undefined" ? document.fonts : null;
    if (!fonts?.addEventListener) return undefined;
    let alive = true;
    const remeasure = () => {
      if (!alive) return;
      if (menuOpenRef.current) {
        remeasureOnCloseRef.current = true;
        return;
      }
      if (collapsedRef.current) setCollapsed(false);
      else if (cramped()) setCollapsed(true);
    };
    fonts.ready?.then(remeasure);
    fonts.addEventListener("loadingdone", remeasure);
    return () => {
      alive = false;
      fonts.removeEventListener("loadingdone", remeasure);
    };
  }, []);

  const holdFocus = keepFocus ? (event) => event.preventDefault() : undefined;
  const shown = showMore ? actions.filter((action) => !action.collapsible) : actions;

  return (
    <div ref={headerRef} className={styles.header}>
      <span className={`${styles.icon} ${tone === "success" ? styles.iconSuccess : ""}`} title={kind}>
        <MIcon name={icon} size={18} />
      </span>
      <span className={styles.titleGroup}>
        <span ref={titleRef} id={titleId} className={styles.title} title={title}>
          {kind && <span className={styles.srOnly}>{kind}：</span>}
          {title}
        </span>
        <span className={`${styles.dot} ${styles[`dot_${status}`] ?? ""}`} />
        <span className={styles.statusText}>{statusLabel}</span>
      </span>

      {shown.map((action) => (
        <button
          key={action.key}
          type="button"
          className={[
            action.showLabel ? styles.textBtn : styles.iconBtn,
            action.danger ? styles.btnDanger : "",
            action.active ? styles.btnActive : "",
          ].filter(Boolean).join(" ")}
          aria-label={action.showLabel ? undefined : action.label}
          aria-pressed={action.active === undefined ? undefined : action.active}
          title={action.title ?? (action.showLabel ? undefined : action.label)}
          disabled={action.disabled}
          data-testid={action.testId}
          onMouseDown={holdFocus}
          onClick={action.onClick}
        >
          <MIcon name={action.icon} size={16} />
          {action.showLabel && action.label}
        </button>
      ))}

      {/* ⋮ 一直渲染、展開時只藏起來：收合狀態來回切換時節點不換，
          焦點與按下的那一下都不會因為按鈕被卸載重建而掉掉
          （.iconBtn 的 display 會蓋過 hidden 的預設樣式，所以連 inline 樣式一起藏） */}
      {collapsible.length > 0 && (
        <button
          ref={moreRef}
          type="button"
          className={styles.iconBtn}
          hidden={!showMore}
          style={showMore ? undefined : { display: "none" }}
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          aria-controls={menuOpen ? menuId : undefined}
          aria-label={t("ConsoleHeader.moreActions")}
          title={t("ConsoleHeader.moreActions")}
          onMouseDown={holdFocus}
          onClick={() => setMenuOpen((open) => !open)}
        >
          <MIcon name="more_vert" size={18} />
        </button>
      )}
      {menu.open && (
        <ActionMenu
          id={menuId}
          anchorRef={moreRef}
          ariaLabel={t("ConsoleHeader.moreActions")}
          closing={menu.closing}
          onClose={() => setMenuOpen(false)}
          items={collapsible.map((action, index) => ({
            key: action.key,
            icon: action.icon,
            label: action.label,
            title: action.title,
            disabled: action.disabled,
            danger: action.danger,
            /* 紅色項排在一般項後面時，中間照 ActionMenu 慣例隔一條線 */
            separatorBefore: Boolean(action.danger) && index > 0 && !collapsible[index - 1].danger,
            onSelect: action.onClick,
          }))}
        />
      )}

      {onClose && (
        <button
          type="button"
          className={styles.closeBtn}
          onClick={onClose}
          aria-label={closeLabel ?? t("Modal.close", { ns: "common" })}
          title={closeLabel}
        >
          <MIcon name="close" size={18} />
        </button>
      )}
    </div>
  );
}
