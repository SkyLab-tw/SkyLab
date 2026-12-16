import { useTranslation } from "react-i18next";
import EmptyState from "../EmptyState/EmptyState";

/**
 * 資源層級的「找不到」狀態：API 回 404（isNotFound）時用，
 * 與一般錯誤（ErrorState）區隔——資源不存在時重試沒有意義。
 * 頁首已有「返回」時不再放同一顆鈕（見 EmptyState 慣例）。
 *
 * @param {string} className   額外樣式（可選）
 * @param {string} title       換掉預設的「找不到這個資源」（例如課程頁寫「找不到這門課程」）
 * @param {string} description 換掉預設說明
 */
export default function NotFoundState({ className, title, description }) {
  const { t } = useTranslation("common");
  return (
    <EmptyState
      icon="search_off"
      title={title ?? t("Error.notFoundTitle")}
      description={description ?? t("Error.notFoundDesc")}
      className={className}
    />
  );
}
