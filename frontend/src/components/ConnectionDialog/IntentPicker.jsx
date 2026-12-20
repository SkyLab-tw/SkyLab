/**
 * IntentPicker
 * 對話框第一步：「你要做什麼？」四張卡；呼叫端可用 intents 只留一部分
 * （課程環境模板沒有「上網」與「自己寫規則」）。
 * 選定後收合成一行，留一顆「更改」可以回頭；編輯既有發布時意圖鎖死不給改。
 * unavailable（{ 意圖: 原因 }）：暫時不能選的卡片反灰，說明改寫成原因（例如課程模板的連線已達上限）。
 * data-guide="connection-dialog-endpoints" 是防火牆導覽「表單」步驟的聚光目標（兩種狀態都掛）。
 */

import { useTranslation } from "react-i18next";
import MIcon from "../MIcon";
import { INTENT_META, INTENT_ORDER } from "./intents";
import styles from "./ConnectionDialog.module.scss";

export default function IntentPicker({ value, onChange, locked = false, intents = INTENT_ORDER, unavailable = {} }) {
  const { t } = useTranslation("components");

  if (value) {
    const meta = INTENT_META[value];
    /* 編輯既有發布：意圖鎖死，維持不可點的說明列 */
    if (locked) {
      return (
        <div className={styles.intentChip} data-guide="connection-dialog-endpoints">
          <MIcon name={meta.icon} size={18} />
          <strong>{t(meta.labelKey)}</strong>
        </div>
      );
    }
    /* 整條 chip 都可點回四卡選擇；右側藥丸是視覺提示不是獨立按鈕（button 不能巢狀） */
    return (
      <button
        type="button"
        className={`${styles.intentChip} ${styles.intentChipClickable}`}
        onClick={() => onChange(null)}
        data-guide="connection-dialog-endpoints"
      >
        <MIcon name={meta.icon} size={18} />
        <strong>{t(meta.labelKey)}</strong>
        <span className={styles.intentChange}>{t("ConnectionDialog.changeIntent")}</span>
      </button>
    );
  }

  return (
    <div className={styles.field} data-guide="connection-dialog-endpoints">
      {/* 視覺上不放「你要做什麼？」標題，卡片自己會說話；提示留在 aria-label */}
      <div className={styles.intentGrid} role="group" aria-label={t("ConnectionDialog.intentPrompt")}>
        {intents.map((intent) => {
          const meta = INTENT_META[intent];
          const reason = unavailable[intent];
          return (
            <button
              key={intent}
              type="button"
              className={styles.intentCard}
              onClick={() => onChange(intent)}
              disabled={Boolean(reason)}
            >
              <MIcon name={meta.icon} size={22} />
              <strong>{t(meta.labelKey)}</strong>
              <span>{reason || t(meta.descKey)}</span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
