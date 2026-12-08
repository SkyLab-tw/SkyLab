/**
 * 瀏覽器的 IANA 時區（例如 Asia/Taipei）。
 * 送出「選的是哪一天」的請求時一起帶（管理員調整到期、核准延期），後端以這個時區的那一天計：
 * 存成當地那天的最後一刻，畫面依本地時區拆回來還是選的那天。
 */
export function browserTimeZone() {
  return Intl.DateTimeFormat().resolvedOptions().timeZone;
}
