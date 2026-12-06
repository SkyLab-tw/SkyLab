/**
 * feedbackImages.js
 * 把使用者選的／貼上的圖片整理成可以送出的 Blob。
 *
 * 後端只收 5 MB 以內的 PNG／JPEG／WebP／GIF。截圖多半本來就合格，照原檔送（文字最清楚）；
 * 手機照片、4K 截圖這類偏大的，或後端不收的格式（BMP…），用 canvas 縮到最長邊 2560 再轉 JPEG，
 * 使用者不必自己先壓圖。錯誤訊息會被表單直接 toast，所以依目前語系產生。
 */
import i18n from "../../i18n";
import { FEEDBACK_IMAGE_MAX_BYTES, FEEDBACK_IMAGE_TYPES } from "../../services/feedback";
import { downscaleImage } from "../../utils/image/downscaleImage";

/** 超過這個大小才縮圖；一般的網頁截圖都在這以下 */
export const FEEDBACK_IMAGE_SHRINK_ABOVE_BYTES = 1.5 * 1024 * 1024;
/** 縮圖後的最長邊：留著夠看清楚畫面上的小字 */
const SHRINK_MAX_SIZE = 2560;
const SHRINK_QUALITY = 0.85;

const message = (key, options) => i18n.t(`FeedbackForm.${key}`, { ns: "components", ...options });

const tooLarge = () =>
  new Error(message("imageTooLarge", { max: FEEDBACK_IMAGE_MAX_BYTES / (1024 * 1024) }));

/**
 * @param {File|Blob} file
 * @returns {Promise<Blob>} 原檔（已經合格）或縮小後的 JPEG
 * @throws {Error} 不是圖片、瀏覽器讀不了，或縮完還是超過上限
 */
export async function prepareFeedbackImage(file) {
  if (!file.type.startsWith("image/")) throw new Error(i18n.t("FileDropzone.notAnImage", { ns: "common" }));

  const accepted = FEEDBACK_IMAGE_TYPES.includes(file.type);
  /* GIF 可能是錄下來的操作過程，轉 JPEG 只剩第一格：只要不超過上限就原檔送 */
  const keepUpTo = file.type === "image/gif" ? FEEDBACK_IMAGE_MAX_BYTES : FEEDBACK_IMAGE_SHRINK_ABOVE_BYTES;
  if (accepted && file.size <= keepUpTo) return file;

  let shrunk;
  try {
    ({ blob: shrunk } = await downscaleImage(file, { maxSize: SHRINK_MAX_SIZE, quality: SHRINK_QUALITY }));
  } catch (error) {
    /* 瀏覽器解不開這張圖：原檔本身是後端收的格式、也沒超過上限，就照原檔送 */
    if (accepted && file.size <= FEEDBACK_IMAGE_MAX_BYTES) return file;
    throw accepted ? tooLarge() : error;
  }

  /* 縮完沒有比較小（色塊很少的截圖 PNG 本來就小）時留原檔 */
  const best = accepted && file.size <= shrunk.size ? file : shrunk;
  if (best.size > FEEDBACK_IMAGE_MAX_BYTES) throw tooLarge();
  return best;
}
