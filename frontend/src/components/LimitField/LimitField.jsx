import { useTranslation } from "react-i18next";
import styles from "./LimitField.module.scss";

/**
 * 上限輸入欄：數字輸入＋「無限制」勾選（對應 0）。資源政策頁的全域預設配額卡、個別使用者覆寫的對話框、
 * AI API 的帳號額度卡，以及使用者管理編輯視窗的 AI API 額度共用。
 * 勾了無限制數字欄停用、清空並顯示「無限制」；取消勾選回填 field.fallback。
 *
 * 可以留空的欄位（使用者管理的個人覆寫：留空＝依預設）把 fallback 設成 ""，
 * placeholder 寫出留空時實際會套用的值（「依角色預設（20）」）。
 *
 * field：{ key, label, min, max, fallback, placeholder?, unit?, hint? }；id 是 `${idPrefix}-${key}`
 *   unit：填了數字才在欄位右側顯示的單位（「點/分」）；留空與無限制時不顯示，免得跟提示字疊在一起
 *   hint：欄位下方的一行說明（aria-describedby 指過去）
 */
export default function LimitField({ idPrefix, field, value, onChange }) {
  const { t } = useTranslation("components");
  const { key, label, min, max, fallback, placeholder, unit, hint } = field;
  const id = `${idPrefix}-${key}`;
  const hintId = hint ? `${id}-hint` : undefined;
  const unlimited = value === 0;
  const showUnit = Boolean(unit) && !unlimited && value !== "" && value != null;
  return (
    <div className={styles.field}>
      <label htmlFor={id}>{label}</label>
      <span className={styles.control}>
        <input
          id={id}
          type="number"
          min={min}
          max={max}
          value={unlimited ? "" : value ?? ""}
          placeholder={unlimited ? t("LimitField.unlimited") : placeholder}
          disabled={unlimited}
          aria-describedby={hintId}
          className={unit ? styles.hasUnit : undefined}
          onChange={(e) =>
            onChange(e.target.value === "" ? "" : Number(e.target.value))
          }
        />
        {showUnit && <span className={styles.unit} aria-hidden="true">{unit}</span>}
      </span>
      <label className={styles.unlimitedToggle}>
        <input
          type="checkbox"
          checked={unlimited}
          onChange={(e) => onChange(e.target.checked ? 0 : fallback)}
        />
        {t("LimitField.unlimited")}
      </label>
      {hint && <em id={hintId} className={styles.hint}>{hint}</em>}
    </div>
  );
}
