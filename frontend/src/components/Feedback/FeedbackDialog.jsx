import { useTranslation } from "react-i18next";
import Modal from "../Modal/Modal";
import FeedbackForm from "./FeedbackForm";
import { useFeedbackDraft } from "./useFeedbackDraft";
import useDialogPresence from "../../hooks/useDialogPresence";
import { aboutInfo } from "../../utils/aboutInfo";

/**
 * 回報問題對話框：側欄的「回報問題」開啟，任何頁面都能用，不必先走到帳號設定。
 * 表單本體與「關於」分頁的卡片共用（FeedbackForm）。
 *
 * 這個元件要一直掛著（由 open 決定顯示）：草稿放在這一層，關掉再開、打到一半的
 * 內容與附圖都還在——使用者常常要關掉對話框回頁面再看一眼、或去截圖。
 *
 * @param {boolean} open
 * @param {() => void} onClose Esc、點遮罩、按 ×、送出成功時呼叫
 */
export default function FeedbackDialog({ open, onClose }) {
  const { t } = useTranslation("components");
  const draft = useFeedbackDraft();
  const presence = useDialogPresence(open);

  if (!presence.open) return null;
  return (
    <Modal
      closing={presence.closing}
      onClose={onClose}
      title={t("FeedbackDialog.title")}
      description={t("FeedbackDialog.hint")}
      closeButton
      dividers={false}
      size="md"
    >
      <FeedbackForm draft={draft} appVersion={aboutInfo.version} onSent={onClose} autoFocus />
    </Modal>
  );
}
