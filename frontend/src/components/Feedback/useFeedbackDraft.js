import { useEffect, useRef, useState } from "react";
import i18n from "../../i18n";
import { FEEDBACK_CATEGORIES, FEEDBACK_MAX_IMAGES } from "../../services/feedback";
import { prepareFeedbackImage } from "./feedbackImages";

let imageSeq = 0;

/**
 * 還沒送出的回饋：類型、內容、附圖。
 *
 * 狀態放在表單外面（由掛表單的那一層持有），對話框關掉再開、打到一半的內容與圖都還在。
 * 附圖是 { id, blob, url }：blob 是整理好、可以直接送出的檔案，url 是給縮圖用的 object URL，
 * 移除、送出、卸載時在這裡統一釋放。
 */
export function useFeedbackDraft() {
  const [category, setCategory] = useState(FEEDBACK_CATEGORIES[0].value);
  const [content, setContent] = useState("");
  const [images, setImages] = useState([]);
  /* 正在整理（縮圖）的張數：這段時間不能送出，名額也先佔著，連貼兩次不會超過上限 */
  const [preparing, setPreparing] = useState(0);
  const imagesRef = useRef([]);
  const reservedRef = useRef(0);
  const mountedRef = useRef(false);

  const commitImages = (next) => {
    imagesRef.current = next;
    setImages(next);
  };

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      imagesRef.current.forEach((image) => URL.revokeObjectURL(image.url));
      imagesRef.current = [];
    };
  }, []);

  /**
   * 加入圖片檔；回傳要顯示給使用者的錯誤訊息（超過張數、某張讀不了…），沒有問題是空陣列。
   * 放得下的照樣加入，放不下或整理失敗的才列在錯誤裡。
   */
  async function addFiles(files) {
    const errors = [];
    const room = FEEDBACK_MAX_IMAGES - imagesRef.current.length - reservedRef.current;
    const accepted = files.slice(0, Math.max(room, 0));
    if (accepted.length < files.length) {
      errors.push(i18n.t("FeedbackForm.tooManyImages", { ns: "components", max: FEEDBACK_MAX_IMAGES }));
    }
    if (accepted.length === 0) return errors;

    reservedRef.current += accepted.length;
    setPreparing((count) => count + accepted.length);
    const results = await Promise.allSettled(accepted.map((file) => prepareFeedbackImage(file)));
    reservedRef.current -= accepted.length;
    /* 整理到一半表單被卸載：不再建立 object URL（沒有人會釋放它） */
    if (!mountedRef.current) return errors;
    setPreparing((count) => count - accepted.length);

    const added = [];
    for (const result of results) {
      if (result.status === "fulfilled") {
        imageSeq += 1;
        added.push({ id: `feedback-image-${imageSeq}`, blob: result.value, url: URL.createObjectURL(result.value) });
      } else {
        errors.push(result.reason?.message ?? i18n.t("image.readFailed", { ns: "services" }));
      }
    }
    if (added.length > 0) commitImages([...imagesRef.current, ...added]);
    return errors;
  }

  function removeImage(id) {
    const target = imagesRef.current.find((image) => image.id === id);
    if (!target) return;
    URL.revokeObjectURL(target.url);
    commitImages(imagesRef.current.filter((image) => image.id !== id));
  }

  /** 送出成功後清空內容與附圖；類型保留，方便接著再送一則 */
  function reset() {
    imagesRef.current.forEach((image) => URL.revokeObjectURL(image.url));
    commitImages([]);
    setContent("");
  }

  return {
    category,
    setCategory,
    content,
    setContent,
    images,
    preparing,
    dirty: content.trim().length > 0 || images.length > 0,
    addFiles,
    removeImage,
    reset,
  };
}
