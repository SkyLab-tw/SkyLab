import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./AdminPage.module.scss";
import MIcon from "../../../components/MIcon";
import Modal from "../../../components/Modal/Modal";
import Collapse from "../../../components/Collapse/Collapse";
import BreakAtSign from "../../../components/BreakAtSign/BreakAtSign";
import Disclosure from "../../../components/Disclosure/Disclosure";
import LimitField from "../../../components/LimitField/LimitField";
import LoadingState from "../../../components/LoadingState/LoadingState";
import ErrorState from "../../../components/ErrorState/ErrorState";
import SharedEmptyState from "../../../components/EmptyState/EmptyState";
import { useAuth } from "../../../contexts/AuthContext";
import { useToast } from "../../../hooks/useToast";
import { useTrashedToast } from "../../../hooks/useTrashedToast";
import { useLoadError, useLoadFailureMessage, useQueryErrorEffect, useQueryView } from "../../../hooks/useQueryLoadState";
import useDialogPresence from "../../../hooks/useDialogPresence";
import usePersistedGroupExpansion from "../../../hooks/usePersistedGroupExpansion";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { UsersService } from "../../../services/users";
import { UserGroupsService } from "../../../services/userGroups";
import {
  useAllUsersQuery,
  usePendingRegistrationsQuery,
  useRegistrationPolicyQuery,
  useUserCacheUpdater,
} from "../../../queries/users";
import { LIST_REFRESH_INTERVAL } from "../../../queries/queryClient";
import { useGlobalQuotaQuery } from "../../../queries/quotas";
import { useUserGroupCacheUpdater, useUserGroupMembersQuery, useUserGroupsQuery } from "../../../queries/userGroups";
import PageHeader from "../../../components/PageHeader/PageHeader";
import PasswordInput from "../../../components/PasswordInput/PasswordInput";
import PasswordRules from "../../../components/PasswordRules/PasswordRules";
import DataToolbar from "../../../components/DataToolbar/DataToolbar";
import BatchBar, { BatchAction, BatchDivider } from "../../../components/DataToolbar/BatchBar";
import SelectCheckbox from "../../../components/DataToolbar/SelectCheckbox";
import ToolbarSearch from "../../../components/DataToolbar/ToolbarSearch";
import useRowSelection from "../../../hooks/useRowSelection";
import Pagination from "../../../components/Pagination/Pagination";
import { formatDate } from "../../../utils/formatDate";
import { joinList } from "../../../utils/joinList";
import { isPasswordStrong } from "../../../utils/passwordPolicy";
import { runBatch } from "../../../utils/runBatch";
import { GroupManagerDialog, GroupPickDialog } from "./UserGroupDialogs";
import RegistrationSettingsDialog from "./RegistrationSettingsDialog";

const ROLE_ICONS = {
  student: "school",
  teacher: "co_present",
  admin: "admin_panel_settings",
};

const ROLE_LABEL_KEYS = {
  student: "AdminPage.roleStudent",
  teacher: "AdminPage.roleTeacher",
  admin: "AdminPage.roleAdmin",
};

/* 不認得的角色，徽章與搜尋都當成學生 */
function roleKey(role) {
  return role in ROLE_LABEL_KEYS ? role : "student";
}

/**
 * 搜尋比對的是畫面上看得到的字：姓名、Email 與角色徽章上的名稱（目前語言的文字），
 * 不是 API 的英文角色代碼。keyword 要先轉小寫。
 */
export function userMatchesKeyword(user, keyword, roleLabel) {
  return [user.email, user.full_name, roleLabel]
    .filter(Boolean)
    .some((value) => String(value).toLowerCase().includes(keyword));
}

const PAGE_SIZE = 50;
/* 批量確認框裡最多列出幾位的名字，其餘寫「等 N 位」 */
const BATCH_NAME_PREVIEW = 5;

const EMPTY = Object.freeze([]);

/* AI API 額度的個人覆寫（每分鐘點數、同時進行數）。表單值跟資源政策頁的 LimitField 同一套：
   "" = 留空＝依預設（API null）、0 = 無限制、正整數 = 這個人自己的上限 */
const AI_OVERRIDE_FIELDS = ["ai_rpm_override", "ai_max_in_progress_override"];

function initialForm(user = null) {
  return {
    email: user?.email ?? "",
    full_name: user?.full_name ?? "",
    password: "",
    role: user?.role ?? "student",
    is_active: user?.is_active ?? true,
    totp_required: user?.totp_required ?? false,
    ai_rpm_override: user?.ai_rpm_override ?? "",
    ai_max_in_progress_override: user?.ai_max_in_progress_override ?? "",
  };
}

/** 表單的覆寫欄位 → API 值：留空 = null（依預設）、0 = 無限制 */
function overrideValue(raw) {
  const text = String(raw ?? "").trim();
  return text === "" ? null : Number(text);
}

/** 有沒有任何 AI API 額度的個人覆寫 */
function hasAiOverride(values) {
  return AI_OVERRIDE_FIELDS.some((field) => overrideValue(values?.[field]) !== null);
}

/**
 * AI API 額度覆寫的摘要（清單那一列的標記、編輯視窗收合列右側共用）：
 * 「60 點/分・同時無限制」，只列有覆寫的那一項；都依預設回空字串
 */
export function aiOverrideSummary(values, t) {
  const rpm = overrideValue(values?.ai_rpm_override);
  const inProgress = overrideValue(values?.ai_max_in_progress_override);
  const parts = [];
  if (rpm !== null) {
    parts.push(rpm === 0 ? t("AdminPage.aiSummaryRpmUnlimited") : t("AdminPage.aiSummaryRpm", { value: rpm }));
  }
  if (inProgress !== null) {
    parts.push(inProgress === 0
      ? t("AdminPage.aiSummaryInProgressUnlimited")
      : t("AdminPage.aiSummaryInProgress", { value: inProgress }));
  }
  return parts.join(t("AdminPage.aiSummaryJoin"));
}

function userDisplayName(user) {
  return user.full_name || user.email;
}

/**
 * 批量啟用／停用的適用對象：啟用狀態要跟目標不同；啟用只送已核准的帳號，
 * 待驗證、待審核與已拒絕的帳號後端一律拒絕啟用，送了必定失敗
 */
export function batchActiveTargets(users, active) {
  return users.filter((item) => item.is_active !== active
    && (!active || (item.registration_status ?? "approved") === "approved"));
}

function EmptyState({ hasQuery, onClearSearch, onCreate }) {
  const { t } = useTranslation("system");
  return (
    <SharedEmptyState
      icon={hasQuery ? "search_off" : "manage_accounts"}
      title={hasQuery ? t("AdminPage.emptyNoResult") : t("AdminPage.emptyNone")}
      action={hasQuery
        ? <button type="button" className={styles.btnSecondary} onClick={onClearSearch}><MIcon name="search_off" size={16} />{t("EmptyState.clearSearch", { ns: "common" })}</button>
        : <button type="button" className={styles.btnPrimary} onClick={onCreate}><MIcon name="person_add" size={16} />{t("AdminPage.addUser")}</button>}
    />
  );
}

/**
 * 使用者表單 → API payload。
 * 編輯自己的帳號時不送 role／is_active：比照不能刪除自己，避免管理員把自己停用或降級而被鎖在外面
 * （後端 PATCH 是部分更新，沒送的欄位維持原值）。
 * 編輯既有使用者時只送和開啟視窗當下的 user 不同的欄位：沒改過的欄位不送，
 * 不只避免把別人剛改過的值蓋回去，也避免未改的信箱（例如 LDAP 的 *.local）
 * 因為後端信箱格式驗證而讓整個儲存失敗。新增時 user 為 null，照舊送全部欄位。
 */
export function buildUserPayload(form, { isLdap = false, isSelf = false, user = null } = {}) {
  const payload = {};
  const email = form.email.trim();
  const fullName = form.full_name.trim() || null;
  if (!user) {
    if (!isSelf) payload.email = email;
    payload.full_name = fullName;
    payload.totp_required = form.totp_required;
    if (!isSelf) {
      payload.role = form.role;
      payload.is_active = form.is_active;
    }
  } else {
    /* 編輯自己時不送 Email：信箱是登入帳號與密碼重設收件地址，
       要走帳號設定的驗證流程（後端也會擋） */
    if (!isSelf && email !== user.email) payload.email = email;
    if (fullName !== (user.full_name?.trim() || null)) payload.full_name = fullName;
    if (form.totp_required !== user.totp_required) payload.totp_required = form.totp_required;
    if (!isSelf) {
      if (form.role !== user.role) payload.role = form.role;
      if (form.is_active !== user.is_active) payload.is_active = form.is_active;
    }
  }
  /* 編輯自己時不送密碼：自助改密碼要走帳號設定輸入目前密碼，
     管理端點改自己密碼會繞過原密碼檢查（後端也擋） */
  if (!isLdap && !isSelf && form.password.trim()) payload.password = form.password;
  /* AI API 額度覆寫（只在編輯時）：有改才送；null = 回到預設、0 = 無限制。
     管理員本來就不受限、欄位也不顯示，角色是管理者時不送 */
  if (user && form.role !== "admin") {
    for (const field of AI_OVERRIDE_FIELDS) {
      const next = overrideValue(form[field]);
      if (next !== (user[field] ?? null)) payload[field] = next;
    }
  }
  return payload;
}

/**
 * 編輯視窗的「AI API 額度」：收合在最下面（多數人都依預設），這個人有覆寫時一打開就展開，
 * 收合列右側寫目前的覆寫摘要。欄位同資源政策頁（LimitField：數字＋「無限制」），留空＝依預設，
 * 提示字寫出留空時實際套用的值（每分鐘點數跟著表單裡選的角色，同時進行數是全域預設）。
 * 管理員不受限，角色是管理者時整塊不顯示（由呼叫端決定）。
 */
function AiQuotaSection({ form, setField, expandSignal = 0 }) {
  const { t } = useTranslation("system");
  const { data: quotaDefaults } = useGlobalQuotaQuery();
  /* 出現當下有覆寫就展開：剛打開視窗時看帳號原本的值；角色切去管理者再切回來時看表單裡已填的值 */
  const [initiallyOpen] = useState(() => hasAiOverride(form));

  /* 依預設的說明：「依角色預設（20）」；預設是 0 寫「無限制」；預設還沒載到就只寫「依角色預設」 */
  const defaultHint = (key, value) => {
    if (value == null) return t(`${key}Plain`);
    return t(key, { value: Number(value) === 0 ? t("QuotasTab.unlimited") : value });
  };
  const roleDefault = quotaDefaults?.[form.role === "teacher" ? "ai_rpm_teacher" : "ai_rpm_student"];
  const fields = [
    {
      key: "ai_rpm_override",
      label: t("AdminPage.fieldAiRpm"),
      min: 1,
      max: 1000,
      fallback: "",
      unit: t("AdminPage.aiRpmUnit"),
      placeholder: defaultHint("AdminPage.aiRpmDefault", roleDefault),
      hint: t("AdminPage.fieldAiRpmHint"),
    },
    {
      key: "ai_max_in_progress_override",
      label: t("AdminPage.fieldAiInProgress"),
      min: 1,
      fallback: "",
      unit: t("AdminPage.aiInProgressUnit"),
      placeholder: defaultHint("AdminPage.aiInProgressDefault", quotaDefaults?.ai_max_in_progress),
      hint: t("AdminPage.fieldAiInProgressHint"),
    },
  ];

  return (
    <Disclosure
      /* 收合時欄位仍掛著但 inert，瀏覽器無法聚焦提示無效欄位；父層在 onInvalid 時
         遞增 expandSignal，這裡換 key 讓 Disclosure 重新掛載並以 defaultOpen 展開 */
      key={expandSignal}
      icon="speed"
      label={t("AdminPage.aiQuotaSection")}
      meta={aiOverrideSummary(form, t) || t("AdminPage.aiQuotaAllDefault")}
      defaultOpen={initiallyOpen || expandSignal > 0}
      bodyClassName={styles.formGrid}
      data-guide="admin-user-ai-quota"
    >
      {fields.map((field) => (
        <LimitField
          key={field.key}
          idPrefix="admin-user"
          field={field}
          value={form[field.key]}
          onChange={(value) => setField(field.key, value)}
        />
      ))}
    </Disclosure>
  );
}

function UserModal({ mode, user, isSelf = false, loading, closing = false, onClose, onSubmit, onResetTotp }) {
  const { t } = useTranslation("system");
  const [form, setForm] = useState(() => initialForm(user));
  const isEdit = mode === "edit";
  const [resettingTotp, setResettingTotp] = useState(false);
  /* 送出時密碼不合複雜度規則：規則清單把未滿足的項目標紅 */
  const [rulesFlagged, setRulesFlagged] = useState(false);
  /* AI 額度收合區內有無效欄位時遞增，強制展開並提示該欄位（見 onInvalidCapture） */
  const [aiQuotaExpandSignal, setAiQuotaExpandSignal] = useState(0);
  const formRef = useRef(null);

  /* 展開後 inert 已移除，等重新渲染完成再提示第一個無效的額度欄位。
     用 validity 判斷而不呼叫 checkValidity：後者會再觸發 invalid 事件；此時欄位已不是 inert，
     onInvalidCapture 只處理收合中的欄位，reportValidity 觸發的事件因此不會再展開 */
  useEffect(() => {
    if (!aiQuotaExpandSignal) return;
    const invalid = [...(formRef.current?.querySelectorAll(
      "#admin-user-ai_rpm_override, #admin-user-ai_max_in_progress_override",
    ) ?? [])].find((el) => el.validity && !el.validity.valid);
    invalid?.reportValidity?.();
  }, [aiQuotaExpandSignal]);

  /* 手機遺失救援：解除對方的兩步驟驗證，對方既有登入全部失效、下次登入只需密碼 */
  async function handleResetTotp() {
    setResettingTotp(true);
    try {
      await onResetTotp(user);
    } finally {
      setResettingTotp(false);
    }
  }
  /* LDAP 帳號的密碼歸目錄管：本地密碼欄位鎖住（後端也會擋），稽核 #9 */
  const isLdap = isEdit && user?.auth_source === "ldap";
  const ROLE_OPTIONS = [
    { value: "student", label: t("AdminPage.roleStudent") },
    { value: "teacher", label: t("AdminPage.roleTeacher") },
    { value: "admin", label: t("AdminPage.roleAdmin") },
  ];

  function setField(name, value) {
    setForm((prev) => ({ ...prev, [name]: value }));
  }

  function submit(e) {
    e.preventDefault();
    const payload = buildUserPayload(form, {
      isLdap,
      isSelf: isEdit && isSelf,
      user: isEdit ? user : null,
    });
    /* 編輯時密碼留空＝不變更，payload 不帶 password 就不檢查 */
    if (payload.password !== undefined && !isPasswordStrong(payload.password)) {
      setRulesFlagged(true);
      return;
    }
    onSubmit(payload);
  }

  /* 外框（遮罩、標題列、Esc、焦點、捲動鎖）交給共用 Modal；送出中 Esc／點遮罩／× 都不關。
     invalid 事件不冒泡、收合區又 inert，用 capture 接住額度欄位的無效提示並展開該區塊 */
  return (
    <Modal
      as="form"
      ref={formRef}
      onSubmit={submit}
      onInvalidCapture={(event) => {
        if (event.target?.closest?.("[inert]")) {
          /* 延後到瀏覽器這輪驗證結束之後再展開：驗證途中同步換 key 會把無效欄位移出表單，
             瀏覽器就當成沒有無效欄位而送出。展開後欄位不再 inert，這裡也不再處理 */
          setTimeout(() => setAiQuotaExpandSignal((value) => value + 1), 0);
        }
      }}
      closing={closing}
      onClose={onClose}
      busy={loading}
      closeButton
      size="md"
      closeProps={{ "data-guide": "admin-user-modal-close" }}
      title={isEdit ? t("AdminPage.modalEditTitle") : t("AdminPage.modalCreateTitle")}
      actions={
        <>
          <button type="button" className={styles.btnSecondary} onClick={onClose} disabled={loading}>
            {t("AdminPage.cancel")}
          </button>
          <button type="submit" className={styles.btnPrimary} disabled={loading}>
            {loading ? t("AdminPage.saving") : t("AdminPage.save")}
          </button>
        </>
      }
    >
      <div className={styles.formGrid}>
        <label className={styles.field}>
          <span>Email</span>
          <input
            type="email"
            value={form.email}
            onChange={(e) => setField("email", e.target.value)}
            required
            maxLength={255}
            disabled={isEdit && isSelf}
            title={isEdit && isSelf ? t("AdminPage.selfEmailLockedHint") : undefined}
          />
        </label>

        <label className={styles.field}>
          <span>{t("AdminPage.fieldName")}</span>
          <input
            value={form.full_name}
            onChange={(e) => setField("full_name", e.target.value)}
            maxLength={255}
            placeholder={t("AdminPage.fieldNameOptional")}
          />
        </label>

        <label className={styles.field}>
          <span>{isEdit ? t("AdminPage.fieldNewPassword") : t("AdminPage.fieldPassword")}</span>
          <PasswordInput
            value={form.password}
            onChange={(e) => setField("password", e.target.value)}
            maxLength={128}
            required={!isEdit}
            disabled={isLdap || (isEdit && isSelf)}
            placeholder={
              isLdap
                ? t("AdminPage.ldapManagedPlaceholder")
                : isEdit ? t("AdminPage.passwordUnchangedHint") : t("AdminPage.passwordPlaceholder")
            }
          />
          {isLdap && <em className={styles.fieldHint}>{t("AdminPage.ldapManagedHint")}</em>}
          {!isLdap && (!isEdit || form.password) && (
            <PasswordRules password={form.password} invalid={rulesFlagged} />
          )}
        </label>

        <label className={styles.field}>
          <span>{t("AdminPage.fieldRole")}</span>
          <select
            value={form.role}
            onChange={(e) => setField("role", e.target.value)}
            disabled={isEdit && isSelf}
            title={isEdit && isSelf ? t("AdminPage.selfEditLockedHint") : undefined}
          >
            {ROLE_OPTIONS.map((role) => (
              <option key={role.value} value={role.value}>{role.label}</option>
            ))}
          </select>
        </label>

      </div>

      <div className={styles.toggleGrid} data-guide="admin-user-security">
        <label
          className={styles.checkRow}
          title={isEdit && isSelf ? t("AdminPage.selfEditLockedHint") : undefined}
        >
          <input
            type="checkbox"
            checked={form.is_active}
            onChange={(e) => setField("is_active", e.target.checked)}
            disabled={isEdit && (isSelf || user?.registration_status !== "approved")}
          />
          <span>{t("AdminPage.fieldActive")}</span>
        </label>
        <label className={styles.checkRow} title={t("AdminPage.fieldTotpRequiredHint")}>
          <input
            type="checkbox"
            checked={form.totp_required}
            onChange={(e) => setField("totp_required", e.target.checked)}
          />
          <span>{t("AdminPage.fieldTotpRequired")}</span>
        </label>
      </div>
      {form.totp_required && (
        <em className={styles.fieldHint}>{t("AdminPage.fieldTotpRequiredHint")}</em>
      )}
      {isEdit && isSelf && (
        <em className={styles.fieldHint}>{t("AdminPage.selfEditLockedHint")}</em>
      )}
      {isEdit && user?.registration_status !== "approved" && (
        <em className={styles.fieldHint}>{t("AdminPage.registrationActivationHint")}</em>
      )}

      {isEdit && (
        <div className={styles.totpRow}>
          <div className={styles.totpRowText}>
            <strong>{t("AdminPage.totpLabel")}</strong>
            <span>
              {user?.totp_enabled ? t("AdminPage.totpStatusOn") : t("AdminPage.totpStatusOff")}
            </span>
          </div>
          {user?.totp_enabled && !isSelf && (
            <button
              type="button"
              className={styles.btnSecondary}
              onClick={handleResetTotp}
              disabled={loading || resettingTotp}
            >
              <MIcon name="phonelink_erase" size={16} />
              {resettingTotp ? t("AdminPage.totpResetting") : t("AdminPage.totpReset")}
            </button>
          )}
        </div>
      )}

      {isEdit && form.role !== "admin" && (
        <AiQuotaSection form={form} setField={setField} expandSignal={aiQuotaExpandSignal} />
      )}
    </Modal>
  );
}

function UserRow({ user, currentUserId, selected = false, selecting = false, onToggleSelect, onRowClick, onEdit, onDelete, onRestoreRejected }) {
  const { t } = useTranslation("system");
  const shownRole = roleKey(user.role);
  const role = { label: t(ROLE_LABEL_KEYS[shownRole]), icon: ROLE_ICONS[shownRole] };
  const isSelf = user.id === currentUserId;

  return (
    /* 勾選狀態下點整列也是勾選（編輯、刪除鈕照舊） */
    <div
      className={`${styles.row} ${selected ? styles.rowSelected : ""} ${selecting && !isSelf ? styles.rowSelectMode : ""}`}
      onClick={(event) => onRowClick?.(user.id, event)}
      data-guide="admin-user-row"
    >
      {/* 自己不能勾（不能停用自己），格子照留，頭像才對得齊 */}
      <div className={styles.rowCheck}>
        {!isSelf && (
          <SelectCheckbox
            checked={selected}
            onToggle={(shiftKey) => onToggleSelect(user.id, shiftKey)}
            ariaLabel={t("AdminPage.selectRowAria", { name: userDisplayName(user) })}
          />
        )}
      </div>
      <div className={styles.rowAvatar}>{userDisplayName(user).slice(0, 1).toUpperCase()}</div>
      <div className={styles.rowMain}>
        {/* 名字＋標記：放不下時標記整顆換到下一行，不跟名字一起被截 */}
        <span className={styles.rowName}>
          <span className={styles.rowNameText}>{userDisplayName(user)}</span>
          {user.auth_source === "ldap" && (
            <span className={styles.ldapTag} title={t("AdminPage.ldapManagedHint")}>LDAP</span>
          )}
          {user.totp_enabled && (
            <span className={styles.ldapTag} title={t("AdminPage.totpEnabledHint")}>2FA</span>
          )}
          {user.role !== "admin" && hasAiOverride(user) && (
            <span className={styles.ldapTag} title={t("AdminPage.aiOverrideTagHint")}>
              {t("AdminPage.aiOverrideTag", { summary: aiOverrideSummary(user, t) })}
            </span>
          )}
        </span>
        <span className={styles.rowMeta}><BreakAtSign text={user.email} /></span>
      </div>
      {/* 角色＋狀態徽章包一層：手機卡片時兩顆跟操作鈕排在最下面一行，建立日期接在信箱下面 */}
      <div className={styles.rowTags}>
        <span className={styles.rowBadges}>
          <span className={`${styles.badge} ${styles[`badge_${user.role}`]}`}>
            <MIcon name={role.icon} size={13} />
            {role.label}
          </span>
          <span className={`${styles.statusBadge} ${user.is_active ? styles.statusActive : styles.statusInactive}`}>
            {user.registration_status === "pending_email"
              ? t("AdminPage.statusPendingEmail")
              : user.registration_status === "pending_review"
                ? t("AdminPage.statusPendingReview")
                : user.registration_status === "rejected"
                  ? t("AdminPage.statusRejected")
                  : user.is_active ? t("AdminPage.statusActive") : t("AdminPage.statusInactive")}
          </span>
        </span>
        <span className={styles.createdAt}>{t("AdminPage.createdOn", { date: formatDate(user.created_at) })}</span>
      </div>
      <div className={styles.rowActions}>
        {user.registration_status === "rejected" && onRestoreRejected && (
          <button type="button" className={styles.actionBtn} title={t("AdminPage.restoreRejectedTitle")} onClick={() => onRestoreRejected(user)}>
            <MIcon name="check" size={16} />
          </button>
        )}
        <button type="button" className={styles.actionBtn} title={t("AdminPage.editTitle")} onClick={() => onEdit(user)} data-guide="admin-user-edit">
          <MIcon name="edit" size={16} />
        </button>
        <button
          type="button"
          className={styles.actionBtnDanger}
          title={isSelf ? t("AdminPage.deleteSelfTitle") : t("AdminPage.deleteTitle")}
          disabled={isSelf}
          onClick={() => onDelete(user)}
        >
          <MIcon name="delete" size={16} />
        </button>
      </div>
    </div>
  );
}

export default function AdminPage() {
  const { t } = useTranslation("system");
  const { user: currentUser, updateUser } = useAuth();
  const toast = useToast();
  const trashedToast = useTrashedToast();
  const confirm = useConfirm();
  const [policySaving, setPolicySaving] = useState(false);
  /* 註冊設定對話框：開著時存的是開啟序號（0＝關），當 key 用——離場動畫還沒播完就再開，
     才會換一個新草稿，不沿用上次沒存的修改（同 UserModal 的 modalSeq） */
  const [registrationSettingsSeq, setRegistrationSettingsSeq] = useState(0);
  const registrationSettingsPresence = useDialogPresence(registrationSettingsSeq);
  const registrationSettingsOpenCount = useRef(0);
  const openRegistrationSettings = () => {
    registrationSettingsOpenCount.current += 1;
    setRegistrationSettingsSeq(registrationSettingsOpenCount.current);
  };
  const [reviewingId, setReviewingId] = useState(null);
  const [query, setQuery] = useState("");
  const [saving, setSaving] = useState(false);
  const [modal, setModal] = useState(null);
  const modalPresence  = useDialogPresence(modal);
  /* 每次開啟給一個遞增序號當 UserModal 的 key：關閉的離場動畫（150ms）還沒播完就再開，
     presence 會沿用同一個元件實例，上一次填的表單就殘留（2026-11-06 ntub 實測） */
  const modalSeq = useRef(0);
  const openModal = (next) => {
    modalSeq.current += 1;
    setModal({ ...next, seq: modalSeq.current });
  };

  /* 使用者清單、註冊政策與待審核註冊走 TanStack Query：背景 30 秒刷新、分頁隱藏時暫停。
     service 逐頁取回全部使用者（原本寫死 limit 100，第 101 位之後在這頁根本管不到）；
     清單改由前端分頁呈現，搜尋因此能掃到全部帳號。
     較早送出卻較晚回來的舊清單由 Query 作廢（新的重抓會取消舊的），
     增刪改經 useUserCacheUpdater 就地寫入，寫入前先取消還在路上的刷新 */
  const usersQuery = useAllUsersQuery();
  const pendingQuery = usePendingRegistrationsQuery();
  /* 跟著清單一起背景刷新；正在改的草稿在對話框裡，刷新不會蓋掉 */
  const policyQuery = useRegistrationPolicyQuery({ refetchInterval: LIST_REFRESH_INTERVAL });
  const userCache = useUserCacheUpdater();
  /* listAll 回 { data, count, truncated }：截斷時仍顯示已載入的帳號，
     搜尋與統計只涵蓋這份清單，上面固定提示不完整 */
  const users = usersQuery.data?.data ?? EMPTY;
  const usersTruncated = usersQuery.data?.truncated === true;
  const usersTotal = typeof usersQuery.data?.count === "number" ? usersQuery.data.count : users.length;
  const registrationPolicy = policyQuery.data ?? null;
  const pendingRegistrations = pendingQuery.data?.data ?? EMPTY;
  /* 待審核註冊平常不必看：預設收起，標題上的人數就夠提醒。開合記在本機，
     使用者展開過之後，重整或下次回來維持上次的選擇 */
  const [pendingOpen, togglePendingOpen] = usePersistedGroupExpansion("admin", "pending-registrations", { defaultExpanded: false });
  /* 首載失敗看 useQueryView／useLoadError：沒資料時 v5 每次重抓都把 status 改回 pending、清掉 error，
     直接看 isError 會在每次背景重試時閃回整頁載入中、重跳同一則 toast；依訊息字串觸發，同一串失敗只提示一次。
     已有資料時背景刷新失敗也用同一支訊息提示一次（沿用舊資料，但要讓人知道清單可能不完整） */
  const usersView = useQueryView(usersQuery);
  const loading = usersView.loading;
  /* 已有舊資料時背景刷新失敗也要提示：清單可能是截斷或過期的，
     搜尋查無此人時管理員至少知道清單不完整（首載失敗仍走錯誤畫面） */
  const usersLoadErrorMessage = useLoadFailureMessage(
    usersQuery, t("Error.generic", { ns: "common" }),
  );
  useEffect(() => {
    if (usersLoadErrorMessage) toast.error(usersLoadErrorMessage);
  }, [usersLoadErrorMessage, toast]);
  const policyLoadError = useLoadError(policyQuery).error;
  /* 待審核清單的載入／錯誤狀態：沒資料時標題不寫人數、展開顯示錯誤與重試，
     不要跟「真的沒有待審核帳號」混在一起 */
  const pendingView = useQueryView(pendingQuery);
  const pendingLoadError = pendingView.error;
  const registrationLoadError = policyLoadError ?? pendingLoadError;
  const registrationLoadErrorMessage = registrationLoadError
    ? registrationLoadError?.message ?? t("AdminPage.registrationLoadFailed")
    : null;
  useEffect(() => {
    if (registrationLoadErrorMessage) toast.error(registrationLoadErrorMessage);
  }, [registrationLoadErrorMessage, toast]);

  /* 群組（例如一個班）：篩選選單、群組管理對話框、批量加入／移出共用同一份清單，跟著使用者清單一起背景刷新 */
  const groupsQuery = useUserGroupsQuery({ refetchInterval: LIST_REFRESH_INTERVAL });
  const groupCache = useUserGroupCacheUpdater();
  const groups = groupsQuery.data ?? EMPTY;
  const groupsLoadError = useLoadError(groupsQuery).error;
  const groupsLoadErrorMessage = groupsLoadError
    ? groupsLoadError?.message ?? t("UserGroups.loadFailed")
    : null;
  useEffect(() => {
    if (groupsLoadErrorMessage) toast.error(groupsLoadErrorMessage);
  }, [groupsLoadErrorMessage, toast]);
  const [groupFilter, setGroupFilter] = useState("");
  /* 篩選中的群組被刪掉了（自己或別的管理員刪的）：清單回來後就當作沒選，回到全部使用者 */
  const activeGroupId = groupsQuery.data && !groups.some((group) => group.id === groupFilter) ? "" : groupFilter;
  const membersQuery = useUserGroupMembersQuery(activeGroupId);
  useQueryErrorEffect(membersQuery, (err) => {
    toast.error(err?.message ?? t("UserGroups.loadFailed"));
    /* 背景重抓失敗時手上還有舊成員清單：只提示、保留篩選；只有首次載入就失敗時才回到全部 */
    if (membersQuery.data === undefined) setGroupFilter("");
  });
  const [showGroupManager, setShowGroupManager] = useState(false);
  const groupManagerPresence = useDialogPresence(showGroupManager);
  const [groupPick, setGroupPick] = useState(null); // { mode: "add" | "remove", count }
  const groupPickPresence = useDialogPresence(groupPick);
  const [groupSaving, setGroupSaving] = useState(false);

  /* 對話框送出的欄位疊在最新的政策上（背景刷新可能已帶回別的管理員改的值），成功才關閉；
     失敗時對話框與草稿都留著，改一改可以直接再存 */
  async function saveRegistrationPolicy(patch) {
    if (!registrationPolicy || policySaving) return;
    setPolicySaving(true);
    try {
      const saved = await UsersService.saveRegistrationPolicy({ ...registrationPolicy, ...patch });
      await userCache.setRegistrationPolicy(saved);
      toast.success(t("AdminPage.registrationSettingsSaved"));
      setRegistrationSettingsSeq(0);
    } catch (err) {
      toast.error(err?.message ?? t("AdminPage.toastSaveFailed"));
    } finally {
      setPolicySaving(false);
    }
  }

  async function reviewRegistration(user, approve) {
    if (reviewingId) return;
    setReviewingId(user.id);
    try {
      const updated = await UsersService.reviewRegistration(user.id, approve);
      await Promise.all([userCache.removePendingRegistration(user.id), userCache.update(updated)]);
      toast.success(t(approve ? "AdminPage.registrationApproved" : "AdminPage.registrationRejected"));
    } catch (err) {
      toast.error(err?.message ?? t("AdminPage.toastSaveFailed"));
    } finally {
      setReviewingId(null);
    }
  }

  /* 拒絕後帳號無法登入、同一個 Email 也不能再註冊，之後只能由管理員
     在使用者清單重新核准：按鈕緊鄰核准，誤按代價高，先用危險確認框講清楚 */
  async function handleRejectRegistration(user) {
    const ok = await confirm({
      title: t("AdminPage.rejectRegistrationTitle", { name: userDisplayName(user) }),
      message: t("AdminPage.rejectRegistrationConfirm", { name: userDisplayName(user) }),
      confirmText: t("AdminPage.rejectRegistration"),
      danger: true,
    });
    if (!ok) return;
    await reviewRegistration(user, false);
  }

  const memberData = membersQuery.data;
  const visibleUsers = useMemo(() => {
    const keyword = query.trim().toLowerCase();
    /* 選了群組但成員還沒載回來時先顯示空清單，不要閃一下全部使用者 */
    const memberIds = activeGroupId ? new Set((memberData ?? EMPTY).map((member) => member.id)) : null;
    if (!keyword && !memberIds) return users;
    return users.filter((item) =>
      (!memberIds || memberIds.has(item.id))
      && (!keyword || userMatchesKeyword(item, keyword, t(ROLE_LABEL_KEYS[roleKey(item.role)]))),
    );
  }, [query, users, activeGroupId, memberData, t]);

  /* 前端分頁：搜尋過濾後再切頁；條件一改就回到第一頁 */
  const [page, setPage] = useState(0);
  useEffect(() => { setPage(0); }, [query, activeGroupId]);
  const totalPages = Math.max(1, Math.ceil(visibleUsers.length / PAGE_SIZE));
  /* 背景刷新後人數變少時 page 可能超出範圍，切片、頁碼與按鈕停用一律用夾過的值 */
  const safePage = Math.min(page, totalPages - 1);
  const pagedUsers = useMemo(
    () => visibleUsers.slice(safePage * PAGE_SIZE, (safePage + 1) * PAGE_SIZE),
    [visibleUsers, safePage],
  );

  const stats = useMemo(() => ({
    active: users.filter((item) => item.is_active).length,
    admins: users.filter((item) => item.role === "admin").length,
    teachers: users.filter((item) => item.role === "teacher").length,
  }), [users]);

  /* 批量停用／啟用：只勾得到這一頁、不是自己的帳號；翻頁或搜尋換了，看不到的自動取消勾選 */
  const selection = useRowSelection(
    pagedUsers.filter((item) => item.id !== currentUser?.id).map((item) => item.id),
  );
  const selectedUsers = pagedUsers.filter((item) => selection.isSelected(item.id));
  const [batchProgress, setBatchProgress] = useState(null); // { label, done, total }

  /* 停用只送啟用中的、啟用只送停用中的已核准帳號；不適用的略過 */
  const batchTargets = (active) => batchActiveTargets(selectedUsers, active);

  function batchHint(active) {
    const n = batchTargets(active).length;
    if (n === 0) return t("AdminPage.batchNotApplicable");
    return n < selectedUsers.length
      ? t("AdminPage.batchApplicableHint", { count: n, skipped: selectedUsers.length - n })
      : undefined;
  }

  async function runBatchActive(active) {
    const targets = batchTargets(active);
    if (!targets.length || batchProgress) return;
    const label = active ? t("AdminPage.batchEnable") : t("AdminPage.batchDisable");
    /* 停用會讓對方登不進來：先確認並列出名字（最多 5 位） */
    if (!active) {
      const names = targets.map(userDisplayName);
      const rest = names.length - BATCH_NAME_PREVIEW;
      const ok = await confirm({
        title: t("AdminPage.batchDisableTitle", { count: targets.length }),
        message: `${t("AdminPage.batchDisableDesc")}\n${joinList(names.slice(0, BATCH_NAME_PREVIEW))}${rest > 0 ? ` ${t("AdminPage.batchNamesMore", { count: rest })}` : ""}`,
        confirmText: label,
        danger: true,
      });
      if (!ok) return;
    }
    setBatchProgress({ label, done: 0, total: targets.length });
    const res = await runBatch(targets, (item) => UsersService.update(item.id, { is_active: active }), {
      onProgress: ({ done, total }) => setBatchProgress((prev) => prev && { ...prev, done, total }),
    });
    await userCache.updateMany(res.results.filter((r) => r.ok && r.value).map((r) => r.value));
    if (res.failed === 0) {
      toast.success(t("AdminPage.batchDoneToast", { count: res.succeeded, label }));
    } else {
      const firstError = res.results.find((r) => !r.ok)?.error;
      toast.error(t("AdminPage.batchFailedKeptToast", { label, succeeded: res.succeeded, failed: res.failed })
        + (firstError?.message ? `\n${firstError.message}` : ""));
    }
    /* 成功的取消勾選，失敗的留著可以直接再試 */
    selection.replace(res.results.filter((r) => !r.ok).map((r) => r.item.id));
    setBatchProgress(null);
  }

  /* 批量刪除：規則同單筆刪除（帳號無法恢復、仍持有資源的後端會拒絕），逐筆呼叫同一支 API，
     先確認並列出名字（最多 5 位）；失敗的保留勾選，錯誤原因在 toast 裡講 */
  async function runBatchDelete() {
    const targets = selectedUsers;
    if (!targets.length || batchProgress) return;
    const label = t("AdminPage.delete");
    const names = targets.map(userDisplayName);
    const rest = names.length - BATCH_NAME_PREVIEW;
    const ok = await confirm({
      title: t("AdminPage.batchDeleteTitle", { count: targets.length }),
      message: `${t("AdminPage.batchDeleteDesc")}\n${joinList(names.slice(0, BATCH_NAME_PREVIEW))}${rest > 0 ? ` ${t("AdminPage.batchNamesMore", { count: rest })}` : ""}`,
      confirmText: label,
      danger: true,
    });
    if (!ok) return;
    setBatchProgress({ label, done: 0, total: targets.length });
    const res = await runBatch(targets, (item) => UsersService.delete(item.id), {
      onProgress: ({ done, total }) => setBatchProgress((prev) => prev && { ...prev, done, total }),
    });
    /* 成功的先就地拿掉，再整份重抓（刪帳號會連帶影響其他欄位與待審清單） */
    await userCache.removeMany(res.results.filter((r) => r.ok).map((r) => r.item.id));
    userCache.invalidate();
    groupCache.invalidate();
    const succeededItems = res.results.filter((r) => r.ok);
    if (succeededItems.length > 0) {
      trashedToast({ items: succeededItems.map((r) => ({ kind: "user", id: r.item.id })) });
    }
    if (res.failed > 0) {
      const lines = res.results
        .filter((r) => !r.ok)
        .map((r) => `${userDisplayName(r.item)}: ${r.error?.message || t("AdminPage.toastDeleteFailed")}`);
      toast.error(t("AdminPage.batchFailedKeptToast", { label, succeeded: res.succeeded, failed: res.failed }) + "\n" + lines.join("\n"));
    }
    selection.replace(res.results.filter((r) => !r.ok).map((r) => r.item.id));
    setBatchProgress(null);
  }

  async function submitGroupPick(group) {
    const ids = selectedUsers.map((item) => item.id);
    if (!ids.length || !groupPick || groupSaving) return;
    const isAdd = groupPick.mode === "add";
    setGroupSaving(true);
    try {
      const res = isAdd
        ? await UserGroupsService.addMembers(group.id, { userIds: ids })
        : await UserGroupsService.removeMembers(group.id, ids);
      toast.success(isAdd
        ? t("UserGroups.addedToast", { name: group.name, count: res.added })
        : t("UserGroups.removedToast", { name: group.name, count: res.removed }));
      setGroupPick(null);
      selection.clear();
      await groupCache.invalidate();
    } catch (err) {
      toast.error(err?.message ?? t("UserGroups.saveFailed"));
    } finally {
      setGroupSaving(false);
    }
  }

  async function handleSubmit(payload) {
    const submitted = modal;
    setSaving(true);
    try {
      if (submitted?.mode === "edit") {
        const updated = await UsersService.update(submitted.user.id, payload);
        await userCache.update(updated);
        /* 編輯自己時同步登入狀態：PATCH 回應不含 totp_setup_required（只有 /users/me 會算），
           不補上的話勾了強制兩步驟驗證後其他頁面會一路 403，直到自己重新整理才出現綁定畫面 */
        if (currentUser?.id && submitted.user.id === currentUser.id) {
          updateUser({
            ...updated,
            totp_setup_required: Boolean(updated.totp_required) && !updated.totp_enabled,
          });
        }
        toast.success(t("AdminPage.toastUpdated"));
      } else {
        const created = await UsersService.create(payload);
        await userCache.prepend(created);
        toast.success(t("AdminPage.toastCreated"));
      }
      /* 只關送出當下的那個視窗；回應期間若已換開別的視窗，不可把它連帶關掉 */
      setModal((prev) => (prev?.seq === submitted?.seq ? null : prev));
    } catch (err) {
      toast.error(err?.message ?? t("AdminPage.toastSaveFailed"));
    } finally {
      setSaving(false);
    }
  }

  /* 刪除確認走共用 useConfirm（樣式規範：勿自建本地 ConfirmModal），
     按下確認即關閉彈窗，結果以 toast 呈現 */
  async function handleDelete(user) {
    const ok = await confirm({
      title: t("AdminPage.deleteUserTitle"),
      message: t("AdminPage.deleteUserConfirm", { name: userDisplayName(user) }),
      confirmText: t("AdminPage.delete"),
      danger: true,
    });
    if (!ok) return;
    try {
      await UsersService.delete(user.id);
      await userCache.remove(user.id);
      groupCache.invalidate();
      trashedToast({ items: [{ kind: "user", id: user.id }], name: userDisplayName(user) });
    } catch (err) {
      toast.error(err?.message ?? t("AdminPage.toastDeleteFailed"));
    }
  }

  /* 重設兩步驟驗證：對方會被登出、下次登入不再要求驗證碼（走共用 useConfirm 確認） */
  async function handleResetTotp(user) {
    const ok = await confirm({
      title: t("AdminPage.totpResetTitle"),
      message: t("AdminPage.totpResetConfirm", { name: userDisplayName(user) }),
      confirmText: t("AdminPage.totpReset"),
      danger: true,
    });
    if (!ok) return;
    try {
      await UsersService.resetTotp(user.id);
      await userCache.patchUser(user.id, { totp_enabled: false });
      setModal((prev) =>
        prev?.user?.id === user.id ? { ...prev, user: { ...prev.user, totp_enabled: false } } : prev,
      );
      toast.success(t("AdminPage.toastTotpReset"));
    } catch (err) {
      toast.error(err?.message ?? t("AdminPage.toastTotpResetFailed"));
    }
  }

  return (
    <div className={styles.page}>
      <PageHeader title={t("AdminPage.pageTitle")}>
        <button type="button" className={styles.btnSecondary} data-guide="admin-groups" onClick={() => setShowGroupManager(true)}>
          <MIcon name="groups" size={16} />
          {t("UserGroups.manage")}
        </button>
        <button type="button" className={styles.btnPrimary} onClick={() => openModal({ mode: "create" })}>
          <MIcon name="person_add" size={16} />
          {t("AdminPage.addUser")}
        </button>
      </PageHeader>

      {/* 註冊設定平常不用動，收進對話框；開啟鈕放在待審核註冊的標題列，跟它管的審核放一起。
          整張卡點標題可收起（比照監控頁節點用量卡），收起時標題的筆數照樣看得到；設定鈕不跟著收 */}
      <section className={styles.registrationPanel} aria-label={t("AdminPage.pendingRegistrationsTitle")} data-guide="admin-pending">
        <div className={styles.panelHeader}>
          <h2>
            <button type="button" className={styles.panelToggle} aria-expanded={pendingOpen}
              aria-controls="admin-pending-list" onClick={togglePendingOpen}>
              {t("AdminPage.pendingRegistrationsTitle")}{pendingQuery.data !== undefined ? ` (${pendingRegistrations.length})` : ""}
              <MIcon name="expand_more" size={20} className={styles.panelChevron} />
            </button>
          </h2>
          <button type="button" className={styles.btnSecondary} data-guide="admin-registration"
            disabled={!registrationPolicy} onClick={openRegistrationSettings}>
            <MIcon name="settings" size={16} />
            {t("AdminPage.registrationSettingsTitle")}
          </button>
        </div>
        {/* 收合走共用 Collapse：高度與透明度一起過渡；gap 對應 .registrationPanel 的 16px，收起時不多留一段空白 */}
        <Collapse id="admin-pending-list" open={pendingOpen} gap={16} innerClassName={styles.pendingList}>
          {pendingLoadError ? (
            <ErrorState onRetry={() => pendingView.retry()} />
          ) : pendingQuery.data === undefined ? (
            <LoadingState />
          ) : pendingRegistrations.length === 0 ? (
            <p className={styles.registrationEmpty}>{t("AdminPage.noPendingRegistrations")}</p>
          ) : pendingRegistrations.map((item) => (
            <div className={styles.pendingRow} key={item.id}>
              <span><strong>{userDisplayName(item)}</strong><small>{item.email}</small></span>
              <div>
                <button type="button" className={styles.btnSecondary}
                  disabled={Boolean(reviewingId)} onClick={() => handleRejectRegistration(item)}>
                  {t("AdminPage.rejectRegistration")}
                </button>
                <button type="button" className={styles.btnPrimary}
                  disabled={Boolean(reviewingId)} onClick={() => reviewRegistration(item, true)}>
                  {t("AdminPage.approveRegistration")}
                </button>
              </div>
            </div>
          ))}
        </Collapse>
      </section>

      <div className={styles.summaryGrid} data-guide="admin-summary">
        <div className={styles.summaryItem}>
          <span>{t("AdminPage.statTotal")}</span>
          <strong>{usersQuery.data !== undefined ? users.length : "-"}</strong>
        </div>
        <div className={styles.summaryItem}>
          <span>{t("AdminPage.statActive")}</span>
          <strong>{usersQuery.data !== undefined ? stats.active : "-"}</strong>
        </div>
        <div className={styles.summaryItem}>
          <span>{t("AdminPage.statTeachers")}</span>
          <strong>{usersQuery.data !== undefined ? stats.teachers : "-"}</strong>
        </div>
        <div className={styles.summaryItem}>
          <span>{t("AdminPage.statAdmins")}</span>
          <strong>{usersQuery.data !== undefined ? stats.admins : "-"}</strong>
        </div>
      </div>

      {/* 截斷時固定提示在清單上方（不是會自動消失的 toast）：寫明已載入與總數，
          搜尋、統計與分頁都只涵蓋已載入的帳號 */}
      {usersTruncated && (
        <p
          role="status"
          style={{
            margin: 0,
            padding: "12px 16px",
            border: "1px solid var(--warning-border)",
            borderRadius: 8,
            background: "var(--warning-bg)",
            color: "var(--color-text-primary)",
            fontSize: 14,
            lineHeight: 1.5,
          }}
        >
          {t("users.listAllTruncated", { ns: "services", loaded: users.length, total: usersTotal })}
        </p>
      )}

      {/* 平常是搜尋；勾選後原地換成批量停用／啟用（同一個高度，清單不會跳） */}
      <DataToolbar
        selecting={selectedUsers.length > 0}
        batch={(
          <BatchBar
            countLabel={t("AdminPage.selectedCount", { count: selectedUsers.length })}
            onClear={selection.clear}
            selectAll={{
              checked: selection.allSelected,
              indeterminate: selection.someSelected,
              onToggle: selection.toggleAll,
            }}
            progress={batchProgress && {
              text: t("AdminPage.batchRunning", batchProgress),
              done: batchProgress.done,
              total: batchProgress.total,
            }}
          >
            <BatchAction
              icon="check_circle"
              label={t("AdminPage.batchEnable")}
              disabled={batchTargets(true).length === 0}
              title={batchHint(true)}
              onClick={() => runBatchActive(true)}
            />
            <BatchAction
              icon="block"
              label={t("AdminPage.batchDisable")}
              disabled={batchTargets(false).length === 0}
              title={batchHint(false)}
              onClick={() => runBatchActive(false)}
            />
            <BatchDivider />
            <BatchAction
              icon="group_add"
              label={t("UserGroups.batchAdd")}
              disabled={groups.length === 0}
              title={groups.length === 0 ? t("UserGroups.emptyCreateFirst") : undefined}
              onClick={() => setGroupPick({ mode: "add", count: selectedUsers.length })}
            />
            <BatchAction
              icon="group_remove"
              label={t("UserGroups.batchRemove")}
              disabled={groups.length === 0}
              title={groups.length === 0 ? t("UserGroups.emptyCreateFirst") : undefined}
              onClick={() => setGroupPick({ mode: "remove", count: selectedUsers.length })}
            />
            <BatchDivider />
            <BatchAction
              icon="delete"
              label={t("AdminPage.delete")}
              danger
              onClick={runBatchDelete}
            />
          </BatchBar>
        )}
      >
        {groups.length > 0 && (
          <select
            className={styles.groupFilter}
            value={activeGroupId}
            onChange={(event) => setGroupFilter(event.target.value)}
            aria-label={t("UserGroups.filterAria")}
            data-guide="admin-group-filter"
          >
            <option value="">{t("UserGroups.filterAll")}</option>
            {groups.map((group) => (
              <option key={group.id} value={group.id}>
                {t("UserGroups.filterOption", { name: group.name, count: group.member_count })}
              </option>
            ))}
          </select>
        )}
        <ToolbarSearch value={query} onChange={setQuery} placeholder={t("AdminPage.searchPlaceholder")} />
      </DataToolbar>

      <div className={styles.content}>
        {loading ? (
          <LoadingState fullPage text={t("AdminPage.loading")} />
        ) : usersView.error ? (
          <ErrorState onRetry={() => usersView.retry()} />
        ) : visibleUsers.length === 0 ? (
          <EmptyState hasQuery={Boolean(query.trim() || activeGroupId)} onClearSearch={() => { setQuery(""); setGroupFilter(""); }} onCreate={() => openModal({ mode: "create" })} />
        ) : (
          <>
            <div className={styles.list}>
              {pagedUsers.map((item) => (
                <UserRow
                  key={item.id}
                  user={item}
                  currentUserId={currentUser?.id}
                  selected={selection.isSelected(item.id)}
                  selecting={selection.selecting}
                  onToggleSelect={selection.toggle}
                  onRowClick={selection.rowClick}
                  onEdit={(target) => openModal({ mode: "edit", user: target })}
                  onDelete={handleDelete}
                  onRestoreRejected={(target) => reviewRegistration(target, true)}
                />
              ))}
            </div>
            {totalPages > 1 && (
              <Pagination
                page={safePage}
                totalPages={totalPages}
                info={t("AdminPage.paginationInfo", { count: visibleUsers.length })}
                onChange={setPage}
              />
            )}
          </>
        )}
      </div>

      {modalPresence.open && (
        <UserModal
          /* 每次開啟換一個 key：離場動畫（150ms）還沒播完就再按「新增使用者」時，
             同一個元件會被沿用，上次填的 Email／姓名／角色就殘留在表單裡 */
          key={modalPresence.item.seq}
          mode={modalPresence.item.mode}
          user={modalPresence.item.user}
          isSelf={Boolean(currentUser?.id) && modalPresence.item.user?.id === currentUser.id}
          loading={saving}
          closing={modalPresence.closing}
          onClose={() => setModal(null)}
          onSubmit={handleSubmit}
          onResetTotp={handleResetTotp}
        />
      )}

      {registrationSettingsPresence.open && (
        <RegistrationSettingsDialog
          key={registrationSettingsPresence.item}
          policy={registrationPolicy}
          saving={policySaving}
          closing={registrationSettingsPresence.closing}
          onClose={() => setRegistrationSettingsSeq(0)}
          onSave={saveRegistrationPolicy}
        />
      )}

      {groupManagerPresence.open && (
        <GroupManagerDialog
          groups={groups}
          closing={groupManagerPresence.closing}
          onClose={() => setShowGroupManager(false)}
          onChanged={() => groupCache.invalidate()}
        />
      )}

      {groupPickPresence.open && (
        <GroupPickDialog
          mode={groupPickPresence.item.mode}
          groups={groups}
          defaultGroupId={activeGroupId}
          count={groupPickPresence.item.count}
          busy={groupSaving}
          closing={groupPickPresence.closing}
          onClose={() => setGroupPick(null)}
          onSubmit={submitGroupPick}
        />
      )}
    </div>
  );
}
