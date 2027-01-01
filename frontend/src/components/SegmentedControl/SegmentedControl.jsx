import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import MIcon from "../MIcon";
import ListboxPopover from "../ListboxPopover/ListboxPopover";
import useDialogPresence from "../../hooks/useDialogPresence";
import styles from "./SegmentedControl.module.scss";

/** 往上觀察幾層祖先的尺寸：收成下拉後自己變窄，要靠外層變寬才知道該試著展開回來 */
const OBSERVED_ANCESTORS = 8;

/**
 * 全站共用的分段切換器（segmented control）：互斥選項的即時切換——清單篩選（狀態＋數量徽章，可停用單段）、
 * 表單選值（申請模式、題型…）與檢視選項（時間區間、圖表指標、程式語言），一律同一種實心樣子：
 * 外框軌道、選中段主色填滿。窄容器（240px 以下的側欄）加 compact＋fullWidth。
 *
 * 放不下時自動收成下拉：整組換成一顆顯示目前選項的按鈕，點開是共用的 ListboxPopover，字不會被切掉；
 * 外層變寬、放得下時再自動展開回分段。做法是先照常排成分段量有沒有溢出（同一個 layout effect 內，
 * 畫面不會閃），收起後觀察自己與外層幾層祖先的尺寸，有變化就再試一次。頁面不用再加 overflow-x。
 * 收成下拉時 buttonProps（例如導覽用的 data-*）不在畫面上。
 *
 * @param {Array}    options   [{ value, label, icon?, badge?, buttonProps? }]，icon 為可選的 MIcon 名稱，
 *                             badge 為可選的數量徽章，buttonProps 為附加到該段按鈕的原生屬性（如導覽用 data-*、disabled）
 * @param {string}   value     目前選中的 value
 * @param {Function} onChange  (value) => void
 * @param {string}   ariaLabel 群組的無障礙名稱（收成下拉時也是清單的名稱）
 * @param {string}   className 額外樣式
 * @param {boolean}  compact   各段內距縮成 0 8px：給 240px 以下的窄容器（側邊欄分頁），英日文才放得下
 * @param {boolean}  fullWidth 撐滿容器寬度、各段平分：不要在頁面 SCSS 覆寫元件內部的按鈕
 */
export default function SegmentedControl({
  options,
  value,
  onChange,
  ariaLabel,
  className,
  compact = false,
  fullWidth = false,
}) {
  const groupRef = useRef(null);
  const triggerRef = useRef(null);
  const listId = useId();
  const [collapsed, setCollapsed] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const collapsedRef = useRef(false);
  const menuOpenRef = useRef(false);
  const restoreTriggerFocusRef = useRef(false);
  collapsedRef.current = collapsed;
  menuOpenRef.current = menuOpen;
  const menu = useDialogPresence(menuOpen && collapsed, 130);
  const closeMenu = useCallback(() => setMenuOpen(false), []);

  // 放不下：整組溢出，或任一段的內容比按鈕本身還寬。後者只會發生在 fullWidth：
  // 各段被壓到比內容還窄時文字向兩側溢出，溢出落在組內、整組 scrollWidth 不會變大
  const isOverflowing = () => {
    const group = groupRef.current;
    if (!group) return false;
    if (group.scrollWidth > group.clientWidth + 1) return true;
    return [...group.children].some((child) => child.scrollWidth > child.clientWidth + 1);
  };

  // 試著展開前先記下觸發鈕是否還握著焦點：展開後若又量到放不下會立刻收回，
  // 觸發鈕會被重建，收回後要把焦點放回新按鈕
  const rememberTriggerFocus = () => {
    if (collapsedRef.current && triggerRef.current && document.activeElement === triggerRef.current) {
      restoreTriggerFocusRef.current = true;
    }
  };

  // 每次以分段排出來之後量一次：放不下就收成下拉（在畫面更新前完成，不會先閃出被切掉的分段）
  useLayoutEffect(() => {
    const group = groupRef.current;
    if (!group || collapsed) return;
    if (isOverflowing()) setCollapsed(true);
    else if (menuOpenRef.current) setMenuOpen(false);
  });

  // 展開又收回後的新觸發鈕接手焦點。只在焦點掉到 body（舊按鈕被卸載）時還，
  // 使用者已經把焦點移到別處時不要搶
  useLayoutEffect(() => {
    if (!restoreTriggerFocusRef.current || !collapsed) return;
    const trigger = triggerRef.current;
    if (!trigger) return;
    restoreTriggerFocusRef.current = false;
    if (document.activeElement === document.body || document.activeElement == null) trigger.focus();
  });

  // 「寬度」變了：分段狀態就直接量一次（變窄放不下就收）；下拉狀態就試著展開，
  // 展開後放不下，上面的 layout effect 會在畫面更新前收回去。
  // 只看寬度（清單下方的內容自動更新、高度變了不算），清單開著時也不動，免得選到一半被關掉。
  // 自己也要觀察：同一列的兄弟元素變寬把分段擠窄時，外層寬度不變、元件也不重繪，
  // 只有自己寬度變了才能量到溢出。收成下拉後外框寬度跟著目前選項的標籤走，
  // 選到字數不同的選項就會自己變寬變窄，那不是外層變寬：只更新已記的寬度，
  // 不算成需要重量（選項文字變短的情況改由下面的選項內容變化處理）
  useEffect(() => {
    const group = groupRef.current;
    if (!group || typeof ResizeObserver === "undefined") return undefined;
    const widths = new Map();
    const observer = new ResizeObserver((entries = []) => {
      let widthChanged = false;
      for (const entry of entries) {
        const width = Math.round(entry.contentRect.width);
        if (!(collapsedRef.current && entry.target === group) && widths.get(entry.target) !== width) {
          widthChanged = true;
        }
        widths.set(entry.target, width);
      }
      if (!widthChanged || menuOpenRef.current) return;
      if (collapsedRef.current) {
        rememberTriggerFocus();
        setCollapsed(false);
      } else if (isOverflowing()) setCollapsed(true);
    });
    observer.observe(group);
    let node = group.parentElement;
    for (let depth = 0; node && node !== document.body && depth <= OBSERVED_ANCESTORS; depth += 1) {
      observer.observe(node);
      node = node.parentElement;
    }
    return () => observer.disconnect();
  }, []);

  // 收成下拉後選項的文字或徽章變短（例如換語言、清單筆數變少）時，外層寬度不變，
  // 觸發鈕的寬度變化已被上面的觀察者忽略；這裡靠選項內容本身的變化重量一次。
  // 清單開著時不動，免得選到一半被收回；重量後放不下，上面的 layout effect 會收回去
  const optionsSignature = options
    .map((option) => `${String(option.value)}\u0000${String(option.label ?? "")}\u0000${option.badge ?? ""}`)
    .join("\u0001");
  const previousOptionsSignatureRef = useRef(optionsSignature);
  useEffect(() => {
    if (previousOptionsSignatureRef.current === optionsSignature) return;
    previousOptionsSignatureRef.current = optionsSignature;
    if (!collapsedRef.current || menuOpenRef.current) return;
    rememberTriggerFocus();
    setCollapsed(false);
  }, [optionsSignature]);

  // 字型（含圖示字型）載完再試著展開重量：載入前圖示會先顯示成整串英文字，量到的寬度偏大、可能被誤收成下拉
  useEffect(() => {
    const fonts = typeof document !== "undefined" ? document.fonts : null;
    if (!fonts?.addEventListener) return undefined;
    let alive = true;
    const remeasure = () => {
      const group = groupRef.current;
      if (!alive || !group || menuOpenRef.current) return;
      if (collapsedRef.current) {
        rememberTriggerFocus();
        setCollapsed(false);
      } else if (isOverflowing()) setCollapsed(true);
    };
    fonts.ready?.then(remeasure);
    fonts.addEventListener("loadingdone", remeasure);
    return () => {
      alive = false;
      fonts.removeEventListener("loadingdone", remeasure);
    };
  }, []);

  const classes = [
    styles.segment,
    compact && styles.segmentCompact,
    fullWidth && styles.segmentFullWidth,
    collapsed && styles.segmentCollapsed,
    className,
  ].filter(Boolean).join(" ");

  const renderContent = (option) => (
    <>
      {option.icon ? <MIcon name={option.icon} size={14} /> : null}
      {option.label}
      {option.badge != null ? <span className={styles.segmentBadge}>{option.badge}</span> : null}
    </>
  );

  if (collapsed) {
    const selected = options.find((option) => option.value === value);
    return (
      <div ref={groupRef} className={classes} role="group" aria-label={ariaLabel}>
        <button
          ref={triggerRef}
          type="button"
          className={styles.collapsedTrigger}
          aria-haspopup="listbox"
          aria-expanded={menuOpen}
          aria-controls={menuOpen ? listId : undefined}
          onClick={() => setMenuOpen((open) => !open)}
          onKeyDown={(event) => {
            // 跟原生下拉一樣：上下鍵直接展開
            if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
            event.preventDefault();
            setMenuOpen(true);
          }}
        >
          <span className={styles.collapsedLabel}>{selected ? renderContent(selected) : null}</span>
          <MIcon name="expand_more" size={18} className={styles.collapsedChevron} />
        </button>
        {menu.open && (
          <ListboxPopover
            id={listId}
            anchorRef={triggerRef}
            ariaLabel={ariaLabel}
            options={options.map((option) => ({
              value: option.value,
              label: <span className={styles.optionLabel}>{renderContent(option)}</span>,
              disabled: Boolean(option.buttonProps?.disabled),
            }))}
            value={value}
            onSelect={onChange}
            onClose={closeMenu}
            closing={menu.closing}
          />
        )}
      </div>
    );
  }

  return (
    <div ref={groupRef} className={classes} role="group" aria-label={ariaLabel}>
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          {...option.buttonProps}
          className={`${styles.segmentBtn} ${value === option.value ? styles.segmentActive : ""}`}
          onClick={() => onChange(option.value)}
          aria-pressed={value === option.value}
        >
          {renderContent(option)}
        </button>
      ))}
    </div>
  );
}
