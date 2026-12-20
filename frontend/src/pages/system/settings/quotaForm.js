/* 配額表單的數值處理：全域預設的兩張卡（GlobalQuotaFormCard）與個人覆寫對話框（QuotasSection）共用 */

/** 從設定物件取出指定欄位，一律轉成數字（沒有值當 0） */
export function pickNumbers(source, keys) {
  return keys.reduce((acc, key) => {
    acc[key] = Number(source?.[key] ?? 0);
    return acc;
  }, {});
}

/** 表單值正規化：清空的輸入框回退基準值，其餘轉數字 */
export function normNumbers(form, baseline, keys) {
  return keys.reduce((acc, key) => {
    const v = form[key];
    acc[key] = v === "" || Number.isNaN(Number(v)) ? Number(baseline[key]) : Number(v);
    return acc;
  }, {});
}

/** 只取出與基準值不同的欄位，配合後端 partial 更新 */
export function changedFields(form, baseline, keys) {
  return keys.reduce((acc, key) => {
    if (Number(form[key]) !== Number(baseline[key])) acc[key] = Number(form[key]);
    return acc;
  }, {});
}
