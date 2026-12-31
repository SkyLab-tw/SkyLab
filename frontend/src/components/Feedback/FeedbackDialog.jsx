import { useState } from "react";
import { useTranslation } from "react-i18next";
import Modal from "../Modal/Modal";
import FeedbackForm from "./FeedbackForm";
import { useFeedbackDraft } from "./useFeedbackDraft";
import useDialogPresence from "../../hooks/useDialogPresence";
import { aboutInfo } from "../../utils/aboutInfo";

/* 只在有滑鼠的裝置一打開就把游標放進輸入框：觸控裝置聚焦會立刻彈出鍵盤，蓋掉下半部的附加圖片與送出鈕，
   使用者還沒選回饋類型就得先收鍵盤 */
function prefersAutoFocus() {
  return typeof window !== "undefined" && Boolean(window.matchMedia?.("(hover: hover) and (pointer: fine)").matches);
}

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
  /* 送出中的狀態要留在這一層（表單會卸載、草稿不會）：送出途中不讓對話框關掉，
     不然關掉再開時內容還在、可以再送一次；第一個請求完成後也會清掉剛補打的內容 */
  const [sending, setSending] = useState(false);

  if (!presence.open) return null;
  return (
    <Modal
      closing={presence.closing}
      busy={sending}
      onClose={onClose}
      title={t("FeedbackDialog.title")}
      description={t("FeedbackDialog.hint")}
      closeButton
      dividers={false}
      size="md"
    >
      <FeedbackForm
        draft={draft}
        appVersion={aboutInfo.version}
        onSent={onClose}
        onSendingChange={setSending}
        autoFocus={prefersAutoFocus()}
      />
    </Modal>
  );
}
