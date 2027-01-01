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
import { copyText } from "../../../utils/copyText";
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

/* 註冊結果是否不明：沒收到 HTTP 回應、逾時（408），或反向代理回 502／504 時後端可能已經換好金鑰；
   其餘 4xx 是後端明確拒絕，結果確定 */
function isRegistrationUncertain(err) {
  if (!err?.status || err.status === 0) return true;
  if (err.status === 408 || err.status === 502 || err.status === 504) return true;
  if (err.status >= 400 && err.status < 500) return false;
  return Boolean(err?.timeout);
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
  /* 註冊失敗（逾時或中途斷線）時後端可能已換好金鑰：把這對金鑰留在這裡，下次產生用同一把公鑰
     重送，成功後才清掉；否則私鑰只在這份記憶體裡，舊設定檔又已失效，就再也拿不回來 */
  const pendingKeyPairRef = useRef(null);
  /* 註冊結果不明（逾時或回應中途斷線）時顯示警告：舊設定檔可能已被換掉 */
  const [registerUncertain, setRegisterUncertain] = useState(false);
  const copiedTimerRef = useRef(null);
  const keyInputRef = useRef(null);

  useEffect(() => () => clearTimeout(copiedTimerRef.current), []);

  const working = busy !== null;
  const settingUp = Boolean(status) && (!status.configured || replacing);
  const duration = status ? durationLabel(t, status.session_ttl_seconds) : "";

  function changeMode(next) {
    setMode(next);
    setKeyFlagged(false);
    /* 結果不明的金鑰對要留著：切到「用自己的金鑰」再切回來時仍用同一把公鑰重送，
       免得後端已換好金鑰、私鑰卻丟掉；用自己的金鑰註冊成功後才清掉（見 handleOwnKey）。
       結果明確的失敗才放棄上次留下的金鑰對，重新產生時另外生一對 */
    if (!registerUncertain) {
      pendingKeyPairRef.current = null;
      setRegisterUncertain(false);
    }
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
    let pair;
    try {
      /* 上次註冊失敗時重用同一對，免得後端已換好金鑰、私鑰卻生了新的一對再丟掉 */
      pair = pendingKeyPairRef.current ?? (await generateWireGuardKeyPair());
    } catch (err) {
      if (err?.code === "unsupported") {
        setKeygenUnsupported(true);
        changeMode("own");
      } else {
        toast.error(err?.message ?? t("WireGuardConfigDialog.registerFailed"));
      }
      setBusy(null);
      return;
    }
    try {
      await register(pair.publicKey, pair.privateKey);
      pendingKeyPairRef.current = null;
      setRegisterUncertain(false);
    } catch (err) {
      pendingKeyPairRef.current = pair;
      /* 收到明確拒絕的 HTTP 回應（4xx、408 除外）代表後端沒換金鑰；逾時、沒回應或
         反向代理回 502／504 時結果不明，後端可能已換好金鑰，舊設定檔已經不能用 */
      if (isRegistrationUncertain(err)) {
        /* 留在產生表單等使用者再按一次，免得重讀狀態後切到啟用畫面、使用者拿舊檔去啟用 */
        setRegisterUncertain(true);
        setReplacing(true);
      }
      toast.error(err?.message ?? t("WireGuardConfigDialog.registerFailed"));
      /* 重讀狀態確認後端到底有沒有換好；重讀失敗不蓋掉剛顯示的錯誤 */
      try {
        await cache.refreshManualConfig();
      } catch {
        /* 狀態重讀失敗：錯誤訊息已顯示，留著金鑰對等使用者再按一次產生 */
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
      /* 用自己的金鑰註冊成功，金鑰已換成這把公鑰：之前結果不明留下的金鑰對與警告就不再需要 */
      pendingKeyPairRef.current = null;
      setRegisterUncertain(false);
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
      pendingKeyPairRef.current = null;
      setRegisterUncertain(false);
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
    if (await copyText(text)) {
      setCopied(true);
      clearTimeout(copiedTimerRef.current);
      copiedTimerRef.current = setTimeout(() => setCopied(false), 2000);
    } else {
      toast.error(t("WireGuardConfigDialog.copyFailed"));
    }
  }

  function cancelReplace() {
    setReplacing(false);
    /* 結果不明時只收起表單，金鑰對與警告要留著：後端可能已換好金鑰，舊設定檔可能已不能用，
       使用者回到狀態頁啟用時仍要看到警告，並能再按重新產生用同一把公鑰重送。結果明確時才放棄 */
    if (registerUncertain) return;
    pendingKeyPairRef.current = null;
    setRegisterUncertain(false);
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
          <button type="button" className={styles.btnSecondary} onClick={cancelReplace} disabled={working}>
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
        {registerUncertain && !own && (
          <p className={styles.warnBlock} role="alert">
            <MIcon name="warning" size={16} />
            <span>{t("WireGuardConfigDialog.registerUncertain")}</span>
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

        {registerUncertain && (
          <p className={styles.warnBlock} role="alert">
            <MIcon name="warning" size={16} />
            <span>{t("WireGuardConfigDialog.registerUncertainOnStatus")}</span>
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
