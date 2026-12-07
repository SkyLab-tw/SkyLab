import { useEffect } from "react";
import { useTranslation } from "react-i18next";
import styles from "./AccountSettingsPage.module.scss";
import FeedbackForm from "../../../components/Feedback/FeedbackForm";
import { useFeedbackDraft } from "../../../components/Feedback/useFeedbackDraft";
import { useUnsavedChangesOptional } from "../../../contexts/UnsavedChangesContext";

/**
 * 「關於」分頁右欄的使用者回饋卡。表單本體（類型、內容、附圖、送出）是共用的 FeedbackForm，
 * 跟側欄「回報問題」對話框同一份；這裡只放卡片外框與離開前的確認。
 * 不需要 GitHub 帳號、內容不公開。送出成功清空內容與附圖（類型保留），打到一半跳離會先確認。
 *
 * @param {string} appVersion 送出時一併記下的前端版本（建置資訊；沒有就不帶）
 */
export default function FeedbackCard({ appVersion }) {
  const { t } = useTranslation("personal");
  const draft = useFeedbackDraft();

  /* 打了字或附了圖還沒送出就算未儲存：側欄導覽、站內連結會先問；
     這個分頁也可能被單獨渲染（測試），沒有 Provider 就略過 */
  const unsaved = useUnsavedChangesOptional();
  const setDirty = unsaved?.setDirty;
  const { dirty } = draft;
  useEffect(() => {
    if (!setDirty) return undefined;
    setDirty(dirty);
    return () => setDirty(false);
  }, [dirty, setDirty]);

  return (
    <div className={styles.card} data-guide="account-feedback">
      <div className={styles.aboutHead}>
        <h2 className={styles.cardTitle}>{t("AboutTab.feedbackTitle")}</h2>
      </div>
      <p className={styles.aboutLead}>{t("AboutTab.feedbackHint")}</p>
      <FeedbackForm draft={draft} appVersion={appVersion} />
    </div>
  );
}
