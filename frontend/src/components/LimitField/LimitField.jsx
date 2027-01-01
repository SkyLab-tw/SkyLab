import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./LimitField.module.scss";

/**
 * 上限輸入欄：數字輸入＋「無限制」勾選（對應 0）。資源政策頁的全域預設配額卡、個別使用者覆寫的對話框、
 * AI API 的帳號額度卡，以及使用者管理編輯視窗的 AI API 額度共用。
 * 勾了無限制數字欄停用、清空並顯示「無限制」；取消勾選回填 field.fallback。
 * 打字途中低於 min 的中間值（含 0）只留在本地草稿、不往上傳，離開欄位時夾到 min；
 * 只有勾選框能送出 0，避免刪數字時剩下的「0」「00」被誤當成無限制。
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
  /* 草稿：低於 min（或非數字）的輸入先留在這裡，欄位顯示使用者打的字；
     父層值從外部改變（勾選框、表單重置）時，草稿跟著作廢。 */
  const [draft, setDraft] = useState(null);
  useEffect(() => {
    setDraft(null);
  }, [value]);
  const showUnit = Boolean(unit) && !unlimited && draft === null && value !== "" && value != null;
  return (
    <div className={styles.field}>
      <label htmlFor={id}>{label}</label>
      <span className={styles.control}>
        <input
          id={id}
          type="number"
          min={min}
          max={max}
          value={unlimited ? "" : draft ?? value ?? ""}
          placeholder={unlimited ? t("LimitField.unlimited") : placeholder}
          disabled={unlimited}
          aria-describedby={hintId}
          className={unit ? styles.hasUnit : undefined}
          onChange={(e) => {
            const raw = e.target.value;
            if (raw === "") {
              setDraft(null);
              onChange("");
              return;
            }
            const num = Number(raw);
            /* 還在 min 以下（含 0、00）或非數字時只存草稿：0 是「無限制」的代碼，
               不能因為打字途中暫時是 0 就往上傳，讓欄位被停用。 */
            if (!Number.isFinite(num) || (min != null && num < min)) {
              setDraft(raw);
              return;
            }
            setDraft(null);
            onChange(num);
          }}
          onBlur={() => {
            /* 草稿離開欄位就定稿：夾到 min，絕不把 0 送出去變成無限制。 */
            if (draft === null) return;
            setDraft(null);
            if (min != null) onChange(min);
          }}
        />
        {showUnit && <span className={styles.unit} aria-hidden="true">{unit}</span>}
      </span>
      <label className={styles.unlimitedToggle}>
        <input
          type="checkbox"
          checked={unlimited}
          onChange={(e) => {
            setDraft(null);
            onChange(e.target.checked ? 0 : fallback);
          }}
        />
        {t("LimitField.unlimited")}
      </label>
      {hint && <em id={hintId} className={styles.hint}>{hint}</em>}
    </div>
  );
}
