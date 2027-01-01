/**
 * OverviewTab — 總覽
 * 身分卡（名稱、狀態、位置）＋ 四格資源指標（CPU／記憶體／磁碟／運行時間，
 * 執行中每 10 秒更新即時用量）＋ 環境資訊、連線與憑證、來源範本的使用手冊。
 */

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useAuth } from "../../../../contexts/AuthContext";
import styles from "./ResourceDetailPage.module.scss";
import ov from "./OverviewTab.module.scss";
import MIcon from "../../../../components/MIcon";
import MachineKindBadge from "../../../../components/MachineKindBadge/MachineKindBadge";
import KpiCard from "./KpiCard";
import { coreSegments, gbSegments } from "./kpiBar";
/* 自動關機原因與日期格式和進階設定的 LifecycleCard 共用 */
import { AUTO_STOP_REASON_KEYS, formatDate, formatDateTime, isExpiryFromWindow } from "./lifecycleFormat";
import { formatExpiryDate } from "../../../../utils/formatDate";
/* 到期天數與首頁終端機卡片共用同一份計算 */
import { daysUntil } from "../../dashboard/terminalLines";
import LoadingState from "../../../../components/LoadingState/LoadingState";
import ErrorState from "../../../../components/ErrorState/ErrorState";
import NotFoundState from "../../../../components/ErrorState/NotFoundState";
import { ResourcesService } from "../../../../services/resources";
import { copyText } from "../../../../utils/copyText";
import { downloadBlob, isNotFound } from "../../../../services/api";
import {
  useCurrentStatsQuery,
  useLoadError,
  useResourceQuery,
  useSshKeyQuery,
  useTemplateManualQuery,
} from "../../../../queries/resourceDetail";
import { useToast } from "../../../../hooks/useToast";
import { canTeachUser } from "../../../../utils/roles";

const STATUS_META = {
  running:  { labelKey: "OverviewTab.statusRunning",  tone: "success" },
  stopped:  { labelKey: "OverviewTab.statusStopped",  tone: "muted" },
  paused:   { labelKey: "OverviewTab.statusPaused",   tone: "muted" },
  starting: { labelKey: "OverviewTab.statusStarting", tone: "info" },
  unknown:  { labelKey: "OverviewTab.statusUnknown",  tone: "muted" },
};

const TYPE_META = {
  qemu: { labelKey: "OverviewTab.typeQemu", icon: "computer" },
  lxc:  { labelKey: "OverviewTab.typeLxc",  icon: "terminal" },
};

const ROLE_KEYS = {
  owner: "OverviewTab.roleOwner",
  shared: "OverviewTab.roleShared",
  class_member: "OverviewTab.roleClassMember",
  class_teacher: "OverviewTab.roleClassTeacher",
  admin: "OverviewTab.roleAdmin",
};

const LIVE_INTERVAL = 10_000;
const GB = 1024 ** 3;
const MB = 1024 ** 2;
export const MASK = "••••••••••••";

/* ── helpers ── */

/** 把 bytes 拆成「數字 + 單位」給指標格用；GB 以下改用 MB 顯示 */
function splitBytes(bytes) {
  if (!bytes) return { value: "—", unit: "" };
  if (bytes >= GB) {
    const gb = bytes / GB;
    return { value: String(gb >= 100 ? Math.round(gb) : Number(gb.toFixed(1))), unit: "GB" };
  }
  return { value: String(Math.round(bytes / MB)), unit: "MB" };
}

function formatBytes(bytes) {
  const { value, unit } = splitBytes(bytes);
  return unit ? `${value} ${unit}` : value;
}

function formatUptime(seconds, t) {
  if (!seconds || seconds <= 0) return null;
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (days > 0) return t("OverviewTab.uptimeDays", { days, hours });
  if (hours > 0) return t("OverviewTab.uptimeHours", { hours, minutes });
  return t("OverviewTab.uptimeMinutes", { minutes });
}

/* ── sub-components ── */

export function InfoRow({ label, note, children }) {
  return (
    <div className={ov.row}>
      <span className={ov.rowLabel}>{label}</span>
      <div className={ov.rowValue}>
        <span className={ov.rowMain}>{children}</span>
        {note && <span className={ov.rowNote}>{note}</span>}
      </div>
    </div>
  );
}

/**
 * 憑證列：secret=true 時預設遮罩、點「顯示」才展開；公鑰不遮罩，只是「展開」把整段秀出來。
 * 展開後完整內容放在下方的 pre，方便整段選取。
 */
/* 平台沒有可顯示的密碼時，依原因挑說明文字。
   使用者自訂的密碼平台只留雜湊，永遠顯示不出來，忘記只能重設。 */
function passwordStateKeys(sshKey) {
  if (sshKey.uses_template_credentials) {
    return { label: "OverviewTab.passwordFromTemplate", hint: "OverviewTab.passwordFromTemplateHint" };
  }
  if (sshKey.login_password_custom) {
    return sshKey.login_password_pending
      ? { label: "OverviewTab.passwordCustomPending", hint: "OverviewTab.passwordCustomPendingHint" }
      : { label: "OverviewTab.passwordCustom", hint: "OverviewTab.passwordCustomHint" };
  }
  if (sshKey.login_password_pending) {
    return { label: "OverviewTab.passwordPending", hint: "OverviewTab.passwordPendingHint" };
  }
  return { label: "OverviewTab.passwordNotRecorded", hint: "OverviewTab.passwordNotRecordedHint" };
}

export function SecretRow({ label, value, secret = false, note, copyId, copied, onCopy, downloadName, t }) {
  const [open, setOpen] = useState(false);
  const toggleLabel = secret
    ? (open ? t("OverviewTab.hide") : t("OverviewTab.show"))
    : (open ? t("OverviewTab.collapse") : t("OverviewTab.expand"));
  const toggleIcon = secret
    ? (open ? "visibility_off" : "visibility")
    : (open ? "unfold_less" : "unfold_more");

  return (
    <div className={ov.secret}>
      <div className={ov.secretHead}>
        <span className={ov.secretLabel}>{label}</span>
        {!open && (
          <span className={`${ov.secretValue} ${secret ? ov.secretMasked : ""}`} title={secret ? undefined : value}>
            {secret ? MASK : value}
          </span>
        )}
        <div className={ov.secretActions}>
          <button type="button" className={styles.btnSecondary} onClick={() => setOpen((v) => !v)}>
            <MIcon name={toggleIcon} size={14} />
            {toggleLabel}
          </button>
          {downloadName && (
            <button
              type="button"
              className={styles.btnSecondary}
              onClick={() => downloadBlob(new Blob([value], { type: "text/plain" }), downloadName)}
            >
              <MIcon name="download" size={14} />
              {t("OverviewTab.download")}
            </button>
          )}
          <button type="button" className={styles.btnSecondary} onClick={() => onCopy(value, copyId)}>
            <MIcon name={copied === copyId ? "check" : "content_copy"} size={14} />
            {copied === copyId ? t("OverviewTab.copied") : t("OverviewTab.copy")}
          </button>
        </div>
      </div>
      {open && <pre className={ov.secretPre}>{value}</pre>}
      {note && <span className={`${ov.rowNote} ${ov.secretNote}`}>{note}</span>}
    </div>
  );
}

/* ── main ── */

export default function OverviewTab({ vmid, access = null }) {
  const { t, i18n } = useTranslation("personal");
  const lang = i18n.language || "zh-TW";
  const toast = useToast();
  const { user } = useAuth();
  /* VMID 是系統內部編號，僅管理員／老師看得到 */
  const showVmid = canTeachUser(user);

  const [copied, setCopied] = useState("");
  const [downloadingId, setDownloadingId] = useState(null);
  const copiedTimerRef = useRef(null);

  /* 卸載時清掉「已複製」的還原計時器 */
  useEffect(() => () => clearTimeout(copiedTimerRef.current), []);

  /* 狀態、到期、自動關機等會在別處改變：每 30 秒靜默重抓，背景失敗沿用上一筆。
     從沒載到就失敗時顯示錯誤畫面，之後的輪詢照常重試（期間不閃轉圈圈），成功就自動恢復 */
  const resourceQuery = useResourceQuery(vmid);
  const resource = resourceQuery.data ?? null;
  const { error } = useLoadError(resourceQuery);

  /* 沒有平台資料列的機器（created_at 由資料列產生）沒有代管憑證可抓：
     後端固定回錯誤，不抓並直接說明，不要把「沒有登記」講成載入失敗。
     被分享的使用者拿不到擁有者的憑證（端點只給擁有者），也不要去抓。
     擁有者一律抓：就算沒有代管的密碼或金鑰，也要顯示登入帳號與密碼的狀態 */
  const isUnregistered = resource !== null && resource.created_at == null;
  const sshKeyQuery = useSshKeyQuery(vmid, {
    enabled: resource !== null && resource.access_role !== "shared" && !isUnregistered,
  });
  const sshKey = sshKeyQuery.data ?? null;
  /* 憑證抓不到 ≠ 這台沒有憑證：分開記，才不會把載入失敗講成「無憑證」。
     看 errorUpdateCount 而非 isError：切回視窗重抓時提示不會閃掉 */
  const sshKeyError = sshKeyQuery.data === undefined && sshKeyQuery.errorUpdateCount > 0;

  /* 來源範本手冊（非克隆機或無附件時 count=0，不顯示區塊）；查不到就不顯示 */
  const manual = useTemplateManualQuery(vmid).data ?? null;

  /* 即時用量：一進來先抓一次（拿磁碟容量），之後只在執行中時每 10 秒更新；
     還沒有任何資料時（例如第一次抓失敗）照樣每 10 秒再試，拿到一筆後關機的機器才停 */
  const isRunning = resource?.status === "running";
  const liveQuery = useCurrentStatsQuery(vmid, {
    refetchInterval: (query) => (isRunning || query.state.data === undefined ? LIVE_INTERVAL : false),
  });
  const live = liveQuery.data ?? null;

  /* 狀態由關機變成執行中時，輪詢才剛要開始計時：立即補抓一筆，
     不要等下一個 10 秒才把關機時的舊讀數換掉 */
  const previousRunningRef = useRef(null);
  const refetchLiveRef = useRef(liveQuery.refetch);
  useEffect(() => {
    refetchLiveRef.current = liveQuery.refetch;
  });
  useEffect(() => {
    if (previousRunningRef.current === false && isRunning) {
      void refetchLiveRef.current();
    }
    previousRunningRef.current = isRunning;
  }, [isRunning]);

  const downloadManual = async (attachment) => {
    setDownloadingId(attachment.id);
    try {
      const blob = await ResourcesService.downloadTemplateManual(vmid, attachment.id);
      downloadBlob(blob, attachment.filename);
    } catch (e) {
      toast.error(e?.message ?? t("Error.generic", { ns: "common" }));
    } finally {
      setDownloadingId(null);
    }
  };

  const copy = async (text, id) => {
    if (await copyText(text)) {
      setCopied(id);
      /* 存下 handle：離開分頁時清掉，不讓已卸載的元件被 setState */
      clearTimeout(copiedTimerRef.current);
      copiedTimerRef.current = setTimeout(() => setCopied(""), 2000);
    } else {
      toast.error(t("OverviewTab.copyFailed"));
    }
  };

  if (error) return isNotFound(error) ? <NotFoundState /> : <ErrorState />;
  if (!resource) return <LoadingState />;

  const statusMeta = STATUS_META[resource.status] ?? { labelKey: "OverviewTab.statusUnknown", tone: "muted" };
  const typeMeta = TYPE_META[String(resource.type).toLowerCase()]
    ?? { label: String(resource.type).toUpperCase(), icon: "dns" };

  /* 即時讀數要和詳情的狀態對得上才採用：機器剛開機時還留著關機時抓的
     cpu=0／uptime=0，舊讀數不能蓋掉詳情已更新的數值；配置量不隨開關機變，照舊用即時回應 */
  const freshLive = live && (live.status == null || live.status === "running") ? live : null;
  /* 用量只在執行中才有意義；關機的機器只秀配置量 */
  const cpuRatio = freshLive?.cpu ?? resource.cpu;
  const cpuPct = isRunning && cpuRatio != null ? Math.round(cpuRatio * 100) : null;
  const memMax = live?.maxmem ?? resource.maxmem ?? null;
  const memUsed = isRunning ? (freshLive?.mem ?? resource.mem ?? null) : null;
  const memPct = memUsed != null && memMax ? Math.round((memUsed / memMax) * 100) : null;
  const diskMax = live?.maxdisk ?? null;
  const diskUsed = isRunning && freshLive?.disk ? freshLive.disk : null;   // VM 沒裝 guest agent 時 disk 為 0
  const diskPct = diskUsed != null && diskMax ? Math.round((diskUsed / diskMax) * 100) : null;
  const uptimeSec = isRunning ? (freshLive?.uptime ?? resource.uptime ?? null) : null;
  const uptimeText = formatUptime(uptimeSec, t);
  const bootedAt = uptimeSec ? formatDateTime(new Date(Date.now() - uptimeSec * 1000), lang) : null;
  const mem = splitBytes(memMax);
  const disk = splitBytes(diskMax);
  /* 每 10 秒抓回來的即時讀數都是新物件，指標卡拿它判斷「剛到一筆」而閃綠點 */
  const liveSample = isRunning && freshLive ? live : null;

  const daysLeft = resource.expiry_date ? daysUntil(resource.expiry_date) : null;
  const expiryDanger = daysLeft != null && daysLeft <= 7;
  /* 純日期的實際界線是到期日 00:00 UTC，不是當天 23:59：過了就已到期，
     沒過則標出截止時刻（formatExpiryDate 依本地時區換算，例如台北的 08:00） */
  const expiryInfo = resource.expiry_date ? formatExpiryDate(resource.expiry_date) : null;
  const expiryCutoffAt = /^\d{4}-\d{2}-\d{2}$/.test(String(resource.expiry_date ?? ""))
    ? (() => {
        const [year, month, day] = String(resource.expiry_date).split("-").map(Number);
        return new Date(Date.UTC(year, month - 1, day));
      })()
    : null;
  const expiryPassed = expiryCutoffAt != null && Date.now() >= expiryCutoffAt.getTime();
  const expiryText = (() => {
    if (daysLeft == null) return t("OverviewTab.expiryUnlimited");
    if (expiryPassed && daysLeft === 0) return t("OverviewTab.expiryExpiredNow");
    if (daysLeft < 0) return t("OverviewTab.expiryExpired", { count: -daysLeft });
    if (daysLeft === 0 && expiryInfo?.cutoff) {
      return t("OverviewTab.expiryTodayCutoff", { cutoff: expiryInfo.cutoff });
    }
    if (daysLeft === 0) return t("OverviewTab.expiryToday");
    return t("OverviewTab.expiryDaysLeft", { count: daysLeft });
  })();

  /* 個人申請的核准使用時段（後端 start_window_state）：沒有到期日的機器改用時段交代期限 */
  const windowBlocked = resource.start_blocked_reason ?? null;
  const windowStateKey = windowBlocked === "window_ended"
    ? "OverviewTab.windowEnded"
    : windowBlocked === "window_not_started" ? "OverviewTab.windowNotStarted" : null;
  const windowRange = resource.window_start_at && resource.window_end_at
    ? `${formatDateTime(resource.window_start_at, lang)} – ${formatDateTime(resource.window_end_at, lang)}`
    : null;
  /* 到期日與核准時段取較早者：時段先結束（或沒有到期日）就用時段交代期限 */
  const showWindowInHero = Boolean(windowRange) && isExpiryFromWindow(resource);

  const reasonKey = resource.auto_stop_reason ? AUTO_STOP_REASON_KEYS[resource.auto_stop_reason] : null;
  const roleKey = ROLE_KEYS[resource.access_role] ?? ROLE_KEYS.owner;
  /* 被分享者只看連線資訊，帳號／密碼／金鑰列都不顯示 */
  const isShared = resource.access_role === "shared";
  const passwordState = sshKey && !sshKey.login_password ? passwordStateKeys(sshKey) : null;

  return (
    <div className={styles.tabStack}>
      {/* 身分卡 */}
      <section className={`${styles.card} ${ov.hero}`}>
        <div className={ov.heroTop}>
          <div className={ov.identity}>
            <span className={ov.typeIcon}>
              <MIcon name={typeMeta.icon} size={28} />
            </span>
            <div className={ov.nameBlock}>
              <h2 className={ov.name} title={resource.name}>{resource.name}</h2>
              <div className={ov.subline}>
                <span>{typeMeta.labelKey ? t(typeMeta.labelKey) : typeMeta.label}</span>
                <span className={ov.sep} aria-hidden="true" />
                <span>
                  <MIcon name="dns" size={14} />
                  {resource.node}
                </span>
                {showVmid && (
                  <>
                    <span className={ov.sep} aria-hidden="true" />
                    <span className={ov.mono}>VMID {resource.vmid}</span>
                  </>
                )}
                {/* 機器來源（班級機器、共享給我…）：原本在頁首標題旁，併進這行說明 */}
                {access && (
                  <>
                    <span className={ov.sep} aria-hidden="true" />
                    <MachineKindBadge
                      plain
                      kind={access.machine_kind}
                      classRelation={access.class_relation}
                      ownerName={access.owner_name ?? access.owner_email}
                      teachingClassName={access.teaching_class_name}
                    />
                  </>
                )}
              </div>
            </div>
          </div>

          <div className={ov.heroSide}>
            <span className={`${ov.status} ${ov[`status_${statusMeta.tone}`]}`}>
              <span className={ov.statusDot} aria-hidden="true" />
              {statusMeta.labelKey ? t(statusMeta.labelKey) : statusMeta.label}
            </span>
            {showWindowInHero ? (
              <span className={`${ov.expiry} ${windowBlocked ? ov.expiry_danger : ""}`}>
                <MIcon name={windowBlocked ? "event_busy" : "event"} size={14} />
                {t("OverviewTab.windowUntil", { date: formatDateTime(resource.window_end_at, lang) })}
                {windowStateKey && ` · ${t(windowStateKey)}`}
              </span>
            ) : (
              <span className={`${ov.expiry} ${expiryDanger ? ov.expiry_danger : ""}`}>
                <MIcon name="event" size={14} />
                {resource.expiry_date
                  ? `${formatDate(resource.expiry_date, lang)} · ${expiryText}`
                  : expiryText}
              </span>
            )}
          </div>
        </div>

        <div className={ov.chips}>
          {resource.ip_address ? (
            <button
              type="button"
              className={`${ov.chip} ${ov.chipBtn} ${ov.chipMono}`}
              title={t("OverviewTab.copyIp")}
              onClick={() => copy(resource.ip_address, "ip")}
            >
              <MIcon name={copied === "ip" ? "check" : "content_copy"} size={14} />
              {resource.ip_address}
            </button>
          ) : (
            <span className={ov.chip}>
              <MIcon name="wifi_off" size={14} />
              {t("OverviewTab.noIp")}
            </span>
          )}
          {/* 反向代理發布的對外網址：直接可點，和列表頁看到的是同一份 */}
          {(resource.public_urls ?? []).map((url) => (
            <a
              key={url}
              className={`${ov.chip} ${ov.chipBtn} ${ov.chipLink}`}
              href={url}
              target="_blank"
              rel="noreferrer"
              title={url}
            >
              <MIcon name="open_in_new" size={14} />
              {url.replace(/^https?:\/\//, "")}
            </a>
          ))}
          {resource.os_info && (
            <span className={ov.chip}>
              <MIcon name="album" size={14} />
              {resource.os_info}
            </span>
          )}
          {resource.environment_type && (
            <span className={ov.chip}>
              <MIcon name="category" size={14} />
              {resource.environment_type}
            </span>
          )}
        </div>
      </section>

      {/* 資源指標：用量條依核心／GB 切格；CPU、記憶體記峰值；有即時讀數的格子每 10 秒閃一下綠點 */}
      <div className={ov.kpiGridWrap}>
        <div className={ov.kpiGrid}>
          <KpiCard
            icon="memory"
            label="CPU"
            value={resource.maxcpu ?? "—"}
            unit={t("OverviewTab.coresUnit")}
            caption={cpuPct != null ? t("OverviewTab.liveUsage", { pct: cpuPct }) : t("OverviewTab.allocated")}
            pct={cpuPct}
            segments={coreSegments(resource.maxcpu)}
            trackPeak
            live={cpuPct != null}
            sample={liveSample}
          />
          <KpiCard
            icon="sd_card"
            label={t("MonitoringTab.memory")}
            value={mem.value}
            unit={mem.unit}
            caption={memPct != null ? t("OverviewTab.liveUsage", { pct: memPct }) : t("OverviewTab.allocated")}
            pct={memPct}
            segments={gbSegments(memMax)}
            trackPeak
            live={memPct != null}
            sample={liveSample}
          />
          <KpiCard
            icon="storage"
            label={t("MonitoringTab.disk")}
            value={disk.value}
            unit={disk.unit}
            caption={
              diskPct != null
                ? t("OverviewTab.diskUsage", { used: formatBytes(diskUsed), pct: diskPct })
                : (diskMax ? t("OverviewTab.allocated") : t("OverviewTab.noDiskData"))
            }
            pct={diskPct}
            segments={gbSegments(diskMax)}
            live={diskPct != null}
            sample={liveSample}
          />
          <KpiCard
            icon="schedule"
            label={t("OverviewTab.uptimeLabel")}
            value={uptimeText ?? "—"}
            text
            caption={uptimeText ? t("OverviewTab.uptimeSince", { time: bootedAt }) : t("OverviewTab.notRunning")}
            live={Boolean(uptimeText)}
            sample={liveSample}
          />
        </div>
      </div>

      {/* 使用手冊（克隆機來源範本附件） */}
      {(manual?.count ?? 0) > 0 && (
        <section className={styles.card}>
          <div className={styles.cardHeader}>
            <div>
              <h2 className={styles.cardTitle}>
                <MIcon name="menu_book" size={18} />
                {t("OverviewTab.manualTitle")}
              </h2>
              <p className={styles.cardDesc}>{t("OverviewTab.manualDesc", { name: manual.template_name })}</p>
            </div>
          </div>
          <div className={styles.cardBody}>
            <div className={ov.manualRow}>
              {manual.data.map((a) => (
                <div key={a.id} className={ov.manualChip}>
                  <span className={ov.manualIcon}>
                    <MIcon name="description" size={18} />
                  </span>
                  <span className={ov.manualName} title={a.filename}>{a.filename}</span>
                  <button
                    type="button"
                    className={ov.manualDl}
                    disabled={downloadingId === a.id}
                    onClick={() => downloadManual(a)}
                  >
                    <MIcon name="download" size={16} />
                    {downloadingId === a.id ? t("OverviewTab.downloading") : t("OverviewTab.download")}
                  </button>
                </div>
              ))}
            </div>
          </div>
        </section>
      )}

      <div className={ov.grid2}>
        {/* 環境資訊 */}
        <section className={styles.card}>
          <div className={styles.cardHeader}>
            <div>
              <h2 className={styles.cardTitle}>
                <MIcon name="info" size={18} />
                {t("OverviewTab.envInfoTitle")}
              </h2>
            </div>
          </div>
          <div className={styles.cardBody}>
            <div className={ov.list}>
              {showVmid && (
                <InfoRow label={t("OverviewTab.idLabel")}>
                  <span className={ov.mono}>{resource.vmid}</span>
                </InfoRow>
              )}
              <InfoRow label={t("OverviewTab.nodeLabel")}>{resource.node}</InfoRow>
              <InfoRow label={t("OverviewTab.envTypeLabel")}>
                {resource.environment_type ?? <span className={ov.muted}>{t("OverviewTab.notSet")}</span>}
              </InfoRow>
              <InfoRow label={t("OverviewTab.osLabel")}>
                {resource.os_info ?? <span className={ov.muted}>{t("OverviewTab.notSet")}</span>}
              </InfoRow>
              {/* 沒有到期日、期限由使用時段決定時，不再寫「無期限」跟下一列打架 */}
              {!showWindowInHero && (
                <InfoRow label={t("OverviewTab.expiryLabel")}>
                  {resource.expiry_date ? (
                    <>
                      {formatDate(resource.expiry_date, lang)}
                      <span className={`${ov.pill} ${expiryDanger ? ov.pill_danger : ""}`}>{expiryText}</span>
                    </>
                  ) : (
                    <span className={ov.muted}>{expiryText}</span>
                  )}
                </InfoRow>
              )}
              {windowRange && (
                <InfoRow
                  label={t("OverviewTab.windowLabel")}
                  note={windowBlocked === "window_ended" ? t("OverviewTab.windowEndedNote") : null}
                >
                  {windowRange}
                  {windowStateKey && <span className={`${ov.pill} ${ov.pill_danger}`}>{t(windowStateKey)}</span>}
                </InfoRow>
              )}
              {resource.auto_stop_at && (
                <InfoRow label={t("OverviewTab.autoStopLabel")} note={reasonKey ? t(reasonKey) : null}>
                  {formatDateTime(resource.auto_stop_at, lang)}
                </InfoRow>
              )}
              {resource.idle_since && (
                <InfoRow label={t("OverviewTab.idleSinceLabel")}>
                  {formatDateTime(resource.idle_since, lang)}
                </InfoRow>
              )}
              {resource.scheduled_deletion_at && (
                <InfoRow label={t("OverviewTab.scheduledDeletionLabel")}>
                  <span className={ov.dangerText}>{formatDateTime(resource.scheduled_deletion_at, lang)}</span>
                </InfoRow>
              )}
              <InfoRow
                label={t("OverviewTab.accessRoleLabel")}
                note={resource.access_role === "shared" && resource.owner_email
                  ? t("OverviewTab.sharedBy", { email: resource.owner_email })
                  : null}
              >
                {t(roleKey)}
              </InfoRow>
            </div>
          </div>
        </section>

        {/* 連線與憑證 */}
        <section className={styles.card}>
          <div className={styles.cardHeader}>
            <div>
              <h2 className={styles.cardTitle}>
                <MIcon name="vpn_key" size={18} />
                {t("OverviewTab.accessTitle")}
              </h2>
            </div>
          </div>
          <div className={styles.cardBody}>
            <div className={ov.list}>
              <InfoRow label={t("OverviewTab.ipLabel")}>
                {resource.ip_address ? (
                  <>
                    <span className={ov.mono}>{resource.ip_address}</span>
                    <button type="button" className={styles.btnSecondary} onClick={() => copy(resource.ip_address, "ip-row")}>
                      <MIcon name={copied === "ip-row" ? "check" : "content_copy"} size={14} />
                      {copied === "ip-row" ? t("OverviewTab.copied") : t("OverviewTab.copy")}
                    </button>
                  </>
                ) : (
                  <span className={ov.muted}>{t("OverviewTab.noIp")}</span>
                )}
              </InfoRow>
              {(resource.public_urls ?? []).length > 0 && (
                <InfoRow label={t("OverviewTab.publicUrlsLabel")}>
                  {resource.public_urls.map((url) => (
                    <span key={url} className={ov.urlItem}>
                      <a className={ov.urlLink} href={url} target="_blank" rel="noreferrer" title={url}>
                        <MIcon name="open_in_new" size={14} />
                        <span className={ov.urlText}>{url}</span>
                      </a>
                      <button type="button" className={styles.btnSecondary} onClick={() => copy(url, `url:${url}`)}>
                        <MIcon name={copied === `url:${url}` ? "check" : "content_copy"} size={14} />
                        {copied === `url:${url}` ? t("OverviewTab.copied") : t("OverviewTab.copy")}
                      </button>
                    </span>
                  ))}
                </InfoRow>
              )}
              {!isShared && <>
              {/* 登入帳號不是秘密，直接顯示；VM 沒設 ciuser 時由範本決定（Windows 範本就是這樣） */}
              {sshKey && (
                <InfoRow
                  label={t("OverviewTab.usernameLabel")}
                  note={sshKey.login_username ? null : t("OverviewTab.usernameFromTemplateHint")}
                >
                  {sshKey.login_username ? (
                    <>
                      <span className={ov.mono}>{sshKey.login_username}</span>
                      <button type="button" className={styles.btnSecondary} onClick={() => copy(sshKey.login_username, "username")}>
                        <MIcon name={copied === "username" ? "check" : "content_copy"} size={14} />
                        {copied === "username" ? t("OverviewTab.copied") : t("OverviewTab.copy")}
                      </button>
                    </>
                  ) : (
                    <span className={ov.muted}>{t("OverviewTab.usernameFromTemplate")}</span>
                  )}
                </InfoRow>
              )}
              {sshKey?.login_password ? (
                <SecretRow
                  label={t("OverviewTab.passwordLabel")}
                  value={sshKey.login_password}
                  secret
                  note={t("OverviewTab.loginPasswordDesc")}
                  copyId="password"
                  copied={copied}
                  onCopy={copy}
                  t={t}
                />
              ) : passwordState && (
                /* 沒有可顯示的密碼：說明原因與補救路徑，不讓整列無聲消失 */
                <div className={ov.secret}>
                  <div className={ov.secretHead}>
                    <span className={ov.secretLabel}>{t("OverviewTab.passwordLabel")}</span>
                    <span className={`${ov.secretValue} ${ov.secretEmpty}`}>{t(passwordState.label)}</span>
                  </div>
                  <span className={`${ov.rowNote} ${ov.secretNote}`}>{t(passwordState.hint)}</span>
                </div>
              )}
              {resource.ssh_public_key && (
                <SecretRow
                  label={t("OverviewTab.publicKeyLabel")}
                  value={resource.ssh_public_key}
                  copyId="public"
                  copied={copied}
                  onCopy={copy}
                  t={t}
                />
              )}
              {sshKey?.ssh_private_key && (
                <SecretRow
                  label={t("OverviewTab.privateKeyLabel")}
                  value={sshKey.ssh_private_key}
                  secret
                  copyId="private"
                  copied={copied}
                  onCopy={copy}
                  downloadName={`id_ed25519_vm${vmid}`}
                  t={t}
                />
              )}
              {sshKeyError && <p className={ov.emptyNote}>{t("Error.generic", { ns: "common" })}</p>}
              {isUnregistered && <p className={ov.emptyNote}>{t("OverviewTab.notRegisteredCredentials")}</p>}
              </>}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
