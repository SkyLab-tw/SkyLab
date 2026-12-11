import { useTranslation } from "react-i18next";
import styles from "./QuotasSection.module.scss";

/**
 * 上限輸入欄：數字輸入 + 「無限制」勾選（對應 0）。資源政策頁的配額表單共用：
 * 全域預設配額卡、個別使用者覆寫的對話框、AI API 的帳號額度卡。
 * 勾了無限制數字欄停用、清空顯示；取消勾選回填 field.fallback（與後端預設相同）。
 *
 * field：{ key, label, min, max, fallback }；id 是 `${idPrefix}-${key}`
 */
export default function LimitField({ idPrefix, field, value, onChange }) {
  const { t } = useTranslation("system");
  const { key, label, min, max, fallback } = field;
  const unlimited = value === 0;
  return (
    <div className={styles.field}>
      <label htmlFor={`${idPrefix}-${key}`}>{label}</label>
      <input
        id={`${idPrefix}-${key}`}
        type="number"
        min={min}
        max={max}
        value={unlimited ? "" : value}
        placeholder={unlimited ? t("QuotasTab.unlimited") : undefined}
        disabled={unlimited}
        onChange={(e) =>
          onChange(e.target.value === "" ? "" : Number(e.target.value))
        }
      />
      <label className={styles.unlimitedToggle}>
        <input
          type="checkbox"
          checked={unlimited}
          onChange={(e) => onChange(e.target.checked ? 0 : fallback)}
        />
        {t("QuotasTab.unlimited")}
      </label>
    </div>
  );
}
