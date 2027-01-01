import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./TemplatesPage.module.scss";
import MIcon from "../../../components/MIcon";
import Modal from "../../../components/Modal/Modal";
import PasswordRules from "../../../components/PasswordRules/PasswordRules";
import { TemplatesService } from "../../../services/templates";
import { WINDOWS_PASSWORD_RULES, windowsPasswordIssues } from "../../../utils/windowsPassword";
import { useGpuOptionsQuery } from "../../../queries/gpu";
import { useTemplateQuery } from "../../../queries/templates";
import { useToast } from "../../../hooks/useToast";
import { useLoadError } from "../../../hooks/useQueryLoadState";
import { focusInvalidField } from "../../../utils/focusField";
import { isGpuUnavailable, isMdevGpu } from "../../../utils/gpuStatus";

const CORE_MIN = 1;
const MEMORY_MIN = 512;
/** 一次最多克隆幾台；與 input 的 max 及後端上限一致 */
const CLONE_COUNT_MIN = 1;
const CLONE_COUNT_MAX = 50;

/** 把輸入框的字串夾回 1–50；空白或非數字一律當成 1，小數捨去（後端 count 是整數，2.5 會 422） */
function clampCloneCount(value) {
  return Math.min(CLONE_COUNT_MAX, Math.max(CLONE_COUNT_MIN, Math.trunc(Number(value)) || CLONE_COUNT_MIN));
}

const NO_GPU_OPTIONS = Object.freeze([]);

const formatVram = (mb) =>
  mb >= 1024 ? `${Math.round(mb / 1024)}G` : `${mb}M`;

const gpuUsable = (gpu) => {
  if (!gpu || gpu.available_count <= 0 || isGpuUnavailable(gpu)) return false;
  return !isMdevGpu(gpu) || (gpu.profiles ?? []).some((p) => p.creatable && p.vram_mb > 0);
};

const gpuLabel = (gpu, t) => {
  const capacity = gpu.capacity_count || gpu.device_count;
  const parts = [];
  if (gpu.per_instance_vram_mb > 0) parts.push(t("TemplateCloneDialog.perUnit", { vram: formatVram(gpu.per_instance_vram_mb) }));
  else if (gpu.vram) parts.push(gpu.vram);
  const vram = parts.length ? `（${parts.join("，")}）` : "";
  return `${gpu.description || gpu.mapping_id}${vram} ${t("TemplateCloneDialog.availableCount", { available: gpu.available_count, capacity })}${gpu.available_count <= 0 ? t("TemplateCloneDialog.fullSuffix") : ""}`;
};

/** 從範本克隆開通（可一次多台，1–50；/templates 僅老師與管理員可進） */
export default function TemplateCloneDialog({ template, closing = false, onClose }) {
  const { t } = useTranslation("resource");
  const toast = useToast();
  const [hostname, setHostname] = useState("");
  const [count, setCount] = useState("1");
  const [cores, setCores] = useState(template?.default_cores || 2);
  const [memory, setMemory] = useState(template?.default_memory || 2048);
  /* 滑桿的起始數字只是讓控制項有位置可放；範本沒給規格時，沒動過滑桿就不能當使用者指定，
     送出時要留 null，交給後端沿用範本規格 */
  const [coresTouched, setCoresTouched] = useState(false);
  const [memoryTouched, setMemoryTouched] = useState(false);
  const [password, setPassword] = useState("");
  const [start, setStart] = useState(true);
  const [busy, setBusy] = useState(false);
  /* 送出時密碼不合規則：欄位與沒滿足的項目標紅、游標移回密碼欄，改了密碼就收起來 */
  const [passwordFlagged, setPasswordFlagged] = useState(false);
  const passwordRef = useRef(null);

  const needsGpu = Boolean(template?.requires_gpu) && template?.resource_type === "qemu";
  /* 範本沒有 cloud-init 時平台設不了密碼，克隆機沿用範本內的帳密 */
  const allowPassword = template?.password_settable !== false;
  /* Windows 會拒絕不合複雜度的密碼，機器建好卻登不進去。後端克隆時會擋，這裡讓人送出前就
     看到。是不是 Windows 要另外查（清單為了不逐筆打 PVE 不帶這一項）；還沒查到或查不到時
     不列規則，交給後端把關。只有能自訂密碼的 VM 範本才需要查。 */
  const detailQuery = useTemplateQuery(template?.id, {
    enabled: Boolean(template?.id) && allowPassword && template?.resource_type === "qemu",
  });
  const isWindows = detailQuery.data?.is_windows === true;
  /* 清單的規格最優先；單一範本查詢只用這次開視窗之後成功抓到的結果回填，
     舊快取不準蓋掉清單的新規格，抓取失敗時也不用舊值頂替 */
  const freshDetail = detailQuery.isFetchedAfterMount && !detailQuery.isError ? detailQuery.data : undefined;
  const knownCores = template?.default_cores ?? freshDetail?.default_cores ?? null;
  const knownMemory = template?.default_memory ?? freshDetail?.default_memory ?? null;
  useEffect(() => {
    if (!coresTouched && knownCores != null && cores !== knownCores) setCores(knownCores);
  }, [coresTouched, knownCores, cores]);
  useEffect(() => {
    if (!memoryTouched && knownMemory != null && memory !== knownMemory) setMemory(knownMemory);
  }, [memoryTouched, knownMemory, memory]);
  /* GPU 不可跨 PVE 連線：只列出與範本同叢集的 GPU。需要 GPU 的範本才抓（TanStack Query，不輪詢） */
  const gpuQuery = useGpuOptionsQuery(template?.node ? { node: template.node } : undefined, { enabled: needsGpu });
  const gpuData = gpuQuery.data;
  /* 首載失敗後切回視窗的重試期間仍算失敗（不閃回載入中、不重複提示）：沒資料時 v5 每次重抓都清掉 isError */
  const { error: gpuLoadError, retry: retryGpu } = useLoadError(gpuQuery);
  const gpuFailed = needsGpu && gpuData === undefined && Boolean(gpuLoadError);
  const gpuOptions = (needsGpu ? gpuData : undefined) ?? NO_GPU_OPTIONS;
  const gpuLoading = needsGpu && gpuData === undefined && !gpuFailed;
  const gpuFailedMessage = gpuFailed ? t("Error.generic", { ns: "common" }) : null;
  useEffect(() => {
    if (gpuFailedMessage) toast.error(gpuFailedMessage);
  }, [gpuFailedMessage, toast]);
  const [gpuMappingId, setGpuMappingId] = useState("");
  const [gpuProfile, setGpuProfile] = useState("");

  const coresMax = Math.max(8, knownCores || 0);
  const memoryMax = Math.max(32768, knownMemory || 0);
  const coreTicks = [...new Set([1, 2, 4, 6, 8, coresMax])].sort((a, b) => a - b);
  const memoryTicks = [
    ...new Set([1024, 8192, 16384, 24576, 32768, memoryMax]),
  ].sort((a, b) => a - b);

  const selectedGpu = gpuOptions.find((g) => g.mapping_id === gpuMappingId);
  const gpuProfiles = selectedGpu?.profiles ?? [];
  const smallestCreatableProfile = gpuProfiles
    .filter((p) => p.creatable && p.vram_mb > 0)
    .reduce((min, p) => (min && min.vram_mb <= p.vram_mb ? min : p), null);

  /* 下拉預設顯示最小可建規格，但 state 是空字串，送出時會變成 null，
     結果跟畫面上看到的不一樣。把預設值收斂成同一個來源。 */
  const effectiveGpuProfile = gpuProfile || smallestCreatableProfile?.mdev_type || "";
  const usableGpuOptions = gpuOptions.filter((gpu) => gpuUsable(gpu));
  const gpuSelectionReady = !needsGpu || Boolean(
    selectedGpu
    && gpuUsable(selectedGpu)
    && (!isMdevGpu(selectedGpu) || gpuProfiles.some(
      (p) => p.mdev_type === effectiveGpuProfile && p.creatable,
    )),
  );

  /* 選項載入（或換 GPU）後把預設規格寫回 state，讓畫面與送出值一致 */
  useEffect(() => {
    if (!gpuProfile && smallestCreatableProfile?.mdev_type) {
      setGpuProfile(smallestCreatableProfile.mdev_type);
    }
  }, [gpuProfile, smallestCreatableProfile?.mdev_type]);

  /* 數量欄位可以手打或貼上，超出 1–50 時夾回範圍並在欄位下方說明 */
  const clampedCount = clampCloneCount(count);
  const countOutOfRange = count !== "" && String(clampedCount) !== String(count).trim();

  const handleSubmit = async () => {
    /* 對話框內容會捲動，密碼欄可能不在畫面裡：聚焦會把它捲進來，標出來的項目才看得到 */
    const flagPassword = (message) => {
      setPasswordFlagged(true);
      focusInvalidField(passwordRef.current);
      toast.error(message);
    };
    if (allowPassword && password && isWindows && windowsPasswordIssues(password).length > 0) {
      flagPassword(t("TemplateCloneDialog.passwordWindowsInvalid"));
      return;
    }
    if (allowPassword && password && password.length < 8) {
      flagPassword(t("TemplateCloneDialog.passwordTooShort"));
      return;
    }
    if (needsGpu && !gpuMappingId) {
      toast.error(t("TemplateCloneDialog.gpuRequired"));
      return;
    }
    if (needsGpu && !gpuSelectionReady) {
      toast.error(t("TemplateCloneDialog.gpuNoneWarning"));
      return;
    }
    setBusy(true);
    try {
      const res = await TemplatesService.clone(template.id, {
        hostname: hostname.trim() || null,
        count: clampedCount,
        cores: coresTouched ? Number(cores) : (knownCores ?? null),
        memory: memoryTouched ? Number(memory) : (knownMemory ?? null),
        login_password: allowPassword && password ? password : null,
        gpu_mapping_id: needsGpu ? gpuMappingId : null,
        gpu_mdev_profile: needsGpu && isMdevGpu(selectedGpu) && effectiveGpuProfile
          ? effectiveGpuProfile
          : null,
        start,
      });
      const queued = res?.tasks?.length ?? 0;
      /* 部分入列失敗時已送出的任務仍在建立：要顯示失敗筆數，免得使用者重送整批造成重複機器。
         後端沒給 failed_count 時用「請求數 - 已送出數」推算 */
      const failed = Math.max(Number(res?.failed_count) || 0, clampedCount - queued);
      if (failed > 0) {
        toast.warning(
          t("TemplateCloneDialog.cloneQueuedPartial", { queued, failed, total: clampedCount }),
        );
      } else {
        toast.success(
          queued > 1
            ? t("TemplateCloneDialog.cloneQueuedMultiple", { count: queued })
            : t("TemplateCloneDialog.cloneQueuedSingle"),
        );
      }
      onClose();
    } catch (e) {
      toast.error(e?.message ?? t("TemplateCloneDialog.cloneFailed"));
    } finally {
      setBusy(false);
    }
  };

  /* 外框（遮罩、標題列、Esc、焦點、捲動鎖）交給共用 Modal；欄位多，內容區自己捲、按鈕列固定在底部 */
  return (
    <Modal
      closing={closing}
      busy={busy}
      onClose={onClose}
      closeButton
      size="md"
      icon={<MIcon name="content_copy" size={20} />}
      title={t("TemplateCloneDialog.title", { name: template.name })}
      description={t("TemplateCloneDialog.description")}
      actions={
        <>
          <button type="button" className={styles.btnSecondary} onClick={onClose} disabled={busy}>
            {t("TemplateCloneDialog.cancel")}
          </button>
          <button
            type="button"
            className={styles.btnPrimary}
            disabled={busy || !gpuSelectionReady}
            onClick={handleSubmit}
          >
            <MIcon name="content_copy" size={14} />
            {busy ? t("TemplateCloneDialog.submitting") : t("TemplateCloneDialog.submit")}
          </button>
        </>
      }
    >
      <div className={styles.cloneGrid}>
        <div className={styles.field}>
          <label htmlFor="clone-hostname">{t("TemplateCloneDialog.hostnameLabel")}</label>
          <input
            id="clone-hostname"
            type="text"
            maxLength={63}
            placeholder={t("TemplateCloneDialog.hostnamePlaceholder")}
            value={hostname}
            onChange={(e) => setHostname(e.target.value)}
          />
        </div>
        <div className={styles.field}>
          <label htmlFor="clone-count">{t("TemplateCloneDialog.countLabel")}</label>
          <input
            id="clone-count"
            type="number"
            min={CLONE_COUNT_MIN}
            max={CLONE_COUNT_MAX}
            value={count}
            onChange={(e) => setCount(e.target.value)}
            onBlur={() => setCount(String(clampCloneCount(count)))}
          />
          {countOutOfRange && (
            <span className={styles.fieldWarn}>
              {t("TemplateCloneDialog.countClamped", {
                min: CLONE_COUNT_MIN,
                max: CLONE_COUNT_MAX,
                count: clampedCount,
              })}
            </span>
          )}
        </div>
      </div>

      <div className={styles.field}>
        <div className={styles.sliderLabelRow}>
          <label htmlFor="clone-cores">{t("TemplateCloneDialog.coresLabel")}</label>
          <span className={styles.sliderValue}>
            {!coresTouched && knownCores == null
              ? t("TemplateCloneDialog.specFollowsTemplate")
              : t("TemplateCloneDialog.coresValue", { cores })}
          </span>
        </div>
        <input
          id="clone-cores"
          type="range"
          min={CORE_MIN}
          max={coresMax}
          step={1}
          className={styles.slider}
          value={cores}
          onChange={(e) => {
            setCores(Number(e.target.value));
            setCoresTouched(true);
          }}
        />
        <div className={styles.sliderTicks}>
          {coreTicks.map((v) => (
            <span key={v} style={{ left: `${((v - CORE_MIN) / (coresMax - CORE_MIN)) * 100}%` }}>
              {v}
            </span>
          ))}
        </div>
      </div>

      <div className={styles.field}>
        <div className={styles.sliderLabelRow}>
          <label htmlFor="clone-memory">{t("TemplateCloneDialog.memoryLabel")}</label>
          <span className={styles.sliderValue}>
            {!memoryTouched && knownMemory == null
              ? t("TemplateCloneDialog.specFollowsTemplate")
              : `${(memory / 1024).toFixed(1)} GB`}
          </span>
        </div>
        <input
          id="clone-memory"
          type="range"
          min={MEMORY_MIN}
          max={memoryMax}
          step={512}
          className={styles.slider}
          value={memory}
          onChange={(e) => {
            setMemory(Number(e.target.value));
            setMemoryTouched(true);
          }}
        />
        <div className={styles.sliderTicks}>
          {memoryTicks.map((v) => (
            <span
              key={v}
              style={{ left: `${((v - MEMORY_MIN) / (memoryMax - MEMORY_MIN)) * 100}%` }}
            >
              {v >= 1024 ? `${Math.round(v / 1024)}GB` : `${v}MB`}
            </span>
          ))}
        </div>
      </div>

      <div className={styles.field}>
        <label>{t("TemplateCloneDialog.diskLabel")}</label>
        <div className={styles.diskFixed}>
          <MIcon name="lock" size={15} />
          {template.default_disk
            ? t("TemplateCloneDialog.diskFixedWithSize", { size: template.default_disk })
            : t("TemplateCloneDialog.diskFixedDefault")}
        </div>
      </div>

      {allowPassword ? (
        <div className={`${styles.field} ${passwordFlagged ? styles.fieldInvalid : ""}`}>
          <label htmlFor="clone-password">{t("TemplateCloneDialog.passwordLabel")}</label>
          <input
            ref={passwordRef}
            id="clone-password"
            type="password"
            maxLength={64}
            placeholder={t("TemplateCloneDialog.passwordPlaceholder")}
            value={password}
            onChange={(e) => {
              setPassword(e.target.value);
              setPasswordFlagged(false);
            }}
            aria-invalid={passwordFlagged || undefined}
          />
          {/* 留空由系統產生（一定符合規則）；自己填才需要對照這份清單 */}
          {isWindows && password && (
            <PasswordRules password={password} rules={WINDOWS_PASSWORD_RULES} invalid={passwordFlagged} />
          )}
          <div className={styles.policyNote}>
            <MIcon name="info" size={15} />
            {t("TemplateCloneDialog.passwordNotStoredNote")}
          </div>
        </div>
      ) : (
        <div className={styles.policyNote}>
          <MIcon name="lock" size={15} />
          {t("TemplateCloneDialog.passwordLockedNote")}
        </div>
      )}

      {needsGpu && (
        <>
          <div className={styles.field}>
            <label htmlFor="clone-gpu">{t("TemplateCloneDialog.gpuLabel")}</label>
            <select
              id="clone-gpu"
              value={gpuMappingId}
              disabled={gpuLoading}
              onChange={(e) => {
                setGpuMappingId(e.target.value);
                setGpuProfile("");
              }}
            >
              <option value="">
                {gpuLoading ? t("TemplateCloneDialog.gpuLoadingOption") : t("TemplateCloneDialog.gpuSelectOption")}
              </option>
              {gpuOptions.map((gpu) => (
                <option
                  key={gpu.mapping_id}
                  value={gpu.mapping_id}
                  disabled={!gpuUsable(gpu)}
                >
                  {gpuLabel(gpu, t)}
                </option>
              ))}
            </select>
            {gpuFailed ? (
              <span className={styles.fieldWarn}>
                {t("TemplateCloneDialog.gpuLoadFailed")}{" "}
                <button type="button" className={styles.btnSecondary} onClick={() => retryGpu()}>
                  {t("Error.retry", { ns: "common" })}
                </button>
              </span>
            ) : (
              !gpuLoading && usableGpuOptions.length === 0 && (
                <span className={styles.fieldWarn}>
                  {t("TemplateCloneDialog.gpuNoneWarning")}
                </span>
              )
            )}
          </div>
          {gpuProfiles.length > 0 && (
            <div className={styles.field}>
              <label htmlFor="clone-gpu-profile">{t("TemplateCloneDialog.gpuProfileLabel")}</label>
              <select
                id="clone-gpu-profile"
                value={effectiveGpuProfile}
                onChange={(e) => setGpuProfile(e.target.value)}
              >
                {!smallestCreatableProfile && (
                  <option value="" disabled>{t("TemplateCloneDialog.gpuProfileNoneOption")}</option>
                )}
                {gpuProfiles.map((p) => (
                  <option key={p.mdev_type} value={p.mdev_type} disabled={!p.creatable}>
                    {`${p.name || p.mdev_type} — ${formatVram(p.vram_mb)}`}
                    {p.creatable ? "" : t("TemplateCloneDialog.gpuProfileInsufficientSuffix")}
                  </option>
                ))}
              </select>
            </div>
          )}
        </>
      )}

      <label className={styles.checkLine}>
        <input
          type="checkbox"
          checked={start}
          onChange={(e) => setStart(e.target.checked)}
        />
        {t("TemplateCloneDialog.autoStartLabel")}
      </label>
    </Modal>
  );
}
