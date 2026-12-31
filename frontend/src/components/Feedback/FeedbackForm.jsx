import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./Feedback.module.scss";
import MIcon from "../MIcon";
import SegmentedControl from "../SegmentedControl/SegmentedControl";
import FileDropOverlay from "../FileDropzone/FileDropOverlay";
import useFileDrop from "../../hooks/useFileDrop";
import { useToast } from "../../hooks/useToast";
import {
  FEEDBACK_CATEGORIES,
  FEEDBACK_CONTENT_MAX,
  FEEDBACK_CONTENT_MIN,
  FEEDBACK_MAX_IMAGES,
  FeedbackService,
} from "../../services/feedback";

const isImage = (file) => file.type.startsWith("image/");

/* 後端用 Python 的 len() 數碼位（一個表情符號算 1），最短字數也要照碼位數算：
   String.length 算 UTF-16 單位，表情符號會算成 2，含表情的短內容前端會放行、後端回 422 */
const codePointLength = (text) => [...text].length;

/**
 * 回饋表單本體：類型＋內容＋附圖，送出後存進後端、管理員在「使用者回饋」頁看。
 * 側欄的「回報問題」對話框與帳號設定「關於」分頁的卡片共用；外框（標題、說明）由它們自己放。
 *
 * 附圖三種加法：按「附加圖片」選檔、在表單裡直接貼上截圖、把圖片拖進表單（整張表單都是落點，
 * 跟 AI 對話區同一套 useFileDrop＋FileDropOverlay）。說不清楚的畫面問題一張截圖就夠，
 * 所以貼上要能直接用，不必先存檔。
 *
 * @param {ReturnType<import("./useFeedbackDraft").useFeedbackDraft>} draft 還沒送出的內容（由外層持有）
 * @param {string} appVersion 送出時一併記下的前端版本（建置資訊；沒有就不帶）
 * @param {() => void} onSent 送出成功後呼叫（對話框用來關閉自己）
 * @param {((sending: boolean) => void) | undefined} onSendingChange 送出中狀態變動時通知外層（對話框用來在送出途中擋住關閉）
 * @param {boolean} autoFocus 掛上時把焦點放進內容欄（對話框用）
 */
export default function FeedbackForm({ draft, appVersion, onSent, onSendingChange, autoFocus = false }) {
  const { t } = useTranslation("components");
  const toast = useToast();
  const [invalid, setInvalid] = useState(false);
  const [sending, setSending] = useState(false);
  const textareaRef = useRef(null);
  const fileInputRef = useRef(null);
  const { category, content, images, preparing } = draft;
  const full = images.length + preparing >= FEEDBACK_MAX_IMAGES;

  async function addFiles(files) {
    const pictures = files.filter(isImage);
    const errors = pictures.length < files.length ? [t("FileDropzone.notAnImage", { ns: "common" })] : [];
    errors.push(...(await draft.addFiles(pictures)));
    for (const message of new Set(errors)) toast.error(message);
  }

  const { dragging, dropProps } = useFileDrop(addFiles, { disabled: sending });

  function handlePaste(event) {
    const pictures = [...(event.clipboardData?.files ?? [])].filter(isImage);
    if (pictures.length === 0) return;
    /* 從試算表、文件複製文字時，剪貼簿常同時帶一張內容的圖：有純文字就照常貼文字 */
    if (event.clipboardData.getData("text/plain")) return;
    event.preventDefault();
    if (!sending) addFiles(pictures);
  }

  async function submit(event) {
    event.preventDefault();
    if (sending || preparing > 0) return;
    const trimmed = content.trim();
    if (codePointLength(trimmed) < FEEDBACK_CONTENT_MIN) {
      setInvalid(true);
      textareaRef.current?.focus();
      return;
    }
    setSending(true);
    onSendingChange?.(true);
    try {
      await FeedbackService.submit({
        category,
        content: trimmed,
        app_version: appVersion || undefined,
        images: images.map((image) => image.blob),
      });
      draft.reset();
      setInvalid(false);
      toast.success(t("FeedbackForm.sent"));
      onSent?.();
    } catch (err) {
      toast.error(err?.message ?? t("FeedbackForm.failed"));
    } finally {
      setSending(false);
      onSendingChange?.(false);
    }
  }

  return (
    <form className={styles.form} onSubmit={submit} onPaste={handlePaste} noValidate {...dropProps}>
      <SegmentedControl
        options={FEEDBACK_CATEGORIES.map((c) => ({
          value: c.value,
          icon: c.icon,
          label: t(c.labelKey, { ns: "common" }),
        }))}
        value={category}
        onChange={draft.setCategory}
        ariaLabel={t("FeedbackForm.category")}
      />
      <label className={styles.field}>
        {/* 字數放在輸入框裡的右下角：跟著輸入框，不在底下另佔一行 */}
        <span className={styles.textareaWrap}>
        <textarea
          ref={textareaRef}
          className={invalid ? styles.fieldInvalid : undefined}
          aria-label={t("FeedbackForm.content")}
          aria-invalid={invalid}
          rows={5}
          maxLength={FEEDBACK_CONTENT_MAX}
          placeholder={t("FeedbackForm.placeholder")}
          value={content}
          disabled={sending}
          autoFocus={autoFocus}
          onChange={(e) => {
            draft.setContent(e.target.value);
            if (invalid && codePointLength(e.target.value.trim()) >= FEEDBACK_CONTENT_MIN) setInvalid(false);
          }}
        />
          {/* 打滿時變紅，讓人知道為什麼打不進去了 */}
          <span className={`${styles.count} ${content.length >= FEEDBACK_CONTENT_MAX ? styles.countFull : ""}`}>
            {content.length} / {FEEDBACK_CONTENT_MAX}
          </span>
        </span>
        {invalid && (
          <em className={styles.fieldError}>
            {t("FeedbackForm.tooShort", { min: FEEDBACK_CONTENT_MIN })}
          </em>
        )}
      </label>

      <div className={styles.attachments} data-guide="feedback-attachments">
        {images.length > 0 && (
          <ul className={styles.thumbs} aria-label={t("FeedbackForm.images")}>
            {images.map((image, index) => (
              <li key={image.id} className={styles.thumb}>
                <img src={image.url} alt={t("FeedbackForm.imageAlt", { index: index + 1 })} />
                <button
                  type="button"
                  className={styles.thumbRemove}
                  onClick={() => draft.removeImage(image.id)}
                  disabled={sending}
                  aria-label={t("FeedbackForm.removeImage", { index: index + 1 })}
                  title={t("FeedbackForm.removeImage", { index: index + 1 })}
                >
                  <MIcon name="close" size={14} />
                </button>
              </li>
            ))}
          </ul>
        )}
        <div className={styles.attachRow}>
          <button
            type="button"
            className={styles.attachBtn}
            onClick={() => fileInputRef.current?.click()}
            disabled={sending || full}
          >
            <MIcon name="add_photo_alternate" size={18} />
            {preparing > 0 ? t("FeedbackForm.preparingImages") : t("FeedbackForm.attach")}
          </button>
          <span className={styles.attachHint}>{t("FeedbackForm.attachHint", { max: FEEDBACK_MAX_IMAGES })}</span>
          <input
            ref={fileInputRef}
            type="file"
            accept="image/*"
            multiple
            hidden
            tabIndex={-1}
            aria-label={t("FeedbackForm.attach")}
            onChange={(event) => {
              const files = [...event.target.files];
              /* 清掉選取，移除之後才能再選同一個檔 */
              event.target.value = "";
              if (files.length > 0) addFiles(files);
            }}
          />
        </div>
      </div>

      <div className={styles.foot}>
        <button type="submit" className={styles.btnPrimary} disabled={sending || preparing > 0}>
          {sending ? t("FeedbackForm.sending") : t("FeedbackForm.submit")}
        </button>
      </div>

      {dragging && <FileDropOverlay label={t("FeedbackForm.dropHere")} />}
    </form>
  );
}
