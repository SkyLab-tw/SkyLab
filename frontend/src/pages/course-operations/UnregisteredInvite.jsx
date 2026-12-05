import { useTranslation } from "react-i18next";
import MIcon from "../../components/MIcon";
import shared from "./CourseOperations.module.scss";

/* 「先加入名單」：名單上有信箱還沒有帳號（學生還沒註冊）時，老師確認信箱沒打錯就可以先加入。
   後端替這些信箱各留一個待註冊的學生帳號，機器照常建；學生之後用同一個信箱註冊或登入就直接接手。
   刻意分兩步、不做成預設：打錯的信箱一旦加入，就是一個沒有人的帳號和一整套機器，送出建機後名單還改不了。
   建立班級第二步與班級工作頁的加入學生視窗共用；要加入哪幾個、加完怎麼收尾由頁面決定 */
export default function UnregisteredInvite({ emails, busy = false, onInvite, className = "" }) {
  const { t } = useTranslation("teaching");
  const count = emails.length;
  if (!count) return null;

  return (
    <div className={`${shared.unregisteredInvite} ${className}`} role="status" data-guide="class-unregistered-invite">
      <MIcon name="how_to_reg" size={18} />
      <div>
        <strong>{t("UnregisteredInvite.title", { count })}</strong>
        <small>{t("UnregisteredInvite.hint")}</small>
      </div>
      <button type="button" className={shared.btnSecondary} disabled={busy} onClick={onInvite}>
        {t("UnregisteredInvite.action", { count })}
      </button>
    </div>
  );
}

/* 名單上還沒註冊的學生：機器照樣會建，等他用這個信箱註冊 */
export function UnregisteredBadge() {
  const { t } = useTranslation("teaching");
  return <em className={shared.unregisteredBadge} title={t("UnregisteredInvite.badgeHint")}>{t("UnregisteredInvite.badge")}</em>;
}
