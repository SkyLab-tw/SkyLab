/**
 * GpuCard — 資源詳情「規格」分頁的顯卡卡片（只有 VM 才掛，見 SpecificationsTab）。
 *
 * 一般使用者：換成另一張、拿掉、或從沒有到有一張顯卡，寫原因送審（change_type: "gpu"）；
 *   目前掛了兩張以上時只列出來，多張由管理員管理。
 * 管理員：目前每張一列可以移除，下面選一張新增；確認後直接套用（PUT /resources/{vmid}/gpus，
 *   送出調整後完整的清單），之後的進度由規格分頁的申請輪詢接手。
 *
 * props
 *   vmid         這台機器
 *   isAdmin      管理員直接調整；否則走申請
 *   openRequest  這台機器進行中的申請（任何類型）；有的話整張表單鎖住，後端也擋重複送單
 *   requestStateUnknown 申請清單還沒載好或讀失敗時鎖住表單，fail closed
 *   onChanged    送出申請或開始直接調整之後呼叫（規格分頁用它重抓詳情）
 */
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useQueryClient } from "@tanstack/react-query";
import styles from "./ResourceDetailPage.module.scss";
import sl from "./SpecificationsTab.module.scss";
import gc from "./GpuCard.module.scss";
import MIcon from "../../../../components/MIcon";
import GpuPicker from "../../../../components/GpuPicker/GpuPicker";
import LoadingState from "../../../../components/LoadingState/LoadingState";
import ErrorState from "../../../../components/ErrorState/ErrorState";
import { useConfirm } from "../../../../components/ConfirmDialog/ConfirmProvider";
import { useToast } from "../../../../hooks/useToast";
import { useQueryView } from "../../../../hooks/useQueryLoadState";
import { isGpuUnavailable, isMdevGpu } from "../../../../utils/gpuStatus";
import { codePointLength } from "../../../../utils/passwordChars";
import { ResourcesService } from "../../../../services/resources";
import { SpecChangeRequestsService, gpuListLabel } from "../../../../services/specChangeRequests";
import {
  resourceDetailKeys,
  useResourceGpuOptionsQuery,
  useResourceGpusQuery,
} from "../../../../queries/resourceDetail";
import { useSpecChangeRequestCacheUpdater } from "../../../../queries/specChangeRequests";

const EMPTY = Object.freeze([]);
/* 申請原因的最少字數（去掉頭尾空白），同 CPU／記憶體表單與後端 SpecChangeRequestCreate */
const REASON_MIN = 10;
/* PVE 的 hostpci slot 有 16 個；管理員直接新增時也要在前端擋住。 */
const MAX_GPUS_PER_MACHINE = 16;
/* GpuPicker 的顯卡下拉是 spec-gpu-gpu、規格下拉是 spec-gpu-profile；
   它把不能選的原因放在 spec-gpu-reason，所以申請原因欄另取名字 */
const PICKER_ID = "spec-gpu";
const REASON_ID = "spec-gpu-request-reason";
const REASON_HINT_ID = "spec-gpu-request-reason-hint";
/* 後端 VmGpusPublic.locked_reason 目前會給的原因（lxc 不畫卡片）；其他值或沒給時用通用的說明 */
const LOCK_REASONS = new Set(["fixed_spec", "template", "not_registered"]);

/** 「型號 · 規格名稱」，同申請單上後端組好的 label；型號是空的用 mapping id */
function gpuLabel(model, mappingId, profileName) {
  const name = model || mappingId;
  return profileName ? `${name} · ${profileName}` : name;
}

/** 目前掛著的一張（VmGpuPublic）的顯示名稱 */
const mountedLabel = (gpu) => gpuLabel(gpu.model, gpu.mapping_id, gpu.profile_name);

/** 送給後端的一張：只留 mapping_id 與 mdev_profile（沒有規格是 null） */
const toSelection = (gpu) => ({ mapping_id: gpu.mapping_id, mdev_profile: gpu.mdev_profile || null });

export default function GpuCard({ vmid, isAdmin, openRequest, requestStateUnknown = false, onChanged }) {
  const { t } = useTranslation("personal");
  const toast = useToast();
  const confirm = useConfirm();
  const queryClient = useQueryClient();
  const requestCache = useSpecChangeRequestCacheUpdater();

  const gpusQuery = useResourceGpusQuery(vmid);
  const gpusView = useQueryView(gpusQuery);
  const info = gpusQuery.data;
  const current = info?.data ?? EMPTY;
  /* 一般使用者只能換一張；兩張以上由管理員管理，不給表單 */
  const userMulti = !isAdmin && current.length >= 2;
  const showForm = info?.adjustable === true && !userMulti;
  /* 選項要問 PVE 算名額與搬移：顯卡清單回來、確定可以調整才查（課堂機器等不能調整的不查） */
  const optionsQuery = useResourceGpuOptionsQuery(vmid, isAdmin ? "add" : "replace", { enabled: showForm });
  const optionsView = useQueryView(optionsQuery);
  const options = optionsQuery.data?.data ?? EMPTY;

  const [selection, setSelection] = useState(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  if (info?.locked_reason === "lxc") return null;

  const locked = Boolean(openRequest) || requestStateUnknown;
  const choosingNone = selection?.mapping_id === "";
  const selected = selection?.mapping_id ? options.find((o) => o.mapping_id === selection.mapping_id) : undefined;
  /* vGPU 卡要選到一個現在建得出來的規格：還沒補上、沒有可建的規格，或選項重抓後
     原本選的規格變成建不出來，都還不能送 */
  const profileOk = selected
    ? (!isGpuUnavailable(selected) && (!isMdevGpu(selected) || (selected.profiles ?? []).some((p) => p.mdev_type === selection.mdev_profile && p.creatable)))
    : false;
  const selectionReady = choosingNone
    ? !isAdmin && current.length > 0
    : Boolean(selected) && selected.selectable !== false && profileOk;
  /* 選的就是目前掛的那一張（同一個 mapping 與規格）：後端會以「沒有變更」拒絕，按鈕下方說明原因 */
  const sameAsCurrent = !isAdmin && !choosingNone && current.length === 1
    && current[0].mapping_id === selection?.mapping_id
    && (current[0].mdev_profile || null) === (selection?.mdev_profile || null);
  const reasonOk = codePointLength(reason.trim()) >= REASON_MIN;
  const canSubmit = !locked && !busy && selectionReady && !sameAsCurrent && reasonOk;
  const atGpuLimit = isAdmin && current.length >= MAX_GPUS_PER_MACHINE;
  const canAdd = !locked && !busy && selectionReady && !choosingNone && !atGpuLimit;
  const moveTo = selected?.needs_move ? selected.target_node : null;
  /* 選項讀好了、清單是空的，機器也沒掛顯卡：沒有東西可以申請或新增。
     機器掛著顯卡時照樣給表單（使用者可以申請拿掉、管理員可以移除） */
  const noneAvailable = showForm && !optionsView.error && !optionsView.loading
    && options.length === 0 && current.length === 0;

  /* 重抓規格調整申請：新申請出現在通知列並鎖住表單（先等它回來，期間 busy 擋住重複送出） */
  const refreshRequests = () => Promise.all([requestCache.invalidate(), requestCache.invalidateEveryone()]);
  /* 這台的顯卡清單與可選的顯卡（清單不輪詢：直接調整之後、失敗之後都要自己重抓） */
  const refreshGpus = () => Promise.all([
    queryClient.invalidateQueries({ queryKey: resourceDetailKeys.gpus(vmid) }),
    queryClient.invalidateQueries({ queryKey: resourceDetailKeys.gpuOptions(vmid) }),
  ]);
  /* 管理員直接調整之後顯卡清單與可選的顯卡也重抓；送出待審核的申請不會改變這兩份，不重抓 */
  const refreshAfterDirect = () => Promise.all([refreshGpus(), refreshRequests()]);

  const handleSubmit = async () => {
    if (!canSubmit) return;
    setBusy(true);
    try {
      await SpecChangeRequestsService.create({
        vmid,
        change_type: "gpu",
        reason,
        requested_gpus: choosingNone ? [] : [{ mapping_id: selection.mapping_id, mdev_profile: selection.mdev_profile ?? null }],
      });
      toast.success(t("GpuCard.submitted"));
      setReason("");
      setSelection(null);
      await Promise.all([refreshGpus(), refreshRequests()]);
      onChanged?.();
    } catch (e) {
      toast.error(e?.message ?? t("SpecificationsTab.submitFailed"));
      await Promise.all([refreshGpus(), refreshRequests()]);
    } finally {
      setBusy(false);
    }
  };

  /** 管理員直接調整：先確認（會關機；要搬移時說搬到哪），再送出調整後完整的清單。
      expected 是畫面上的那份清單，後端和 PVE 現況不同就拒絕（409）；
      失敗時不管什麼原因都重抓這台的顯卡與申請清單（拒絕的原因可能是別人剛建了
      一張申請），讓卡片、通知列與鎖定換成最新的 */
  const applyDirect = async ({ gpus, title, confirmText, danger, node }) => {
    const ok = await confirm({
      title,
      confirmText,
      danger,
      message: (
        <>
          <span className={gc.confirmLine}>{t("GpuCard.confirmPowerCycle")}</span>
          {node && <span className={gc.confirmLine}>{t("GpuCard.confirmMove", { node })}</span>}
        </>
      ),
    });
    if (!ok) return;
    setBusy(true);
    try {
      await ResourcesService.setGpus(vmid, gpus, current.map(toSelection));
      toast.success(t("GpuCard.directStarted"));
      setSelection(null);
      await refreshAfterDirect();
      onChanged?.();
    } catch (e) {
      toast.error(e?.message ?? t("SpecificationsTab.updateFailed"));
      await refreshAfterDirect();
    } finally {
      setBusy(false);
    }
  };

  const handleAdd = () => {
    if (!canAdd) return;
    const profileName = selected.profiles?.find((p) => p.mdev_type === selection.mdev_profile)?.name
      || selection.mdev_profile;
    applyDirect({
      gpus: [...current.map(toSelection), { mapping_id: selection.mapping_id, mdev_profile: selection.mdev_profile ?? null }],
      title: t("GpuCard.confirmAddTitle", { name: gpuLabel(selected.model, selected.mapping_id, profileName) }),
      confirmText: t("GpuCard.add"),
      danger: false,
      node: moveTo,
    });
  };

  /* 依列的位置拿掉：同一個 mapping 可能掛了兩張，用 mapping_id 過濾會一起拿掉 */
  const handleRemove = (index) => {
    applyDirect({
      gpus: current.filter((_, i) => i !== index).map(toSelection),
      title: t("GpuCard.confirmRemoveTitle", { name: mountedLabel(current[index]) }),
      confirmText: t("GpuCard.remove"),
      danger: true,
      node: null,
    });
  };

  const currentLine = (
    <p className={gc.current}>
      {current.length
        ? t("GpuCard.current", { list: gpuListLabel(current.map((gpu) => ({ label: mountedLabel(gpu), mapping_id: gpu.mapping_id })), t) })
        : t("GpuCard.currentNone")}
    </p>
  );

  /* 管理員可以調整時每張一列、各有「移除」 */
  const currentRows = current.length ? (
    <ul className={`${styles.keyList} ${gc.gpuList}`}>
      {current.map((gpu, index) => (
        <li key={gpu.slot ?? index} className={styles.keyItem}>
          <MIcon name="memory" size={16} />
          <span id={`${PICKER_ID}-slot-${index}`} className={gc.gpuName} title={mountedLabel(gpu)}>
            {mountedLabel(gpu)}
          </span>
          <button
            type="button"
            className={gc.removeBtn}
            disabled={locked || busy}
            aria-describedby={`${PICKER_ID}-slot-${index}`}
            onClick={() => handleRemove(index)}
          >
            {t("GpuCard.remove")}
          </button>
        </li>
      ))}
    </ul>
  ) : currentLine;

  let formArea = null;
  if (showForm) {
    if (optionsView.error) {
      formArea = <ErrorState onRetry={optionsView.retry} />;
    } else if (optionsView.loading) {
      formArea = <LoadingState />;
    } else if (noneAvailable) {
      formArea = (
        <p className={gc.note}>
          <MIcon name="memory" size={16} />
          <span>{t("GpuCard.noneAvailable")}</span>
        </p>
      );
    } else {
      formArea = (
        <>
          <div className={`${styles.field} ${locked ? sl.fieldDisabled : ""}`}>
            <label htmlFor={`${PICKER_ID}-gpu`}>{t("GpuCard.selectLabel")}</label>
            <GpuPicker
              idPrefix={PICKER_ID}
              options={options}
              value={selection}
              current={
                !isAdmin && current.length === 1
                  ? { mapping_id: current[0].mapping_id, mdev_profile: current[0].mdev_profile || null }
                  : null
              }
              onChange={setSelection}
              allowNone={!isAdmin && current.length > 0}
              disabled={locked || busy}
            />
          </div>

          {moveTo && (
            <p className={gc.moveNotice}>
              <MIcon name="warning" size={16} />
              <span>{t("GpuCard.moveNotice", { node: moveTo })}</span>
            </p>
          )}

          {!isAdmin && (
            <div className={`${styles.field} ${locked ? sl.fieldDisabled : ""}`}>
              <label htmlFor={REASON_ID}>{t("GpuCard.reasonLabel")}</label>
              {/* 字數規則一直留在欄位下面（placeholder 開始打字就不見了） */}
              <textarea
                id={REASON_ID}
                rows={3}
                aria-describedby={REASON_HINT_ID}
                value={reason}
                disabled={locked || busy}
                onChange={(e) => setReason(e.target.value)}
              />
              <span id={REASON_HINT_ID} className={styles.fieldHint}>{t("GpuCard.reasonHint")}</span>
            </div>
          )}

          <button
            type="button"
            className={`${styles.btnPrimary} ${sl.applyBtn}`}
            disabled={isAdmin ? !canAdd : !canSubmit}
            onClick={isAdmin ? handleAdd : handleSubmit}
          >
            {busy ? t("SpecificationsTab.processing") : isAdmin ? t("GpuCard.add") : t("GpuCard.submit")}
          </button>

          {/* 「送出申請」因為選到和目前一樣的卡而停用時說明原因 */}
          {sameAsCurrent && !locked && (
            <p className={gc.note}>
              <MIcon name="info" size={16} />
              <span>{t("GpuCard.sameAsCurrent")}</span>
            </p>
          )}
        </>
      );
    }
  }

  let body;
  if (gpusView.error) {
    body = <ErrorState onRetry={gpusView.retry} />;
  } else if (!info) {
    body = <LoadingState />;
  } else {
    body = (
      <>
        {isAdmin && showForm ? currentRows : currentLine}
        {!info.adjustable && (
          <p className={gc.note}>
            <MIcon name="lock" size={16} />
            <span>{t(`GpuCard.locked.${LOCK_REASONS.has(info.locked_reason) ? info.locked_reason : "other"}`)}</span>
          </p>
        )}
        {info.adjustable && userMulti && (
          <p className={gc.note}>
            <MIcon name="admin_panel_settings" size={16} />
            <span>{t("GpuCard.multiManagedByAdmin")}</span>
          </p>
        )}
        {formArea}
        {/* 沒有顯卡可選時不提驅動 */}
        {!noneAvailable && (
          <p className={gc.hint}>
            <MIcon name="info" size={14} />
            <span>{t("GpuCard.driverNotice")}</span>
          </p>
        )}
      </>
    );
  }

  return (
    <div className={styles.card} data-guide="resource-spec-gpu">
      <div className={styles.cardHeader}>
        <h2 className={styles.cardTitle}>{t("GpuCard.title")}</h2>
      </div>
      <div className={styles.cardBody}>{body}</div>
    </div>
  );
}
