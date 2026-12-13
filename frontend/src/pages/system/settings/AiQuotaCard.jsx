import { useTranslation } from "react-i18next";
import styles from "./QuotasSection.module.scss";
import GlobalQuotaFormCard from "./GlobalQuotaFormCard";
import LimitField from "../../../components/LimitField/LimitField";

/**
 * 帳號額度（資源政策頁的「AI API」區塊，AI 模型每人上限上方）：依角色的 AI API 每分鐘點數
 * （同一帳號所有金鑰共用，呼叫模型時依該模型的每人上限扣點）與每人同時進行數。
 * 存在全域預設設定裡，但跟資源上限分開儲存；2026-12 從「全域預設配額」卡的小節搬出來，
 * AI 的設定集中在同一個區塊。每一欄都能勾「無限制」（送 0）；管理員本來就不受限；
 * 個別帳號的點數與同時進行數在使用者管理的編輯視窗覆寫。
 */

const AI_QUOTA_KEYS = ["ai_rpm_student", "ai_rpm_teacher", "ai_max_in_progress"];

function useAiQuotaFields() {
  const { t } = useTranslation("system");
  // fallback：取消「無限制」勾選時回填的預設值（與後端 quota_config 預設相同）；同時進行數沒有上限
  return [
    { key: "ai_rpm_student", label: t("QuotasTab.fieldAiRpmStudent"), min: 1, max: 1000, fallback: 20 },
    { key: "ai_rpm_teacher", label: t("QuotasTab.fieldAiRpmTeacher"), min: 1, max: 1000, fallback: 50 },
    { key: "ai_max_in_progress", label: t("QuotasTab.fieldAiMaxInProgress"), min: 1, fallback: 3 },
  ];
}

export default function AiQuotaCard({ onDirtyChange }) {
  const { t } = useTranslation("system");
  const fields = useAiQuotaFields();
  return (
    <GlobalQuotaFormCard
      keys={AI_QUOTA_KEYS}
      title={t("QuotasTab.aiQuotaTitle")}
      desc={t("QuotasTab.aiQuotaDesc")}
      guideProps={{ "data-guide": "governance-ai-quota" }}
      savedToast={t("QuotasTab.toastAiQuotaUpdated")}
      onDirtyChange={onDirtyChange}
      renderFields={(form, setField) => (
        <div className={styles.formGrid}>
          {fields.map((field) => (
            <LimitField
              key={field.key}
              idPrefix="ai-quota"
              field={field}
              value={form[field.key]}
              onChange={(value) => setField(field.key, value)}
            />
          ))}
        </div>
      )}
    />
  );
}
