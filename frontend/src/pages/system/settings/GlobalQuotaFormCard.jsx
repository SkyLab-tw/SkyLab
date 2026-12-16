import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./QuotasSection.module.scss";
import ErrorState from "../../../components/ErrorState/ErrorState";
import LoadingState from "../../../components/LoadingState/LoadingState";
import { QuotasService } from "../../../services/quotas";
import { useGlobalQuotaQuery, useQuotaCacheUpdater } from "../../../queries/quotas";
import { useToast } from "../../../hooks/useToast";
import { useLoadError } from "../../../hooks/useQueryLoadState";
import { formatDateTime } from "../../../utils/formatDate";
import { changedFields, normNumbers, pickNumbers } from "./quotaForm";

/**
 * 全域預設設定的一張卡（資源政策頁）：「配額」區塊的資源上限卡與「AI API」區塊的帳號額度卡共用。
 * 兩張讀同一份全域設定（/quotas/global）、各自儲存，只送出自己欄位裡改過的值。
 * 一張存檔後全域設定換新，另一張只有自己欄位的數值真的變了才重設表單，未儲存的輸入不會被洗掉。
 *
 * 還沒載到時卡片裡顯示載入中；從沒載到就失敗時顯示錯誤＋重試。
 * 已有資料時背景重抓失敗的提示由 QuotasSection 統一發一次，這裡不重複。
 *
 * keys          這張卡負責的欄位（模組層級常數）
 * renderFields  (form, setField) => 欄位；setField(key, value)
 * savedToast    儲存成功的提示
 * guideProps    頁面導覽的錨點，寫成 {{ "data-guide": "…" }}（pageGuides 測試照字面找錨點，不能只傳名稱）
 * showUpdatedAt 標題列右邊顯示全域設定的最後更新時間（兩張共用同一個時間，只給一張顯示）
 */
export default function GlobalQuotaFormCard({ keys, title, desc, guideProps, savedToast, showUpdatedAt = false, onDirtyChange, renderFields }) {
  const { t } = useTranslation("system");
  const globalQuery = useGlobalQuotaQuery();
  const { error: loadError, retry } = useLoadError(globalQuery);
  const config = globalQuery.data ?? null;

  return (
    <section className={styles.card} {...guideProps}>
      <header className={styles.cardHeader}>
        <div className={styles.cardHeading}>
          <span className={styles.cardTitle}>{title}</span>
          <p className={styles.cardSubtitle}>{desc}</p>
        </div>
        {showUpdatedAt && config?.updated_at && (
          <span className={styles.updatedAt}>
            {t("QuotasTab.lastUpdated")} {formatDateTime(config.updated_at)}
          </span>
        )}
      </header>

      {config ? (
        <GlobalQuotaForm
          config={config}
          keys={keys}
          savedToast={savedToast}
          onDirtyChange={onDirtyChange}
          renderFields={renderFields}
        />
      ) : (
        <div className={styles.cardBody}>
          {loadError ? <ErrorState onRetry={() => retry()} /> : <LoadingState />}
        </div>
      )}
    </section>
  );
}

function GlobalQuotaForm({ config, keys, savedToast, onDirtyChange, renderFields }) {
  const { t } = useTranslation("system");
  const toast = useToast();
  const quotaCache = useQuotaCacheUpdater();
  /* 刪改個人覆寫或另一張卡存檔後會重抓全域設定（每次都是新物件）：
     只有這張卡的欄位數值真的變了才重設表單，否則還沒儲存的修改會被默默洗掉 */
  const baselineKey = keys.map((key) => Number(config?.[key] ?? 0)).join(",");
  const baseline = useMemo(() => pickNumbers(config, keys), [baselineKey]); // eslint-disable-line react-hooks/exhaustive-deps
  const [form, setForm] = useState(baseline);
  const [saving, setSaving] = useState(false);

  useEffect(() => setForm(baseline), [baseline]);

  const patch = changedFields(normNumbers(form, baseline, keys), baseline, keys);
  const dirty = Object.keys(patch).length > 0;
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);

  const setField = (key, value) => setForm((prev) => ({ ...prev, [key]: value }));

  const handleSave = async () => {
    setSaving(true);
    try {
      quotaCache.setGlobal(await QuotasService.updateGlobal(patch));
      toast.success(savedToast);
    } catch (e) {
      toast.error(e?.message ?? t("QuotasTab.toastUpdateFailed"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className={styles.cardBody}>
      {renderFields(form, setField)}

      <div className={styles.cardActions}>
        {dirty && (
          <button
            type="button"
            className={styles.btnSecondary}
            disabled={saving}
            onClick={() => setForm(baseline)}
          >
            {t("QuotasTab.restore")}
          </button>
        )}
        <button
          type="button"
          className={styles.btnPrimary}
          disabled={!dirty || saving}
          onClick={handleSave}
        >
          {saving ? t("QuotasTab.saving") : t("QuotasTab.save")}
        </button>
      </div>
    </div>
  );
}
