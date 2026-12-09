import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./QuotasSection.module.scss";
import MIcon from "../../../components/MIcon";
import LoadingState from "../../../components/LoadingState/LoadingState";
import EmptyState from "../../../components/EmptyState/EmptyState";
import { QuotasService } from "../../../services/quotas";
import { useAiModelLimitsQuery, useQuotaCacheUpdater } from "../../../queries/quotas";
import { useToast } from "../../../hooks/useToast";
import { useLoadFailureMessage } from "../../../hooks/useQueryLoadState";

/**
 * AI 模型每人上限（資源政策頁，配額區塊下方）。
 * 清單以 LiteLLM 的模型為主合併後台設定；API 回的是生效值（沒設定的模型已由後端給 20）。
 * 整批儲存（PUT 整批取代）：每一列都送，空白送 null = 不限；0 = 下線（停止接受新請求，已在排隊或處理中的會跑完）。
 * 數字 N 是每人每分鐘次數，後端換算成每次扣 20 ÷ N 點，帳號每分鐘點數用完就擋。
 * 容量：上線模型為 null 表示不限速（models.json 的 litellm.rpm: false）。
 */

const EMPTY = Object.freeze([]);
/* 手動新增的模型預填的每人每分鐘次數，與後端沒設定時的預設（quota_policy.AI_MODEL_DEFAULT_USER_RPM）相同 */
const DEFAULT_USER_RPM = 20;

function toForm(rows) {
  return rows.map((row) => ({
    model: row.model,
    capacity_rpm: row.capacity_rpm ?? null,
    online: row.online,
    user_rpm: row.user_rpm == null ? "" : String(row.user_rpm),
  }));
}

/** 送出的 body：每一列都送（沒送的列會被刪掉、回到預設 20），空白 = null（不限）；模型名稱不分大小寫 */
export function buildModelLimitsBody(form) {
  return form.map((row) => {
    const value = String(row.user_rpm).trim();
    return { model: row.model, user_rpm: value === "" ? null : Number(value) };
  });
}

function formKey(form) {
  return form.map((row) => `${row.model}=${row.user_rpm}`).join("|");
}

/* 狀態欄：標記之後，還沒存的新模型再接移除鈕 */
function StatusCell({ row, isNew, onRemove }) {
  const { t } = useTranslation("system");
  return (
    <span className={styles.statusCell}>
      {String(row.user_rpm).trim() === "0" && (
        <span className={`${styles.statusTag} ${styles.statusTagDanger}`}>
          {t("QuotasTab.aiModelOffline")}
        </span>
      )}
      {!row.online && (
        <span className={styles.statusTag} title={t("QuotasTab.aiModelNotServedHint")}>
          {t("QuotasTab.aiModelNotServed")}
        </span>
      )}
      {isNew && (
        <button
          type="button"
          className={styles.btnIcon}
          aria-label={t("QuotasTab.aiModelRemoveNewAria", { model: row.model })}
          title={t("QuotasTab.aiModelRemoveNew")}
          onClick={onRemove}
        >
          <MIcon name="close" size={16} />
        </button>
      )}
    </span>
  );
}

/* onDirtyChange：有未儲存的修改時回報給資源政策頁，由頁面統一攔跳離（一頁一個守衛） */
export default function AiModelLimitsSection({ onDirtyChange }) {
  const { t } = useTranslation("system");
  const toast = useToast();
  const query = useAiModelLimitsQuery();
  const cache = useQuotaCacheUpdater();
  const rows = query.data ?? null;
  const loadFailedMessage = useLoadFailureMessage(query, t("Error.generic", { ns: "common" }));
  useEffect(() => {
    if (loadFailedMessage) toast.error(loadFailedMessage);
  }, [loadFailedMessage, toast]);

  /* 其他區塊存檔會讓配額查詢整批重抓：資料真的變了才重設表單，未儲存的輸入不被洗掉 */
  const baseline = useMemo(() => toForm(rows ?? EMPTY), [rows]);
  const baselineKey = formKey(baseline);
  const [form, setForm] = useState(baseline);
  const [newModel, setNewModel] = useState("");
  const [saving, setSaving] = useState(false);
  useEffect(() => setForm(baseline), [baselineKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const dirty = formKey(form) !== baselineKey;
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);

  /* 還沒存的新模型（預填 20，空白跟其他列一樣＝不限）可以單獨移除 */
  const savedModels = useMemo(() => new Set(baseline.map((row) => row.model)), [baseline]);
  const isNewRow = (row) => !savedModels.has(row.model);

  /* 加入後游標直接到新列的上限欄 */
  const newModelInput = useRef(null);
  const limitInputs = useRef(new Map());
  const focusModelRef = useRef(null);
  useEffect(() => {
    const model = focusModelRef.current;
    if (model == null) return;
    focusModelRef.current = null;
    limitInputs.current.get(model)?.focus();
  }, [form]);

  const trimmedNew = newModel.trim();
  const newModelValid =
    trimmedNew !== "" &&
    !/\s/.test(trimmedNew) &&
    !form.some((row) => row.model.toLowerCase() === trimmedNew.toLowerCase());

  const setLimit = (model, value) =>
    setForm((prev) => prev.map((row) => (row.model === model ? { ...row, user_rpm: value } : row)));

  const addModel = () => {
    if (!newModelValid) return;
    setForm((prev) => [
      ...prev,
      { model: trimmedNew, capacity_rpm: null, online: false, user_rpm: String(DEFAULT_USER_RPM) },
    ]);
    focusModelRef.current = trimmedNew;
    setNewModel("");
  };

  const removeNewRow = (model) => {
    setForm((prev) => prev.filter((row) => row.model !== model));
    /* 移掉的那列帶著焦點：交回新增欄，鍵盤使用者不會掉到頁首 */
    newModelInput.current?.focus();
  };

  const handleSave = async () => {
    setSaving(true);
    try {
      cache.setAiModelLimits(await QuotasService.updateAiModelLimits(buildModelLimitsBody(form)));
      toast.success(t("QuotasTab.toastAiModelLimitsUpdated"));
    } catch (e) {
      /* 422 等錯誤：顯示訊息，輸入保留 */
      toast.error(e?.message ?? t("QuotasTab.toastUpdateFailed"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className={styles.card} data-guide="governance-ai-model-limits">
      <header className={styles.cardHeader}>
        <div className={styles.cardHeading}>
          <span className={styles.cardTitle}>{t("QuotasTab.aiModelLimitsTitle")}</span>
          <p className={styles.cardSubtitle}>{t("QuotasTab.aiModelLimitsDesc")}</p>
        </div>
      </header>

      <div className={styles.cardBody}>
        {rows === null ? (
          query.isError ? null : <LoadingState />
        ) : form.length === 0 ? (
          <EmptyState icon="smart_toy" title={t("QuotasTab.aiModelLimitsEmpty")} />
        ) : (
          <div className={styles.tableScroll}>
            <table className={styles.table}>
              <thead>
                <tr>
                  <th className={styles.colTarget}>{t("QuotasTab.colAiModel")}</th>
                  <th className={styles.num} title={t("QuotasTab.colAiCapacityHint")}>
                    {t("QuotasTab.colAiCapacity")}
                  </th>
                  <th className={styles.num}>{t("QuotasTab.colAiUserRpm")}</th>
                  <th>{t("QuotasTab.colAiStatus")}</th>
                </tr>
              </thead>
              <tbody>
                {form.map((row) => {
                  const isNew = isNewRow(row);
                  return (
                    <tr key={row.model} data-model={row.model}>
                      <td className={styles.colTarget}>{row.model}</td>
                      <td className={styles.num}>
                        {row.capacity_rpm ?? (row.online ? t("QuotasTab.aiCapacityUnlimited") : "—")}
                      </td>
                      <td className={styles.num}>
                        <div className={styles.field}>
                          <input
                            ref={(el) => {
                              if (el) limitInputs.current.set(row.model, el);
                              else limitInputs.current.delete(row.model);
                            }}
                            type="number"
                            min={0}
                            max={1000}
                            aria-label={t("QuotasTab.aiUserRpmAria", { model: row.model })}
                            placeholder={t("QuotasTab.aiUserRpmUnlimited")}
                            value={row.user_rpm}
                            onChange={(e) => setLimit(row.model, e.target.value)}
                          />
                        </div>
                      </td>
                      <td>
                        <StatusCell
                          row={row}
                          isNew={isNew}
                          onRemove={() => removeNewRow(row.model)}
                        />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        <p className={styles.hint}>{t("QuotasTab.aiModelLimitsHint")}</p>

        {/* 「加入」緊貼在輸入框右邊、同一列（放進兩欄格線時會被分到另一欄、撐成整列高）；
            不套兩欄格線：開著 AI 助手時卡片窄，半欄只剩 160px，改成限最大寬、窄時撐滿 */}
        {rows !== null && (
          <div className={`${styles.field} ${styles.addModelField}`}>
            <label htmlFor="ai-model-new">{t("QuotasTab.aiModelAddLabel")}</label>
            <div className={styles.inputWithAction}>
              <input
                ref={newModelInput}
                id="ai-model-new"
                value={newModel}
                maxLength={100}
                placeholder={t("QuotasTab.aiModelAddPlaceholder")}
                onChange={(e) => setNewModel(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    addModel();
                  }
                }}
              />
              <button
                type="button"
                className={styles.btnSecondary}
                disabled={!newModelValid}
                onClick={addModel}
              >
                <MIcon name="add" size={16} />
                {t("QuotasTab.aiModelAdd")}
              </button>
            </div>
          </div>
        )}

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
    </section>
  );
}
