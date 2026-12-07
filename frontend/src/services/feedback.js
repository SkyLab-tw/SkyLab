import { apiDelete, apiGet, apiGetBlob, apiPatch, apiPostMultipart } from "./api";
import { BLOB_REQUEST_TIMEOUT_MS } from "./fetchWithTimeout";

/** 與後端 UserFeedbackCreate 的 min_length / max_length 對齊 */
export const FEEDBACK_CONTENT_MIN = 5;
export const FEEDBACK_CONTENT_MAX = 2000;

/** 附圖上限，與後端 models/user_feedback.py 的 USER_FEEDBACK_MAX_ATTACHMENTS／ATTACHMENT_MAX_BYTES 對齊 */
export const FEEDBACK_MAX_IMAGES = 3;
export const FEEDBACK_IMAGE_MAX_BYTES = 5 * 1024 * 1024;
/** 後端依檔頭只收這四種；其他格式（BMP、HEIC…）前端先轉成 JPEG 再送 */
export const FEEDBACK_IMAGE_TYPES = Object.freeze(["image/png", "image/jpeg", "image/webp", "image/gif"]);

/** 回饋類型；文案 key 在 common 命名空間（帳號設定與管理員頁共用） */
export const FEEDBACK_CATEGORIES = Object.freeze([
  { value: "bug", icon: "bug_report", labelKey: "Feedback.categoryBug", color: "danger" },
  { value: "suggestion", icon: "lightbulb", labelKey: "Feedback.categorySuggestion", color: "info" },
  { value: "other", icon: "chat_bubble", labelKey: "Feedback.categoryOther", color: "muted" },
]);

export function feedbackCategoryMeta(value) {
  return FEEDBACK_CATEGORIES.find((c) => c.value === value) ?? FEEDBACK_CATEGORIES[2];
}

/**
 * 使用者回饋：任何登入者從側欄的「回報問題」或「帳號設定 › 關於」送出；管理員在
 * 「使用者回饋」頁看清單與附圖、標記已處理（可改回）或刪除。
 */
export const FeedbackService = {
  /**
   * 送出（{ category, content, app_version?, images? }）；後端回 201。
   * 一律用 multipart：文字欄位之外，images（Blob 陣列，最多 FEEDBACK_MAX_IMAGES 張）
   * 每張一個同名的檔案欄位。有附圖時逾時放寬，慢的網路上傳十幾 MB 不會被 15 秒切斷。
   */
  submit({ category, content, app_version: appVersion, images = [] }) {
    const form = new FormData();
    form.append("category", category);
    form.append("content", content);
    if (appVersion) form.append("app_version", appVersion);
    images.forEach((image, index) => form.append("images", image, image.name || `image-${index + 1}`));
    return apiPostMultipart(
      "/api/v1/feedback/",
      form,
      images.length > 0 ? { timeoutMs: BLOB_REQUEST_TIMEOUT_MS } : undefined,
    );
  },

  /** 管理員取一張附圖的內容（Blob）；圖片端點要帶登入憑證，不能直接放進 <img src> */
  attachment(feedbackId, attachmentId) {
    return apiGetBlob(`/api/v1/feedback/${feedbackId}/attachments/${attachmentId}`);
  },

  /** 管理員清單（新到舊）；params: { skip, limit, status?, category? } */
  listAll(params = {}) {
    const query = new URLSearchParams();
    query.set("skip", String(params.skip ?? 0));
    query.set("limit", String(params.limit ?? 50));
    if (params.status) query.set("status", params.status);
    if (params.category) query.set("category", params.category);
    return apiGet(`/api/v1/feedback/?${query.toString()}`);
  },

  /** 管理員改處理狀態："open" | "resolved" */
  setStatus(feedbackId, status) {
    return apiPatch(`/api/v1/feedback/${feedbackId}`, { status });
  },

  /** 管理員刪除（204） */
  remove(feedbackId) {
    return apiDelete(`/api/v1/feedback/${feedbackId}`);
  },
};
