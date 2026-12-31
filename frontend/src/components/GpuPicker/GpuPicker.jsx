import { useEffect, useEffectEvent, useId } from "react";
import { useTranslation } from "react-i18next";
import { isGpuUnavailable } from "../../utils/gpuStatus";
import styles from "./GpuPicker.module.scss";

/**
 * 顯卡選單：選一張顯卡的下拉，選到 vGPU 卡（有 profiles）時下面再多一個選規格的下拉。
 * 只收 props，不自己發請求、不讀 query。資源詳情規格分頁的顯卡卡片（使用者的申請表單、
 * 管理員的「新增顯卡」）在用。
 *
 * props
 *   options   VmGpuOption[]（GET /resources/{vmid}/gpu-options 的 data）。用到的欄位：
 *             mapping_id、model、vram（字串，例 "24 GB"）、node_free、capacity_count、
 *             selectable、blocked_reason（後端在地化好的句子）、profiles（GPUProfileOption[]：
 *             mdev_type、name、vram_mb、creatable、blocked_reason（不可建時的逐規格原因））
 *   value     { mapping_id, mdev_profile } | null
 *             null＝還沒選；mapping_id === ""＝不使用顯卡（allowNone 時才會顯示成這一項）
 *   current   { mapping_id, mdev_profile } | null（選填）：這台機器目前掛著的那一張。
 *             換卡模式下目前掛著的規格在後端以「沒有變更」拒絕、creatable=false，
 *             要標成「目前使用中」，不要跟真的建不出來的規格混在一起；管理員新增模式
 *             不用傳（同規格再加一張是合法的）。
 *   onChange  (next) => void，next 一定是下面三種之一：
 *             - 不使用顯卡：{ mapping_id: "", mdev_profile: null }
 *             - 換卡：{ mapping_id, mdev_profile: null }（裸直通卡就停在這裡）
 *             - vGPU 卡的規格：{ mapping_id, mdev_profile: <mdev_type> }
 *             換到 vGPU 卡時先送 mdev_profile: null，元件再用 effect 把 creatable 裡 vram_mb
 *             最小的規格寫回（只寫一次；沒有可建的規格就不寫）。父層照 onChange 更新 value。
 *   allowNone 為 true 時下拉最前面多一項「不使用顯卡」
 *   disabled  兩個下拉都停用
 *   idPrefix  下拉的 id 前綴：顯卡下拉是 `${idPrefix}-gpu`、規格下拉是 `${idPrefix}-profile`
 *
 * 無障礙：顯卡下拉沒有自己的標籤，父層要放 <label htmlFor={`${idPrefix}-gpu`}>（例如「選擇顯卡」）；
 * 規格下拉只在選到 vGPU 卡時出現，標籤「vGPU 規格」由元件自己畫。目前選到的卡不能選時，
 * blocked_reason 顯示在顯卡下拉下方，並以 aria-describedby 掛在顯卡下拉上；
 * 全部選項都不可選時也直接列出各卡原因。
 *
 * value 指到的卡不在 options 裡（清單重新整理後那張卡不見了）時顯示成還沒選，
 * 不會自己呼叫 onChange 清掉，由父層決定怎麼處理。
 */

/** 「不使用顯卡」在下拉裡的值；PVE 的 mapping id 以英文字母開頭，不會撞到 */
const NONE = "__none__";

/* 同申請表單（RequestFormPage）的 VRAM 寫法 */
const formatVramMb = (mb) => (mb >= 1024 ? `${Number.isInteger(mb / 1024) ? mb / 1024 : (mb / 1024).toFixed(1)} GB` : `${mb} MB`);

/** creatable 的規格裡 vram_mb 最小的那一個；一個都沒有時是 undefined。
    vram_mb 不大於 0（讀不到大小）的不算，同申請表單（RequestFormPage）與後端 provisioning_service */
function smallestCreatable(profiles) {
  let smallest;
  for (const profile of profiles) {
    if (!profile.creatable || !(profile.vram_mb > 0)) continue;
    if (smallest === undefined || profile.vram_mb < smallest.vram_mb) smallest = profile;
  }
  return smallest;
}

export default function GpuPicker({ options, value, current, onChange, allowNone, disabled, idPrefix }) {
  const { t } = useTranslation("common");
  const autoId = useId();
  const prefix = idPrefix ?? autoId;
  const gpuId = `${prefix}-gpu`;
  const profileId = `${prefix}-profile`;
  const reasonId = `${prefix}-reason`;

  const list = options ?? [];
  const optionSelectable = (option) => option.selectable !== false && !isGpuUnavailable(option);
  const blockedReason = (option) => {
    if (option?.blocked_reason) return option.blocked_reason;
    if (option?.selectable === false) return t("GpuPicker.blocked");
    if (isGpuUnavailable(option)) return t("GpuPicker.noCreatableProfile");
    return "";
  };
  const mappingId = value?.mapping_id;
  const mdevProfile = value?.mdev_profile;
  const selected = mappingId ? list.find((option) => option.mapping_id === mappingId) : undefined;
  const hasSelectableOption = list.some(optionSelectable);
  /* 全部卡都不可選時直接列出原因；混合清單維持原有的 selected reason＋tooltip 行為。 */
  const blockedOptions = !hasSelectableOption ? list.filter((option) => option !== selected) : [];
  const profiles = selected?.profiles ?? [];
  const smallest = smallestCreatable(profiles);
  /* 卡本身不能選時（例如搬不過去）規格一律建不出來，原因由 blocked_reason 說明，不再標「記憶體不足」 */
  const cardSelectable = selected?.selectable !== false && !isGpuUnavailable(selected);

  const gpuValue = allowNone && mappingId === "" ? NONE : selected ? selected.mapping_id : "";
  const profileValue = profiles.some((profile) => profile.mdev_type === mdevProfile) ? mdevProfile : "";
  const reason = selected ? blockedReason(selected) : "";

  /* 換到 vGPU 卡、規格還是空的：把最小的可建規格寫回。依賴只有這兩個字串，
     父層寫回 value 之後 fillMapping 變成 null 就停；父層沒寫回、或每次渲染都給新的 onChange
     也不會再觸發 */
  const fillMapping = selected && cardSelectable && !isGpuUnavailable(selected) && smallest && !mdevProfile ? selected.mapping_id : null;
  const fillProfile = fillMapping ? smallest.mdev_type : null;
  const writeProfile = useEffectEvent((mapping_id, mdev_profile) => onChange({ mapping_id, mdev_profile }));
  useEffect(() => {
    if (fillMapping && fillProfile) writeProfile(fillMapping, fillProfile);
  }, [fillMapping, fillProfile]);

  const optionLabel = (option) => t(option.vram ? "GpuPicker.option" : "GpuPicker.optionNoVram", {
    model: option.model || option.mapping_id,
    vram: option.vram,
    available: option.node_free,
    capacity: option.capacity_count,
  });

  const profileLabel = (profile) => {
    const vram = profile.vram_mb > 0 ? ` — ${formatVramMb(profile.vram_mb)}` : "";
    const isCurrent =
      Boolean(current) &&
      current.mapping_id === selected?.mapping_id &&
      (current.mdev_profile || null) === profile.mdev_type;
    let suffix = "";
    if (!profile.creatable && cardSelectable) {
      /* creatable=false 不只代表記憶體不足：目前掛著的規格要標成目前使用中，
         其他原因用中性的標示，不要誤導成記憶體不足 */
      suffix = isCurrent
        ? t("GpuPicker.currentlyUsedSuffix")
        : t("GpuPicker.notCreatableSuffix");
    }
    return `${profile.name || profile.mdev_type}${vram}${suffix}`;
  };

  const onPickGpu = (next) => {
    onChange(next === NONE ? { mapping_id: "", mdev_profile: null } : { mapping_id: next, mdev_profile: null });
  };

  return (
    <div className={styles.picker}>
      <div className={styles.gpu}>
        <select
          id={gpuId}
          className={styles.select}
          value={gpuValue}
          onChange={(e) => onPickGpu(e.target.value)}
          disabled={disabled}
          aria-describedby={reason ? reasonId : undefined}
        >
          {gpuValue === "" && <option value="" disabled>{t("GpuPicker.placeholder")}</option>}
          {allowNone && <option value={NONE}>{t("GpuPicker.none")}</option>}
          {list.map((option) => (
            <option
              key={option.mapping_id}
              value={option.mapping_id}
              disabled={!optionSelectable(option)}
              title={blockedReason(option) || undefined}
            >
              {optionLabel(option)}
            </option>
          ))}
        </select>
        {reason && <p id={reasonId} className={styles.reason}>{reason}</p>}
        {blockedOptions.map((option) => (
          <p key={option.mapping_id} className={styles.reason}>
            {t("GpuPicker.blockedLine", { option: optionLabel(option), reason: blockedReason(option) })}
          </p>
        ))}
      </div>

      {profiles.length > 0 && (
        <div className={styles.field}>
          <label htmlFor={profileId}>{t("GpuPicker.profileLabel")}</label>
          <select
            id={profileId}
            className={styles.select}
            value={profileValue}
            onChange={(e) => onChange({ mapping_id: selected.mapping_id, mdev_profile: e.target.value })}
            disabled={disabled}
          >
            {profileValue === "" && (
              <option value="" disabled>
                {smallest || !cardSelectable ? t("GpuPicker.profilePlaceholder") : t("GpuPicker.noCreatableProfile")}
              </option>
            )}
            {profiles.map((profile) => (
              <option
                key={profile.mdev_type}
                value={profile.mdev_type}
                disabled={!profile.creatable}
                title={profile.creatable ? undefined : profile.blocked_reason || undefined}
              >
                {profileLabel(profile)}
              </option>
            ))}
          </select>
        </div>
      )}
    </div>
  );
}
