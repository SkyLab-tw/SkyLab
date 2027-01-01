/**
 * LifecycleCard — 生命週期
 * 固定顯示到期日、自動關機、閒置偵測與預定刪除。改到期有兩條路：
 * - 擁有者「申請延長到期日」，走管理員審核；老師還可以在同一張單申請改成無期限。
 * - 管理員「調整到期日」，直接生效不用審核，可以定在某一天，也可以改成無期限。
 */

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "../ResourceDetailPage.module.scss";
import MIcon from "../../../../../components/MIcon";
import Modal from "../../../../../components/Modal/Modal";
import useDialogPresence from "../../../../../hooks/useDialogPresence";
import { useToast } from "../../../../../hooks/useToast";
import { useConfirm } from "../../../../../components/ConfirmDialog/ConfirmProvider";
import { useAuth } from "../../../../../contexts/AuthContext";
import { ResourcesService } from "../../../../../services/resources";
import { SpecChangeRequestsService } from "../../../../../services/specChangeRequests";
import { useMySpecChangeRequestsQuery, useSpecChangeRequestCacheUpdater } from "../../../../../queries/specChangeRequests";
import { focusInvalidField } from "../../../../../utils/focusField";
import { canTeachUser, isAdminUser } from "../../../../../utils/roles";
import { browserTimeZone } from "../../../../../utils/timeZone";
import { codePointLength } from "../../../../../utils/passwordChars";
import { AUTO_STOP_REASON_KEYS, effectiveExpiryIso, formatDate, formatDateTime, isExpiryFromWindow, localDateIso } from "../lifecycleFormat";
import { formatExpiryDate } from "../../../../../utils/formatDate";

/* 延長申請的下限要同時晚於當地的今天與 UTC 的今天：
   後端以 UTC 的今天比較，只取當地明天會在 UTC 以西被拒絕；
   只取 UTC 的明天又會在台灣清晨算出當地今天，核准時已過期。
   取兩者較晚的那天，送出的日期兩邊都算未來 */
function tomorrowIso() {
  const d = new Date();
  d.setDate(d.getDate() + 1);
  return d.toISOString().slice(0, 10);
}

/* 延期申請上限：後端以送出的瀏覽器時區今天比較，日期超過今天起 366 天就退回。
   取 UTC 與當地今天加 366 天較早的那天，送出的日期兩邊都算在一年內 */
function extensionMaxIso() {
  const utc = new Date();
  utc.setUTCDate(utc.getUTCDate() + 366);
  const local = new Date();
  local.setDate(local.getDate() + 366);
  return [utc.toISOString().slice(0, 10), localDateIso(local)].sort().at(0);
}

/* 管理員調整帶著瀏覽器時區送出，後端以他當地的今天比較，下限也用當地的明天 */
function localTomorrowIso() {
  const d = new Date();
  d.setDate(d.getDate() + 1);
  return localDateIso(d);
}

/* allowNoExpiry：申請人可以申請無期限的機器（老師）時，多一個「改成無期限」的選項 */
function ExtendModal({ resource, allowNoExpiry, closing, loading, onClose, onSubmit }) {
  const { t } = useTranslation("personal");
  const currentExpiry = effectiveExpiryIso(resource);
  const earliest = [tomorrowIso(), localTomorrowIso()].sort().at(-1);
  const minDate = currentExpiry && currentExpiry >= earliest
    ? new Date(new Date(currentExpiry).getTime() + 86400000).toISOString().slice(0, 10)
    : earliest;
  /* 目前到期已超過一年上限時，任何晚於它的日期都已超過上限：留著 max 會讓
     min 晚於 max，欄位反而不能用，所以這種情況不設上限，維持原本的選法 */
  const maxDate = extensionMaxIso();
  const effectiveMax = minDate <= maxDate ? maxDate : undefined;
  const [date, setDate] = useState(minDate);
  const [noExpiry, setNoExpiry] = useState(false);
  const [reason, setReason] = useState("");
  const [reasonInvalid, setReasonInvalid] = useState(false);
  const reasonRef = useRef(null);
  /* 期限來自核准使用時段時截止在當地那天結束，不適用到期日 00:00 UTC 的時刻；
     日期清空時 formatExpiryDate 回 null，也不顯示 */
  const cutoffTitle = isExpiryFromWindow(resource) ? null : formatExpiryDate(date)?.title ?? null;

  function submit(e) {
    e.preventDefault();
    /* 後端以 code point 計長度：表情符號在 UTF-16 算兩個字，不能用 length */
    if (codePointLength(reason.trim()) < 10) {
      setReasonInvalid(true);
      focusInvalidField(reasonRef.current);
      return;
    }
    onSubmit(noExpiry
      ? { requested_no_expiry: true, reason: reason.trim() }
      : { requested_expiry_date: date, reason: reason.trim() });
  }

  return (
    <Modal
      as="form"
      onSubmit={submit}
      closing={closing}
      onClose={onClose}
      busy={loading}
      title={t("LifecycleCard.extendTitle")}
      description={t("LifecycleCard.extendDesc")}
      actions={
        <>
          <button type="button" className={styles.btnSecondary} onClick={onClose} disabled={loading}>
            {t("LifecycleCard.cancel")}
          </button>
          <button type="submit" className={styles.btnPrimary} disabled={loading}>
            {loading ? t("LifecycleCard.submitting") : t("LifecycleCard.submitRequest")}
          </button>
        </>
      }
    >
      {allowNoExpiry && (
        <label className={styles.checkRow}>
          <input type="checkbox" checked={noExpiry} onChange={(e) => setNoExpiry(e.target.checked)} />
          <span>{t("LifecycleCard.requestNoExpiry")}</span>
        </label>
      )}
      {noExpiry ? (
        <span className={styles.fieldHint}>{t("LifecycleCard.requestNoExpiryHint")}</span>
      ) : (
        <div className={styles.field}>
          <label htmlFor="ext-date">{t("LifecycleCard.newExpiryLabel")}</label>
          <input id="ext-date" type="date" min={minDate} max={effectiveMax} value={date} onChange={(e) => setDate(e.target.value)} required />
          <span className={styles.fieldHint}>{t("LifecycleCard.newExpiryHint")}</span>
          {cutoffTitle && <span className={styles.fieldHint}>{cutoffTitle}</span>}
        </div>
      )}
      <div className={`${styles.field} ${reasonInvalid ? styles.fieldInvalid : ""}`}>
        <label htmlFor="ext-reason">{t("LifecycleCard.reasonLabel")}</label>
        <textarea
          id="ext-reason"
          ref={reasonRef}
          rows={4}
          value={reason}
          aria-invalid={reasonInvalid}
          placeholder={t("LifecycleCard.reasonPlaceholder")}
          onChange={(e) => { setReason(e.target.value); setReasonInvalid(false); }}
        />
        <span className={styles.fieldHint}>{t("LifecycleCard.reasonHint")}</span>
      </div>
    </Modal>
  );
}

/* 管理員直接調整：不用填原因、不受「只能往後延、最多一年」限制，儲存就生效。
   打開時照機器現在的狀態帶入（無期限就勾著、有到期日就帶那天），沒改任何東西不能存：
   不然在無期限的機器上直接按儲存，會被預設的明天改成明天到期 */
function AdjustExpiryModal({ resource, closing, loading, onClose, onSubmit }) {
  const { t } = useTranslation("personal");
  const currentExpiry = effectiveExpiryIso(resource);
  const minDate = localTomorrowIso();
  /* 已經到期或今天到期的機器，原本那天比下限早：照樣顯示原值，要改才得挑明天以後 */
  const [date, setDate] = useState(currentExpiry ?? minDate);
  const [noExpiry, setNoExpiry] = useState(!currentExpiry);
  const dirty = noExpiry ? Boolean(currentExpiry) : date !== currentExpiry;
  /* 期限來自核准使用時段時截止在當地那天結束，不適用到期日 00:00 UTC 的時刻；
     日期清空時 formatExpiryDate 回 null，也不顯示 */
  const cutoffTitle = isExpiryFromWindow(resource) ? null : formatExpiryDate(date)?.title ?? null;

  function submit(e) {
    e.preventDefault();
    if (!dirty) return;
    onSubmit({ expiry_date: noExpiry ? null : date });
  }

  return (
    <Modal
      as="form"
      onSubmit={submit}
      closing={closing}
      onClose={onClose}
      busy={loading}
      title={t("LifecycleCard.adjustExpiry")}
      description={t("LifecycleCard.adjustDesc")}
      actions={
        <>
          <button type="button" className={styles.btnSecondary} onClick={onClose} disabled={loading}>
            {t("LifecycleCard.cancel")}
          </button>
          <button type="submit" className={styles.btnPrimary} disabled={loading || !dirty}>
            {loading ? t("LifecycleCard.saving") : t("LifecycleCard.save")}
          </button>
        </>
      }
    >
      <label className={styles.checkRow}>
        <input type="checkbox" checked={noExpiry} onChange={(e) => setNoExpiry(e.target.checked)} />
        <span>{t("LifecycleCard.adjustNoExpiry")}</span>
      </label>
      {noExpiry ? (
        <span className={styles.fieldHint}>{t("LifecycleCard.adjustNoExpiryHint")}</span>
      ) : (
        <div className={styles.field}>
          <label htmlFor="adj-date">{t("LifecycleCard.expiryLabel")}</label>
          <input id="adj-date" type="date" min={minDate} value={date} onChange={(e) => setDate(e.target.value)} required />
          <span className={styles.fieldHint}>{t("LifecycleCard.adjustDateHint")}</span>
          {cutoffTitle && <span className={styles.fieldHint}>{cutoffTitle}</span>}
        </div>
      )}
    </Modal>
  );
}

export default function LifecycleCard({ vmid, resource, canManage, onChanged }) {
  const { t, i18n } = useTranslation("personal");
  const toast = useToast();
  const confirm = useConfirm();
  const { user } = useAuth();
  const isAdmin = isAdminUser(user);
  const lang = i18n.language || "zh-TW";
  const [showExtend, setShowExtend] = useState(false);
  const [showAdjust, setShowAdjust] = useState(false);
  const [busy, setBusy] = useState(false);
  const presence = useDialogPresence(showExtend);
  const adjustPresence = useDialogPresence(showAdjust);

  /* 這台還在審核中的延期申請；申請進度載入失敗不影響卡片本身 */
  const requestCache = useSpecChangeRequestCacheUpdater();
  const myRequests = useMySpecChangeRequestsQuery().data;
  const openRequest = (myRequests ?? []).find(
    (r) => r.vmid === vmid && r.change_type === "expiry" && r.status === "pending",
  ) ?? null;
  /* 待審的延期申請有了結果（核准、拒絕或撤回）就重抓機器資料：申請清單每 30 秒背景刷新，機器資料不會，
     核准後提示消失、申請鈕亮起，到期日卻還是舊的。核准是立即生效，到期日要跟著換 */
  const openRequestId = openRequest?.id ?? null;
  const waitingRequestRef = useRef(openRequestId);
  useEffect(() => {
    if (waitingRequestRef.current !== null && openRequestId !== waitingRequestRef.current) onChanged?.();
    waitingRequestRef.current = openRequestId;
  }, [openRequestId, onChanged]);

  /* request 是 { requested_expiry_date, reason } 或 { requested_no_expiry: true, reason }。
     選的日期是申請人當地的那一天，帶著瀏覽器時區送出，後端才不會以 UTC 計 */
  async function handleSubmit(request) {
    setBusy(true);
    try {
      await SpecChangeRequestsService.create({
        vmid, change_type: "expiry", ...request, timezone: browserTimeZone(),
      });
      setShowExtend(false);
      toast.success(t(request.requested_no_expiry
        ? "LifecycleCard.noExpiryRequestSubmitted"
        : "LifecycleCard.requestSubmitted"));
      /* 新申請要出現在卡片上：重抓「我的申請」（期間 busy 擋住重複送出） */
      await requestCache.invalidate();
    } catch (err) {
      toast.error(err?.message ?? t("LifecycleCard.submitFailed"));
    } finally {
      setBusy(false);
    }
  }

  /* 管理員直接調整：不產生申請單；這台機器還在審的延期申請後端會一併結案，所以申請清單也重抓。
     選的日期是管理員當地的那一天，帶著時區送出，後端存成當地那天的最後一刻 */
  async function handleAdjust({ expiry_date }) {
    setBusy(true);
    try {
      await ResourcesService.updateExpiryDirect(vmid, { expiry_date, timezone: browserTimeZone() });
      setShowAdjust(false);
      toast.success(t(expiry_date ? "LifecycleCard.expiryUpdated" : "LifecycleCard.expiryRemoved"));
      onChanged?.();
      await requestCache.invalidate();
    } catch (err) {
      toast.error(err?.message ?? t("LifecycleCard.adjustFailed"));
    } finally {
      setBusy(false);
    }
  }

  async function handleCancel() {
    if (!openRequest) return;
    /* 撤回後申請就沒了，要重新填寫才能再送一次：先確認 */
    const ok = await confirm({
      title: t("LifecycleCard.cancelConfirmTitle"),
      message: t("LifecycleCard.cancelConfirmMessage"),
      confirmText: t("LifecycleCard.cancelRequest"),
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      /* 回來的是撤回後的申請（已結案）：就地換掉，提示列隨即消失 */
      const cancelled = await SpecChangeRequestsService.cancel(openRequest.id);
      if (cancelled?.id != null) await requestCache.update(cancelled);
      else await requestCache.invalidate();
      toast.success(t("LifecycleCard.requestCancelled"));
      onChanged?.();
    } catch (err) {
      toast.error(err?.message ?? t("LifecycleCard.cancelFailed"));
    } finally {
      setBusy(false);
    }
  }

  /* 到期日與核准使用時段取較早者；兩者都沒有＝無期限，沒有東西可延長 */
  const currentExpiry = effectiveExpiryIso(resource);
  const expiryFromWindow = isExpiryFromWindow(resource);
  /* 課堂機器的期限跟著班級、快速練習機器的使用時間固定，都不個別調整 */
  const lifetimeAdjustable = canManage
    && resource?.can_extend !== false
    && resource?.allocation_scope !== "teaching_class";
  /* 管理員直接改，不用送申請給自己審；無期限的機器也可以補上到期日 */
  const canAdjust = isAdmin && lifetimeAdjustable;
  const canExtend = !isAdmin && lifetimeAdjustable && Boolean(currentExpiry);
  /* 閒置偵測只對開著的機器有意義；關機後留下的舊時間點會和「自動關機：無」互相矛盾 */
  const showIdle = resource?.status === "running";
  const idleHours = resource?.idle_since
    ? Math.max(0, Math.floor((Date.now() - new Date(resource.idle_since).getTime()) / 3_600_000))
    : null;
  /* 預定刪除是未來的時間＝從資源回收桶還原時給的寬限，還沒排進刪除佇列，這之前延期就留得住；
     排進佇列時記的是當下，看到時已經是過去 */
  const deletionUpcoming = Boolean(resource?.scheduled_deletion_at)
    && new Date(resource.scheduled_deletion_at).getTime() > Date.now();
  /* 每一格都是空值（無期限、無自動關機、無預定刪除、也不顯示閒置）時，四格「無」改成一句話 */
  const nothingScheduled = !currentExpiry
    && !resource?.auto_stop_at
    && !resource?.scheduled_deletion_at
    && !showIdle;
  const reasonKey = resource?.auto_stop_reason ? AUTO_STOP_REASON_KEYS[resource.auto_stop_reason] : null;

  return (
    <div className={styles.card}>
      <div className={styles.cardHeader}>
        <div>
          <h2 className={styles.cardTitle}>
            <MIcon name="schedule" size={18} />
            {t("LifecycleCard.title")}
          </h2>
        </div>
        {canExtend && (
          <div className={styles.headerActions}>
            <button
              type="button"
              className={styles.btnPrimary}
              disabled={Boolean(openRequest) || busy}
              title={openRequest ? t("LifecycleCard.requestPendingHint") : ""}
              onClick={() => setShowExtend(true)}
            >
              <MIcon name="more_time" size={16} />
              {t("LifecycleCard.requestExtension")}
            </button>
          </div>
        )}
        {canAdjust && (
          <div className={styles.headerActions}>
            <button
              type="button"
              className={styles.btnPrimary}
              disabled={busy}
              onClick={() => setShowAdjust(true)}
            >
              <MIcon name="edit_calendar" size={16} />
              {t("LifecycleCard.adjustExpiry")}
            </button>
          </div>
        )}
      </div>
      <div className={styles.cardBody}>
        {openRequest && (
          <div className={styles.noteBox}>
            <span className={styles.noteBoxTitle}>
              <MIcon name="hourglass_top" size={14} />
              {t("LifecycleCard.pendingTitle")}
            </span>
            <span className={styles.noteBoxLine}>
              {openRequest.requested_no_expiry
                ? t("LifecycleCard.pendingLineNoExpiry", {
                  from: openRequest.current_expiry_date ?? t("LifecycleCard.unlimited"),
                })
                : t("LifecycleCard.pendingLine", {
                  from: openRequest.current_expiry_date ?? t("LifecycleCard.unlimited"),
                  to: openRequest.requested_expiry_date,
                })}
            </span>
            <div className={styles.noteActions}>
              <button type="button" className={styles.btnDangerOutline} disabled={busy} onClick={handleCancel}>
                {t("LifecycleCard.cancelRequest")}
              </button>
            </div>
          </div>
        )}

        {nothingScheduled ? (
          <p className={styles.summaryLine}>{t("LifecycleCard.nothingScheduled")}</p>
        ) : (
        <div className={styles.factGrid}>
          <div className={styles.fact}>
            <span className={styles.factLabel}>{t("LifecycleCard.expiryLabel")}</span>
            <span className={styles.factValue}>
              {formatDate(currentExpiry, lang) ?? t("LifecycleCard.unlimited")}
            </span>
            {currentExpiry && (
              <span className={styles.mutedText}>
                {t(expiryFromWindow ? "LifecycleCard.windowExpiryHint" : "LifecycleCard.expiryHint")}
              </span>
            )}
          </div>
          <div className={styles.fact}>
            <span className={styles.factLabel}>{t("LifecycleCard.autoStopLabel")}</span>
            <span className={styles.factValue}>
              {formatDateTime(resource?.auto_stop_at, lang) ?? t("LifecycleCard.none")}
            </span>
            {reasonKey && <span className={styles.mutedText}>{t(reasonKey)}</span>}
          </div>
          {showIdle && (
            <div className={styles.fact}>
              <span className={styles.factLabel}>{t("LifecycleCard.idleLabel")}</span>
              <span className={styles.factValue}>
                {idleHours == null
                  ? t("LifecycleCard.notIdle")
                  : idleHours >= 24
                    ? t("LifecycleCard.idleForDays", { count: Math.floor(idleHours / 24) })
                    : idleHours >= 1
                      ? t("LifecycleCard.idleForHours", { count: idleHours })
                      : t("LifecycleCard.idleUnderHour")}
              </span>
              {idleHours != null && (
                <span className={styles.mutedText}>
                  {t("LifecycleCard.idleHint", { since: formatDateTime(resource.idle_since, lang) })}
                </span>
              )}
            </div>
          )}
          <div className={styles.fact}>
            <span className={styles.factLabel}>{t("LifecycleCard.deletionLabel")}</span>
            <span className={styles.factValue}>
              {formatDateTime(resource?.scheduled_deletion_at, lang) ?? t("LifecycleCard.none")}
            </span>
            {resource?.scheduled_deletion_at && (
              <span className={styles.mutedText}>
                {t(deletionUpcoming ? "LifecycleCard.deletionUpcomingHint" : "LifecycleCard.deletionHint")}
              </span>
            )}
          </div>
        </div>
        )}
      </div>

      {presence.open && (
        <ExtendModal
          resource={resource ?? {}}
          allowNoExpiry={canTeachUser(user)}
          closing={presence.closing}
          loading={busy}
          onClose={() => setShowExtend(false)}
          onSubmit={handleSubmit}
        />
      )}
      {adjustPresence.open && (
        <AdjustExpiryModal
          resource={resource ?? {}}
          closing={adjustPresence.closing}
          loading={busy}
          onClose={() => setShowAdjust(false)}
          onSubmit={handleAdjust}
        />
      )}
    </div>
  );
}
