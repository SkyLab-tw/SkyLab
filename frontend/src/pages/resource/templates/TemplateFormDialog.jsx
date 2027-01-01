import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./TemplatesPage.module.scss";
import MIcon from "../../../components/MIcon";
import Modal from "../../../components/Modal/Modal";
import { useAuth } from "../../../contexts/AuthContext";
import { TemplatesService } from "../../../services/templates";
import { useAllResourcesQuery, useMyResourcesQuery } from "../../../queries/resources";
import { useTemplateAttachmentsQuery, useTemplateCacheUpdater } from "../../../queries/templates";
import { useToast } from "../../../hooks/useToast";
import { useQueryView } from "../../../hooks/useQueryLoadState";
import { useTrashedToast } from "../../../hooks/useTrashedToast";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { focusInvalidField } from "../../../utils/focusField";
import { joinList } from "../../../utils/joinList";
import { uploadSequentially } from "../../../utils/uploadSequentially";
import FileDropzone from "../../../components/FileDropzone/FileDropzone";
import { isAdminUser } from "../../../utils/roles";
import { formatBytes } from "./templateFormat";

const CORE_MIN = 1;
const CORE_MAX = 8;
const MEMORY_MIN = 512;
const MEMORY_MAX = 32768;

// 與後端 template_files.py 的限制一致（前端先擋，後端仍會驗證）
const ATTACHMENT_MAX_BYTES = 50 * 1024 * 1024;
const ATTACHMENT_MAX_COUNT = 10;
const ATTACHMENT_EXTS = new Set([
  ".pdf", ".md", ".txt", ".doc", ".docx", ".ppt", ".pptx",
  ".xls", ".xlsx", ".odt", ".odp", ".zip",
  ".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4",
]);

const fileExt = (name) => {
  const idx = String(name || "").lastIndexOf(".");
  return idx >= 0 ? String(name).slice(idx).toLowerCase() : "";
};

const NO_RESOURCES = Object.freeze([]);
const NO_ATTACHMENTS = Object.freeze([]);

/* 來源機器清單只在「建立、來源沒鎖定」時才需要：把讀取放在只有那時才掛載的外層元件，
   編輯模式與從資源列表開啟時完全不抓（hook 不能有條件呼叫，所以分成兩個元件）。
   清單與資源頁共用同一份 TanStack Query 快取，對話框開著時跟著背景刷新 */
function MySourceResourcesDialog(props) {
  const query = useMyResourcesQuery();
  const data = query.data;
  const { loading, error, retry } = useQueryView(query);
  /* 課堂機不能當母機：轉換後原機消失、班級少一台，後端也會拒絕。機器掛在自己名下不代表是個人機
     （老師替自己開的班留的那一套、在別的老師班上當學生分到的那一台都是課堂機），跟資源頁不給
     課堂機「轉成範本」是同一條規則。快速練習的機器由練習整組回收，轉換會讓練習少一台，
     後端同樣拒絕，所以也不列入。別人分享給我的機器同樣不能轉：後端只認擁有者與管理員，
     列出來只會白填表單，資源頁的「轉成範本」也是看 can_manage */
  const personal = useMemo(
    () => (data?.resources ?? NO_RESOURCES).filter(
      (r) => r.allocation_scope !== "teaching_class"
        && r.machine_kind !== "quick_practice"
        && r.can_manage !== false,
    ),
    [data],
  );
  return (
    <TemplateFormDialogBody
      {...props}
      sourceResources={personal}
      sourceResourcesLoading={loading}
      sourceResourcesError={Boolean(error)}
      onRetrySourceResources={retry}
    />
  );
}

/** 管理員：可從全部機器挑來源（課堂機管理員可轉，但快速練習機由整組回收，後端也會拒絕） */
function AllSourceResourcesDialog(props) {
  const query = useAllResourcesQuery();
  const data = query.data;
  const { loading, error, retry } = useQueryView(query);
  const sources = useMemo(
    () => (data?.resources ?? NO_RESOURCES).filter((r) => r.machine_kind !== "quick_practice"),
    [data],
  );
  return (
    <TemplateFormDialogBody
      {...props}
      sourceResources={sources}
      sourceResourcesLoading={loading}
      sourceResourcesError={Boolean(error)}
      onRetrySourceResources={retry}
    />
  );
}

/**
 * 建立（從 VM 轉換）或編輯範本的 dialog，也是唯一的「轉成範本」對話框。
 * template 有值 = 編輯模式。
 * sourceResource 有值 = 從資源列表「更多」選單開啟：來源機器預選且鎖定，名稱預填機器名稱。
 * 附件可一次選多個：編輯模式依序即時上傳；建立模式先暫存，create 成功後補上傳。
 */
export default function TemplateFormDialog(props) {
  const { user } = useAuth();
  const needsSourceList = !props.template && !props.sourceResource;
  if (!needsSourceList) return <TemplateFormDialogBody {...props} />;
  return isAdminUser(user) ? <AllSourceResourcesDialog {...props} /> : <MySourceResourcesDialog {...props} />;
}

function TemplateFormDialogBody({
  template,
  sourceResource = null,
  closing = false,
  onClose,
  onSaved,
  sourceResources = NO_RESOURCES,
  sourceResourcesLoading = false,
  sourceResourcesError = false,
  onRetrySourceResources,
}) {
  const { t } = useTranslation("resource");
  const toast = useToast();
  const trashedToast = useTrashedToast();
  const confirm = useConfirm();
  const templateCache = useTemplateCacheUpdater();
  const isEdit = Boolean(template);

  const sourceLocked = !isEdit && Boolean(sourceResource);

  const [sourceVmid, setSourceVmid] = useState(sourceLocked ? String(sourceResource.vmid) : "");
  // 必填欄位未填：送出時一次標出全部（紅框），游標跳到第一個
  const [invalid, setInvalid] = useState({});
  const sourceRef = useRef(null);
  const nameRef = useRef(null);
  const [name, setName] = useState(template?.name ?? (sourceLocked ? sourceResource.name ?? "" : ""));
  const [description, setDescription] = useState(template?.description ?? "");
  const [visibility, setVisibility] = useState(template?.visibility ?? "private");
  /* 未自訂的範本，default_cores／default_memory 可能是後端用母機規格回填的；
     只看有沒有值會把回填值當自訂值、存檔就寫死。has_custom_spec 依資料庫原值
     判斷；舊資料沒有這欄時才退回看有沒有值 */
  const [useCustomSpec, setUseCustomSpec] = useState(
    template?.has_custom_spec ?? Boolean(template?.default_cores || template?.default_memory),
  );
  const [defaultCores, setDefaultCores] = useState(template?.default_cores || 2);
  const [defaultMemory, setDefaultMemory] = useState(template?.default_memory || 2048);
  /* 滑桿上限要容納母機實際規格：清單回填的 default_cores／default_memory 可能超過
     一般上限（後端 cores 允許到 64、記憶體無上限），寫死上限時標籤寫 16、滑桿卻停在 8，
     碰一下就調不回來。比照克隆視窗，以既有值放大上限 */
  const coresMax = Math.max(CORE_MAX, template?.default_cores || 0);
  const memoryMax = Math.max(MEMORY_MAX, template?.default_memory || 0);
  const coreTicks = [...new Set([1, 2, 4, 6, 8, coresMax])].sort((a, b) => a - b);
  const memoryTicks = [...new Set([1024, 8192, 16384, 24576, 32768, memoryMax])].sort((a, b) => a - b);
  const [requiresGpu, setRequiresGpu] = useState(Boolean(template?.requires_gpu));
  const resources = sourceLocked ? [sourceResource] : sourceResources;
  const resourcesLoading = sourceResourcesLoading;
  const [busy, setBusy] = useState(false);

  // 編輯模式：既有附件（即時操作；清單在 TanStack Query 快取裡，上傳／刪除後就地改，
  // 操作手冊對話框看到的是同一份）。載入失敗維持原本的靜默，當成沒有附件
  const attachmentsQuery = useTemplateAttachmentsQuery(template?.id, { enabled: isEdit });
  const attachmentsData = attachmentsQuery.data;
  const attachments = (isEdit ? attachmentsData : undefined) ?? NO_ATTACHMENTS;
  const [attachBusy, setAttachBusy] = useState(false);
  // 上傳中才顯示上傳區塊的載入動畫（{ current, total }，多檔時顯示進度）；
  // 刪除附件也會 attachBusy，但不算上傳
  const [uploadProgress, setUploadProgress] = useState(null);
  // 建立模式：暫存檔案，create 成功後補上傳
  const [pendingAttachments, setPendingAttachments] = useState([]);

  // 來源機類型決定可否設定 GPU（hostpci 僅 qemu 支援）
  const selectedResource = resources.find((r) => String(r.vmid) === sourceVmid);
  const resourceType = isEdit ? template.resource_type : selectedResource?.type;
  const gpuSelectable = resourceType !== "lxc";

  useEffect(() => {
    if (!gpuSelectable && requiresGpu) setRequiresGpu(false);
  }, [gpuSelectable, requiresGpu]);

  /**
   * 逐一檢查類型、大小與剩餘名額，回傳可加入的檔案。
   * 不合格的依原因各合併成一則提示並列出檔名，一次選很多檔也不會一檔跳一則
   */
  const pickValidAttachments = (files, currentCount) => {
    const accepted = [];
    const rejected = { type: [], size: [], limit: [] };
    for (const file of files) {
      if (!ATTACHMENT_EXTS.has(fileExt(file.name))) rejected.type.push(file.name);
      else if (file.size > ATTACHMENT_MAX_BYTES) rejected.size.push(file.name);
      else if (currentCount + accepted.length >= ATTACHMENT_MAX_COUNT) rejected.limit.push(file.name);
      else accepted.push(file);
    }
    if (rejected.type.length > 0) {
      toast.error(t("TemplateFormDialog.unsupportedFileType", { files: joinList(rejected.type) }));
    }
    if (rejected.size.length > 0) {
      toast.error(t("TemplateFormDialog.fileTooLarge", { files: joinList(rejected.size) }));
    }
    if (rejected.limit.length > 0) {
      toast.error(
        t("TemplateFormDialog.attachmentLimitReached", {
          max: ATTACHMENT_MAX_COUNT,
          files: joinList(rejected.limit),
        }),
      );
    }
    return accepted;
  };

  const handleAttachmentFiles = async (files) => {
    const currentCount = isEdit ? attachments.length : pendingAttachments.length;
    const accepted = pickValidAttachments(files, currentCount);
    if (accepted.length === 0) return;
    if (!isEdit) {
      setPendingAttachments((prev) => [...prev, ...accepted]);
      return;
    }
    // 傳完一個就先加進清單，失敗的最後合併提示
    setAttachBusy(true);
    const { failed, lastError } = await uploadSequentially(
      accepted,
      async (file) => {
        const created = await TemplatesService.uploadAttachment(template.id, file);
        await templateCache.addAttachment(template.id, created);
      },
      setUploadProgress,
    );
    setAttachBusy(false);
    setUploadProgress(null);
    if (failed.length === 0) {
      toast.success(
        accepted.length === 1
          ? t("TemplateFormDialog.attachmentUploaded")
          : t("TemplateFormDialog.attachmentUploadedMultiple", { count: accepted.length }),
      );
    } else if (accepted.length === 1) {
      // 只傳一個檔時沿用後端的錯誤原因，比列檔名有用
      toast.error(lastError?.message ?? t("Error.generic", { ns: "common" }));
    } else if (lastError?.message) {
      toast.error(
        t("TemplateFormDialog.attachmentUploadPartialFailWithReason", {
          files: joinList(failed),
          reason: lastError.message,
        }),
      );
    } else {
      toast.error(t("TemplateFormDialog.attachmentUploadPartialFail", { files: joinList(failed) }));
    }
  };

  const handleAttachmentRemove = async (attachmentId) => {
    const attachmentName = attachments.find((a) => a.id === attachmentId)?.filename;
    setAttachBusy(true);
    try {
      await TemplatesService.removeAttachment(template.id, attachmentId);
      await templateCache.removeAttachment(template.id, attachmentId);
      /* 附件沒有確認框：刪了會移到資源回收桶，提示上可以直接復原 */
      trashedToast({
        items: [{ kind: "template_attachment", id: attachmentId }],
        name: attachmentName,
      });
    } catch (e) {
      toast.error(e?.message ?? t("TemplateFormDialog.attachmentDeleteFailed"));
    } finally {
      setAttachBusy(false);
    }
  };

  /** create 成功後補上傳暫存檔（best-effort，失敗可稍後在編輯補） */
  const uploadPendingFiles = async (templateId) => {
    const { failed } = await uploadSequentially(
      pendingAttachments,
      (file) => TemplatesService.uploadAttachment(templateId, file),
      setUploadProgress,
    );
    setUploadProgress(null);
    if (failed.length > 0) {
      toast.error(
        t("TemplateFormDialog.pendingUploadPartialFail", { files: joinList(failed) }),
      );
    }
  };

  const handleSubmit = async () => {
    const missing = { source: !isEdit && !sourceVmid, name: !name.trim() };
    if (missing.source || missing.name) {
      setInvalid(missing);
      focusInvalidField((missing.source ? sourceRef : nameRef).current);
      return;
    }

    const common = {
      name: name.trim(),
      description: description.trim() || null,
      visibility,
      default_cores: useCustomSpec ? Number(defaultCores) : null,
      default_memory: useCustomSpec ? Number(defaultMemory) : null,
      requires_gpu: requiresGpu,
    };

    if (!isEdit) {
      const ok = await confirm({
        title: t("TemplateFormDialog.convertConfirmTitle"),
        message: t("TemplateFormDialog.convertConfirmMessage"),
        confirmText: t("TemplateFormDialog.convertConfirmButton"),
        danger: true,
      });
      if (!ok) return;
    }

    setBusy(true);
    try {
      if (isEdit) {
        await TemplatesService.update(template.id, common);
        toast.success(t("TemplateFormDialog.updatedToast"));
      } else {
        const res = await TemplatesService.create({
          ...common,
          source_vmid: Number(sourceVmid),
        });
        const newTemplateId = res?.template?.id;
        if (newTemplateId) {
          await uploadPendingFiles(newTemplateId);
        }
        toast.success(t("TemplateFormDialog.createdToast"));
      }
      onSaved();
      onClose();
    } catch (e) {
      toast.error(e?.message ?? (isEdit ? t("TemplateFormDialog.updateFailed") : t("TemplateFormDialog.createFailed")));
    } finally {
      setBusy(false);
    }
  };

  const shownAttachments = isEdit
    ? attachments
    : pendingAttachments.map((file, idx) => ({
        id: `pending-${idx}`,
        filename: file.name,
        size_bytes: file.size,
        pendingIndex: idx,
      }));

  /* 外框（遮罩、標題列、Esc、焦點、捲動鎖）交給共用 Modal；送出中 Esc／點遮罩／× 都不關 */
  return (
    <Modal
      closing={closing}
      onClose={onClose}
      busy={busy}
      closeButton
      size="md"
      icon={<MIcon name="library_books" size={20} />}
      title={isEdit ? t("TemplateFormDialog.editTitle") : t("TemplateFormDialog.createTitle")}
      description={isEdit ? t("TemplateFormDialog.editDescription") : t("TemplateFormDialog.createDescription")}
      actions={
        <>
          <button type="button" className={styles.btnSecondary} disabled={busy} onClick={onClose}>
            {t("TemplateFormDialog.cancel")}
          </button>
          <button
            type="button"
            className={styles.btnPrimary}
            disabled={busy}
            onClick={handleSubmit}
          >
            {busy ? t("TemplateFormDialog.processing") : isEdit ? t("TemplateFormDialog.saveChanges") : t("TemplateFormDialog.startConvert")}
          </button>
        </>
      }
    >
      {!isEdit && (
        <div className={`${styles.field} ${invalid.source ? styles.fieldInvalid : ""}`}>
          <label htmlFor="tpl-source">{t("TemplateFormDialog.sourceLabel")}</label>
          <select
            id="tpl-source"
            ref={sourceRef}
            value={sourceVmid}
            disabled={sourceLocked}
            aria-invalid={Boolean(invalid.source)}
            onChange={(e) => { setSourceVmid(e.target.value); setInvalid((prev) => ({ ...prev, source: false })); }}
          >
            <option value="">{t("TemplateFormDialog.sourceDefaultOption")}</option>
            {resources
              .filter((r) => r.vmid != null && r.vmid > 0 && !r.is_placeholder)
              .map((r) => (
                <option key={r.vmid} value={String(r.vmid)}>
                  {t("TemplateFormDialog.sourceOptionLabel", { name: r.name, vmid: r.vmid, type: r.type })}
                </option>
              ))}
          </select>
          {sourceResourcesError && (
            <>
              <span className={styles.fieldWarn}>{t("TemplateFormDialog.sourceLoadFailed")}</span>
              <button type="button" className={styles.btnSecondary} onClick={onRetrySourceResources}>
                {t("Error.retry", { ns: "common" })}
              </button>
            </>
          )}
          {!sourceResourcesError && !resourcesLoading && resources.length === 0 && (
            <span className={styles.fieldWarn}>{t("TemplateFormDialog.sourceNoneWarning")}</span>
          )}
        </div>
      )}

      <div className={`${styles.field} ${invalid.name ? styles.fieldInvalid : ""}`}>
        <label htmlFor="tpl-name">{t("TemplateFormDialog.nameLabel")}</label>
        <input
          id="tpl-name"
          ref={nameRef}
          type="text"
          maxLength={255}
          placeholder={t("TemplateFormDialog.namePlaceholder")}
          aria-invalid={Boolean(invalid.name)}
          value={name}
          onChange={(e) => { setName(e.target.value); setInvalid((prev) => ({ ...prev, name: false })); }}
        />
      </div>

      <div className={styles.field}>
        <label htmlFor="tpl-desc">{t("TemplateFormDialog.descriptionLabel")}</label>
        <textarea
          id="tpl-desc"
          rows={3}
          maxLength={1000}
          placeholder={t("TemplateFormDialog.descriptionPlaceholder")}
          value={description}
          onChange={(e) => setDescription(e.target.value)}
        />
      </div>

      <div className={styles.field}>
        <label>{t("TemplateFormDialog.visibilityLabel")}</label>
        {/* 二選一的純按鈕（不放圓鈕），選中以主色框＋淡底標示 */}
        <div className={styles.visibilityOptions} role="group" aria-label={t("TemplateFormDialog.visibilityLabel")}>
          {[
            { value: "private", label: t("TemplateFormDialog.visibilityPrivateTitle") },
            { value: "global", label: t("TemplateFormDialog.visibilityGlobalTitle") },
          ].map((option) => {
            const selected = option.value === "global" ? visibility === "global" : visibility !== "global";
            return (
              <button
                key={option.value}
                type="button"
                className={`${styles.visibilityOption} ${selected ? styles.visibilityOptionActive : ""}`}
                aria-pressed={selected}
                onClick={() => setVisibility(option.value)}
              >
                {option.label}
              </button>
            );
          })}
        </div>
      </div>

      {isEdit && template?.visibility === "global" && visibility !== "global" && (
        <div className={styles.policyNote}>
          <MIcon name="info" size={15} />
          {t("TemplateFormDialog.visibilityPrivateNote")}
        </div>
      )}

      {/* 平台設不設得了密碼是轉範本時偵測出來的，不是選項；設不了才提示 */}
      {isEdit && template?.password_settable === false && (
        <div className={styles.policyNote}>
          <MIcon name="lock" size={15} />
          {t("TemplateFormDialog.passwordUnsettableNote")}
        </div>
      )}

      <label className={styles.checkLine} title={gpuSelectable ? undefined : t("TemplateFormDialog.gpuNotSupportedTitle")}>
        <input
          type="checkbox"
          checked={requiresGpu}
          disabled={!gpuSelectable}
          onChange={(e) => setRequiresGpu(e.target.checked)}
        />
        <span className={styles.checkText}>
          <span>{t("TemplateFormDialog.requiresGpuLabel")}</span>
          <small>{t("TemplateFormDialog.requiresGpuHint")}</small>
        </span>
      </label>

      <label className={styles.checkLine}>
        <input
          type="checkbox"
          checked={useCustomSpec}
          onChange={(e) => setUseCustomSpec(e.target.checked)}
        />
        <span className={styles.checkText}>
          <span>{t("TemplateFormDialog.customSpecLabel")}</span>
          <small>{t("TemplateFormDialog.customSpecHint")}</small>
        </span>
      </label>

      {useCustomSpec && (
        <>
          <div className={styles.field}>
            <div className={styles.sliderLabelRow}>
              <label htmlFor="tpl-cores">{t("TemplateFormDialog.defaultCoresLabel")}</label>
              <span className={styles.sliderValue}>{t("TemplateFormDialog.coresValue", { cores: defaultCores })}</span>
            </div>
            <input
              id="tpl-cores"
              type="range"
              min={CORE_MIN}
              max={coresMax}
              step={1}
              className={styles.slider}
              value={defaultCores}
              onChange={(e) => setDefaultCores(Number(e.target.value))}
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
              <label htmlFor="tpl-memory">{t("TemplateFormDialog.defaultMemoryLabel")}</label>
              <span className={styles.sliderValue}>{(defaultMemory / 1024).toFixed(1)} GB</span>
            </div>
            <input
              id="tpl-memory"
              type="range"
              min={MEMORY_MIN}
              max={memoryMax}
              step={512}
              className={styles.slider}
              value={defaultMemory}
              onChange={(e) => setDefaultMemory(Number(e.target.value))}
            />
            <div className={styles.sliderTicks}>
              {memoryTicks.map((v) => (
                <span key={v} style={{ left: `${((v - MEMORY_MIN) / (memoryMax - MEMORY_MIN)) * 100}%` }}>
                  {v >= 1024 ? `${Math.round(v / 1024)}GB` : `${v}MB`}
                </span>
              ))}
            </div>
          </div>
        </>
      )}

      <div className={styles.field}>
        <label>{t("TemplateFormDialog.attachmentsLabel")}</label>
        {shownAttachments.length > 0 && (
          <div className={styles.attachList}>
            {shownAttachments.map((a) => (
              <div key={a.id} className={styles.attachItem}>
                <MIcon name="description" size={15} />
                <span className={styles.attachName}>{a.filename}</span>
                <span className={styles.attachSize}>{formatBytes(a.size_bytes)}</span>
                <button
                  type="button"
                  className={`${styles.attachBtn} ${styles.attachBtnDanger}`}
                  disabled={attachBusy || busy}
                  onClick={() =>
                    isEdit
                      ? handleAttachmentRemove(a.id)
                      : setPendingAttachments((prev) =>
                          prev.filter((_, idx) => idx !== a.pendingIndex),
                        )
                  }
                  title={t("TemplateFormDialog.removeAttachmentTitle")}
                >
                  <MIcon name="delete_outline" size={15} />
                </button>
              </div>
            ))}
          </div>
        )}
        <FileDropzone
          multiple
          accept={[...ATTACHMENT_EXTS].join(",")}
          disabled={attachBusy || busy || shownAttachments.length >= ATTACHMENT_MAX_COUNT}
          uploading={uploadProgress !== null}
          progress={uploadProgress}
          hint={`${t("TemplateFormDialog.attachmentHint")}${isEdit ? "" : t("TemplateFormDialog.attachmentHintCreateSuffix")}`}
          onFiles={handleAttachmentFiles}
        />
      </div>
    </Modal>
  );
}
