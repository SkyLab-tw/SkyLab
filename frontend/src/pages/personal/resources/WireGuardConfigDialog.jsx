/**
 * WireGuardConfigDialog — 用自己的 WireGuard 連線（不裝連線 App）
 *
 * 每個帳號一份設定檔。金鑰在瀏覽器裡產生，私鑰只寫進下載的檔案，送給後端的只有公鑰；
 * 瀏覽器不能產生金鑰（太舊或不是 https）時，改請使用者貼上自己 WireGuard 的公鑰。
 * 後端的連線授權跟連線 App 一樣是限時的，但這裡沒有 App 在背景續期：時間到了要回來按
 * 「啟用連線」。通道位址、Gateway 公鑰與端點不變，所以設定檔下載一次就好；管理員改了這些
 * 設定時，啟用的回應會帶 config_outdated，這裡提醒使用者重新產生（不擋啟用）。
 * 平台沒有私鑰，設定檔只能在產生當下下載；對話框關掉之後要再拿就得重新產生。
 */

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./WireGuardConfigDialog.module.scss";
import MIcon from "../../../components/MIcon";
import Modal from "../../../components/Modal/Modal";
import SegmentedControl from "../../../components/SegmentedControl/SegmentedControl";
import LoadingState from "../../../components/LoadingState/LoadingState";
import ErrorState from "../../../components/ErrorState/ErrorState";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { useToast } from "../../../hooks/useToast";
import { useQueryView } from "../../../hooks/useQueryLoadState";
import { useManualWireGuardConfigQuery, useWireGuardCacheUpdater } from "../../../queries/wireguard";
import { downloadBlob } from "../../../services/api";
import { WireGuardService } from "../../../services/wireguard";
import { formatShortDateTime } from "../../../utils/formatDate";
import {
  WIREGUARD_CONFIG_FILENAME,
  buildWireGuardConfig,
  generateWireGuardKeyPair,
  isWireGuardKey,
} from "../../../utils/wireguardConfig";

const KEY_INPUT_ID = "wg-public-key";

/* 一次啟用能用多久：整點用小時講，其餘用分鐘 */
function durationLabel(t, seconds) {
  const minutes = Math.round(seconds / 60);
  return minutes % 60 === 0
    ? t("WireGuardConfigDialog.hours", { count: minutes / 60 })
    : t("WireGuardConfigDialog.minutes", { count: minutes });
}

/* 同一台機器的 SSH 與遠端桌面收成一列 */
function groupMachines(connections) {
  const machines = new Map();
  for (const target of connections) {
    const machine = machines.get(target.vmid) ?? { vmid: target.vmid, name: target.name, targets: [] };
    machine.targets.push(target);
    machines.set(target.vmid, machine);
  }
  return [...machines.values()];
}

export default function WireGuardConfigDialog({ closing, onClose }) {
  const { t } = useTranslation("personal");
  const toast = useToast();
  const confirm = useConfirm();
  const cache = useWireGuardCacheUpdater();
  const query = useManualWireGuardConfigQuery();
  const { loading, error, retry } = useQueryView(query);
  const status = query.data;

  const [busy, setBusy] = useState(null); // "register" | "activate" | "deactivate" | "remove"
  const [replacing, setReplacing] = useState(false);
  const [mode, setMode] = useState("generate"); // "generate" | "own"
  const [publicKey, setPublicKey] = useState("");
  const [keyFlagged, setKeyFlagged] = useState(false);
  const [keygenUnsupported, setKeygenUnsupported] = useState(false);
  /* 剛註冊完拿到的內容：{ text, downloadable }。downloadable＝金鑰是這裡產生的，text 含私鑰、
     只放在記憶體裡給「再下載一次」用；自己的金鑰則是要貼進通道設定的那一段，顯示在畫面上 */
  const [fresh, setFresh] = useState(null);
  /* 上次啟用時後端比對出來的：使用者手上那份檔案寫的是改過之前的連線設定。
     要連 Gateway 才查得到 Gateway 公鑰，所以只有啟用的回應有，狀態查詢沒有 */
  const [outdated, setOutdated] = useState(false);
  const [copied, setCopied] = useState(false);
  const copiedTimerRef = useRef(null);
  const keyInputRef = useRef(null);

  useEffect(() => () => clearTimeout(copiedTimerRef.current), []);

  const working = busy !== null;
  const settingUp = Boolean(status) && (!status.configured || replacing);
  const duration = status ? durationLabel(t, status.session_ttl_seconds) : "";

  function changeMode(next) {
    setMode(next);
    setKeyFlagged(false);
    if (next === "own") requestAnimationFrame(() => keyInputRef.current?.focus());
  }

  function saveFile(text) {
    downloadBlob(new Blob([text], { type: "text/plain" }), WIREGUARD_CONFIG_FILENAME);
  }

  async function register(key, privateKey) {
    const config = await WireGuardService.registerManualConfig(key);
    const text = buildWireGuardConfig({ privateKey, config });
    if (privateKey) saveFile(text);
    setFresh({ text, downloadable: Boolean(privateKey) });
    setOutdated(false);
    setReplacing(false);
    setPublicKey("");
    setKeyFlagged(false);
    await cache.refreshManualConfig();
  }

  async function handleGenerate() {
    setBusy("register");
    try {
      const pair = await generateWireGuardKeyPair();
      await register(pair.publicKey, pair.privateKey);
    } catch (err) {
      if (err?.code === "unsupported") {
        setKeygenUnsupported(true);
        changeMode("own");
      } else {
        toast.error(err?.message ?? t("WireGuardConfigDialog.registerFailed"));
      }
    } finally {
      setBusy(null);
    }
  }

  async function handleOwnKey() {
    const key = publicKey.trim();
    if (!isWireGuardKey(key)) {
      setKeyFlagged(true);
      keyInputRef.current?.focus();
      return;
    }
    setBusy("register");
    try {
      await register(key, null);
    } catch (err) {
      toast.error(err?.message ?? t("WireGuardConfigDialog.registerFailed"));
    } finally {
      setBusy(null);
    }
  }

  async function handleActivate() {
    setBusy("activate");
    try {
      const config = await WireGuardService.activateManualConfig();
      setOutdated(Boolean(config.config_outdated));
      await cache.refreshManualConfig();
      toast.success(t("WireGuardConfigDialog.activated", { time: formatShortDateTime(config.expires_at) }));
    } catch (err) {
      toast.error(err?.message ?? t("WireGuardConfigDialog.activateFailed"));
    } finally {
      setBusy(null);
    }
  }

  async function handleDeactivate() {
    setBusy("deactivate");
    try {
      await cache.setManualConfig(await WireGuardService.deactivateManualConfig());
      toast.success(t("WireGuardConfigDialog.deactivated"));
    } catch (err) {
      toast.error(err?.message ?? t("WireGuardConfigDialog.deactivateFailed"));
    } finally {
      setBusy(null);
    }
  }

  async function handleRemove() {
    const ok = await confirm({
      title: t("WireGuardConfigDialog.removeTitle"),
      message: t("WireGuardConfigDialog.removeMessage"),
      confirmText: t("WireGuardConfigDialog.remove"),
      danger: true,
    });
    if (!ok) return;
    setBusy("remove");
    try {
      await cache.setManualConfig(await WireGuardService.removeManualConfig());
      setFresh(null);
      setOutdated(false);
      setReplacing(false);
      toast.success(t("WireGuardConfigDialog.removed"));
    } catch (err) {
      toast.error(err?.message ?? t("WireGuardConfigDialog.removeFailed"));
    } finally {
      setBusy(null);
    }
  }

  function handleSubmit(event) {
    event.preventDefault();
    if (working || !status) return;
    if (!settingUp) handleActivate();
    else if (mode === "own") handleOwnKey();
    else handleGenerate();
  }

  async function copy(text) {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      clearTimeout(copiedTimerRef.current);
      copiedTimerRef.current = setTimeout(() => setCopied(false), 2000);
    } catch {
      toast.error(t("WireGuardConfigDialog.copyFailed"));
    }
  }

  let body;
  let actions = null;

  if (error && !status) {
    body = <ErrorState onRetry={() => retry()} />;
  } else if (loading || !status) {
    body = <LoadingState text={t("WireGuardConfigDialog.loading")} />;
  } else if (settingUp) {
    const own = mode === "own";
    actions = (
      <>
        {status.configured && (
          <button type="button" className={styles.btnSecondary} onClick={() => setReplacing(false)} disabled={working}>
            {t("WireGuardConfigDialog.cancelReplace")}
          </button>
        )}
        <button type="submit" className={styles.btnPrimary} disabled={working}>
          <MIcon name={own ? "vpn_key" : "download"} size={16} />
          {working
            ? t("WireGuardConfigDialog.processing")
            : t(own ? "WireGuardConfigDialog.submitOwn" : "WireGuardConfigDialog.generate")}
        </button>
      </>
    );
    body = (
      <div className={styles.stack}>
        <p className={styles.intro}>{t("WireGuardConfigDialog.intro")}</p>
        <ul className={styles.notes}>
          <li>{t("WireGuardConfigDialog.noteLease", { duration })}</li>
          <li>{t("WireGuardConfigDialog.noteScope")}</li>
          <li>{t("WireGuardConfigDialog.noteOne")}</li>
        </ul>
        {status.configured && (
          <p className={styles.warnBlock}>
            <MIcon name="warning" size={16} />
            <span>{t("WireGuardConfigDialog.replaceWarning")}</span>
          </p>
        )}
        <SegmentedControl
          fullWidth
          options={[
            {
              value: "generate",
              label: t("WireGuardConfigDialog.modeGenerate"),
              icon: "download",
              buttonProps: { disabled: keygenUnsupported },
            },
            { value: "own", label: t("WireGuardConfigDialog.modeOwn"), icon: "vpn_key" },
          ]}
          value={mode}
          onChange={changeMode}
          ariaLabel={t("WireGuardConfigDialog.modeAria")}
        />
        {keygenUnsupported && (
          <p className={styles.warnBlock}>
            <MIcon name="warning" size={16} />
            <span>{t("WireGuardConfigDialog.keygenUnsupported")}</span>
          </p>
        )}
        {own ? (
          <div className={`${styles.field} ${keyFlagged ? styles.fieldInvalid : ""}`}>
            <label htmlFor={KEY_INPUT_ID}>{t("WireGuardConfigDialog.publicKeyLabel")}</label>
            <input
              ref={keyInputRef}
              id={KEY_INPUT_ID}
              type="text"
              value={publicKey}
              onChange={(event) => {
                setPublicKey(event.target.value);
                setKeyFlagged(false);
              }}
              placeholder={t("WireGuardConfigDialog.publicKeyPlaceholder")}
              autoComplete="off"
              spellCheck={false}
              disabled={working}
              aria-invalid={keyFlagged || undefined}
              aria-describedby={`${KEY_INPUT_ID}-hint`}
            />
            <p id={`${KEY_INPUT_ID}-hint`} className={keyFlagged ? styles.fieldError : styles.hint}>
              {t(keyFlagged ? "WireGuardConfigDialog.publicKeyInvalid" : "WireGuardConfigDialog.ownHint")}
            </p>
          </div>
        ) : (
          <p className={styles.hint}>{t("WireGuardConfigDialog.generateHint")}</p>
        )}
      </div>
    );
  } else {
    const machines = groupMachines(status.connections);
    actions = (
      <>
        {status.active && (
          <button type="button" className={styles.btnSecondary} onClick={handleDeactivate} disabled={working}>
            <MIcon name="link_off" size={16} />
            {t("WireGuardConfigDialog.deactivate")}
          </button>
        )}
        <button type="submit" className={styles.btnPrimary} disabled={working}>
          <MIcon name={status.active ? "update" : "play_arrow"} size={16} />
          {busy === "activate"
            ? t("WireGuardConfigDialog.processing")
            : t(status.active ? "WireGuardConfigDialog.extend" : "WireGuardConfigDialog.activate")}
        </button>
      </>
    );
    body = (
      <div className={styles.stack}>
        {fresh && (
          <div className={styles.freshBox} role="status">
            <div className={styles.freshHead}>
              <span className={styles.freshTitle}>
                <MIcon name={fresh.downloadable ? "download_done" : "edit_note"} size={16} />
                {t(fresh.downloadable ? "WireGuardConfigDialog.freshDownloadedTitle" : "WireGuardConfigDialog.freshOwnTitle")}
              </span>
              <span className={styles.freshNote}>
                {fresh.downloadable
                  ? t("WireGuardConfigDialog.freshDownloadedNote", { filename: WIREGUARD_CONFIG_FILENAME })
                  : t("WireGuardConfigDialog.freshOwnNote")}
              </span>
            </div>
            {!fresh.downloadable && <pre className={styles.snippet}>{fresh.text}</pre>}
            <div className={styles.freshActions}>
              {fresh.downloadable ? (
                <button type="button" className={styles.btnSecondary} onClick={() => saveFile(fresh.text)}>
                  <MIcon name="download" size={16} />
                  {t("WireGuardConfigDialog.downloadAgain")}
                </button>
              ) : (
                <button type="button" className={styles.btnSecondary} onClick={() => copy(fresh.text)}>
                  <MIcon name={copied ? "check" : "content_copy"} size={16} />
                  {copied ? t("WireGuardConfigDialog.copied") : t("WireGuardConfigDialog.copy")}
                </button>
              )}
            </div>
          </div>
        )}

        <div className={styles.statusRow}>
          <span className={`${styles.badge} ${status.active ? styles.badgeActive : styles.badgeIdle}`}>
            <MIcon name={status.active ? "check_circle" : "pause_circle"} size={14} />
            {t(status.active ? "WireGuardConfigDialog.statusActive" : "WireGuardConfigDialog.statusInactive")}
          </span>
          <span className={styles.statusText}>
            {status.active
              ? t("WireGuardConfigDialog.activeUntil", { time: formatShortDateTime(status.expires_at) })
              : t("WireGuardConfigDialog.inactiveHint", { duration })}
          </span>
        </div>

        {outdated && (
          <p className={styles.warnBlock} role="alert">
            <MIcon name="warning" size={16} />
            <span>{t("WireGuardConfigDialog.configOutdated")}</span>
          </p>
        )}

        <div className={styles.fact}>
          <span className={styles.sectionLabel}>{t("WireGuardConfigDialog.addressLabel")}</span>
          <code className={styles.mono}>{status.interface_address.replace(/\/32$/, "")}</code>
        </div>

        {status.active && (
          <div className={styles.section}>
            <span className={styles.sectionLabel} id="wg-machines-label">
              {t("WireGuardConfigDialog.machinesLabel")}
            </span>
            {machines.length === 0 ? (
              <p className={styles.hint}>{t("WireGuardConfigDialog.machinesEmpty")}</p>
            ) : (
              <ul className={styles.machines} aria-labelledby="wg-machines-label">
                {machines.map((machine) => (
                  <li key={machine.vmid} className={styles.machine}>
                    <span className={styles.machineName} title={machine.name}>{machine.name}</span>
                    <span className={styles.targets}>
                      {machine.targets.map((target) => (
                        <span key={target.service} className={styles.target}>
                          {t(target.service === "rdp" ? "WireGuardConfigDialog.serviceRdp" : "WireGuardConfigDialog.serviceSsh")}
                          <code className={styles.mono}>{target.host}:{target.port}</code>
                        </span>
                      ))}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}

        <div className={styles.manage}>
          <button type="button" className={styles.ghostBtn} onClick={() => setReplacing(true)} disabled={working}>
            <MIcon name="autorenew" size={16} />
            {t("WireGuardConfigDialog.regenerate")}
          </button>
          <button type="button" className={styles.ghostDangerBtn} onClick={handleRemove} disabled={working}>
            <MIcon name="delete" size={16} />
            {t("WireGuardConfigDialog.remove")}
          </button>
        </div>
      </div>
    );
  }

  return (
    <Modal
      as="form"
      onSubmit={handleSubmit}
      closing={closing}
      onClose={onClose}
      busy={working}
      title={t("WireGuardConfigDialog.title")}
      closeButton
      size="md"
      actions={actions}
    >
      {body}
    </Modal>
  );
}
