import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./FeedbackPage.module.scss";
import MIcon from "../../../components/MIcon";
import Modal from "../../../components/Modal/Modal";
import useDialogPresence from "../../../hooks/useDialogPresence";
import { useQueryView } from "../../../hooks/useQueryLoadState";
import { useFeedbackAttachmentQuery } from "../../../queries/feedback";

/** Blob → 可以放進 <img src> 的 object URL；換圖或卸載時釋放 */
function useObjectUrl(blob) {
  const [url, setUrl] = useState(null);
  useEffect(() => {
    if (!blob) {
      setUrl(null);
      return undefined;
    }
    const next = URL.createObjectURL(blob);
    setUrl(next);
    return () => URL.revokeObjectURL(next);
  }, [blob]);
  return url;
}

/**
 * 一張附圖的縮圖。圖片端點要帶登入憑證，<img> 不能直接指過去，所以先抓成 Blob 再轉 object URL。
 * 載入中是空框；載入失敗顯示破圖圖示，按一下重試。
 */
function AttachmentThumb({ feedbackId, attachment, index, onOpen }) {
  const { t } = useTranslation("system");
  const query = useFeedbackAttachmentQuery(feedbackId, attachment.id);
  const view = useQueryView(query);
  const url = useObjectUrl(query.data);
  const label = t("FeedbackPage.attachmentAlt", { index: index + 1 });

  if (view.error) {
    return (
      <button
        type="button"
        className={`${styles.thumb} ${styles.thumbFailed}`}
        onClick={() => view.retry()}
        title={t("FeedbackPage.attachmentRetry")}
        aria-label={`${label}：${t("FeedbackPage.attachmentRetry")}`}
      >
        <MIcon name="broken_image" size={22} />
      </button>
    );
  }
  if (!url) {
    return <span className={`${styles.thumb} ${styles.thumbLoading}`} role="img" aria-label={label} aria-busy="true" />;
  }
  return (
    <button
      type="button"
      className={styles.thumb}
      onClick={() => onOpen({ url, label })}
      title={t("FeedbackPage.attachmentOpen")}
      aria-label={`${label}：${t("FeedbackPage.attachmentOpen")}`}
    >
      <img src={url} alt={label} />
    </button>
  );
}

/**
 * 一則回饋的附圖列：縮圖排一排，點開在對話框看原圖（可另開分頁放大）。
 * 沒有附圖時不佔位置。
 */
export default function FeedbackAttachments({ feedbackId, attachments }) {
  const { t } = useTranslation("system");
  /* 正在看的那張另外記著：關閉時不清掉，離場動畫播完之前畫面上還要有圖 */
  const [viewing, setViewing] = useState(null);
  const [open, setOpen] = useState(false);
  const presence = useDialogPresence(open);

  if (!attachments?.length) return null;
  return (
    <>
      <div className={styles.attachments} aria-label={t("FeedbackPage.attachments")} role="group">
        {attachments.map((attachment, index) => (
          <AttachmentThumb
            key={attachment.id}
            feedbackId={feedbackId}
            attachment={attachment}
            index={index}
            onOpen={(image) => {
              setViewing(image);
              setOpen(true);
            }}
          />
        ))}
      </div>
      {presence.open && viewing && (
        <Modal
          closing={presence.closing}
          onClose={() => setOpen(false)}
          title={viewing.label}
          closeButton
          size="lg"
          actions={(
            <a className={styles.btnSecondary} href={viewing.url} target="_blank" rel="noopener noreferrer">
              <MIcon name="open_in_new" size={16} />
              {t("FeedbackPage.attachmentNewTab")}
            </a>
          )}
        >
          <img className={styles.lightboxImage} src={viewing.url} alt={viewing.label} />
        </Modal>
      )}
    </>
  );
}
