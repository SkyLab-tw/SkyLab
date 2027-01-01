/**
 * LoginPreflightPage — 每次登入後的服務檢查畫面。
 *
 * 登入成功時 AuthContext 立起 loginPreflightPending，App 在所有其他閘門之前只渲染這一頁。
 * 底層打 GET /users/me/preflight，真的檢查 DB、Redis、worker、PVE、Gateway、AI：
 * - 學生／老師：看到包裝過的冒險文案，每項下面再用一行白話說明它管哪些功能（打叉時看得懂壞在哪）；
 *   有任何一項失敗就警告「打叉的功能暫時不能用」，
 *   可以重新檢查、登出，或仍要繼續進入（並請他們通知管理員）
 * - 管理員：看到真實服務名稱與錯誤細節，失敗時可以略過繼續，或直接前往資源監控
 * 全部通過就自動進入系統。
 * 檢查本身走 TanStack Query（queries/preflight.js，每一輪一個 key、用完即丟），逐項打勾的動畫在這裡。
 */

import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import MIcon from "../../components/MIcon";
import { useAuth } from "../../contexts/AuthContext";
import { useLoadError } from "../../hooks/useQueryLoadState";
import { useLoginPreflightQuery } from "../../queries/preflight";
import { isAdminUser } from "../../utils/roles";
import shell from "../setup/SetupPage.module.scss";
import styles from "./LoginPreflightPage.module.scss";

const CHECK_KEYS = ["database", "redis", "worker", "pve", "gateway", "ai"];

/* 管理員看的真實名稱（產品名不翻譯）；細節列用後端回的元件 label */
const ADMIN_LABELS = {
  database: "PostgreSQL",
  redis: "Redis",
  worker: "Worker (arq)",
  pve: "Proxmox VE",
  gateway: "Gateway",
  ai: "AI Gateway (LiteLLM)",
};

/* 圈圈至少轉這麼久，太快跑完反而像沒檢查 */
const MIN_CHECK_MS = 900;
/* 結果回來後逐項打勾的間隔 */
const REVEAL_STEP_MS = 260;
/* 全部通過後停一下讓人看到「準備完成」再進入 */
const DONE_PAUSE_MS = 700;

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/* 第一輪檢查用後端快取（同一批人同時登入不會各探測一次）；管理員按重新檢查才略過快取 */
const FIRST_RUN = Object.freeze({ attempt: 0, refresh: false });
const CHECKING = Object.freeze({ phase: "checking", result: null, revealed: 0, error: null });

/** 單項的狀態：checking（圈圈轉）／ok／fail／skipped／unknown（檢查請求本身失敗，沒拿到任何結果） */
function rowStatus(key, index, state) {
  /* 整份檢查都沒回來時不能把每一項都說成壞掉：六列一律「未知」，
     學生端也不要沿用「打叉的功能暫時不能用」的文案（見下方 errorTitle／errorNotice） */
  if (state.phase === "error") return "unknown";
  if (index >= state.revealed) return "checking";
  const check = state.result?.checks?.find((item) => item.key === key);
  return check?.status ?? "skipped";
}

function StatusRing({ status }) {
  return (
    <span className={`${styles.ring} ${styles[`ring_${status}`] ?? ""}`} aria-hidden="true">
      {status === "ok" && <MIcon name="check" size={16} />}
      {status === "fail" && <MIcon name="close" size={16} />}
      {status === "skipped" && <MIcon name="remove" size={16} />}
      {status === "unknown" && <MIcon name="help" size={16} />}
    </span>
  );
}

function formatComponent(component, t) {
  const parts = [];
  if (component.detail) parts.push(component.detail);
  if (component.latency_ms != null && component.status !== "down") {
    parts.push(t("LoginPreflight.latency", { ms: Math.round(component.latency_ms) }));
  }
  return parts.join(" · ");
}

export default function LoginPreflightPage() {
  const { t } = useTranslation("login");
  const navigate = useNavigate();
  const { user, logout, finishLoginPreflight } = useAuth();
  const admin = isAdminUser(user);
  /* 第幾輪檢查：按「重新檢查」換下一輪（新的 query key），畫面回到全部轉圈圈 */
  const [run, setRun] = useState(FIRST_RUN);
  /* 結果回來後逐項打勾的進度；只對應拿到它的那一份結果 */
  const [reveal, setReveal] = useState(null);

  const preflightQuery = useLoginPreflightQuery({
    attempt: run.attempt,
    refresh: run.refresh,
    minDurationMs: MIN_CHECK_MS,
  });
  const result = preflightQuery.data;
  const { error: loadError } = useLoadError(preflightQuery);
  // 舊版後端沒有這個端點：不能因此擋住所有人（不顯示錯誤，直接進入）
  const unsupported = loadError?.status === 404;

  useEffect(() => {
    if (unsupported) finishLoginPreflight();
  }, [unsupported, finishLoginPreflight]);

  useEffect(() => {
    if (result === undefined) return undefined;
    let alive = true;
    (async () => {
      for (let revealed = 1; revealed <= CHECK_KEYS.length; revealed += 1) {
        if (!alive) return;
        setReveal({ phase: "checking", result, revealed, error: null });
        await wait(REVEAL_STEP_MS);
      }
      if (!alive) return;

      if (result?.ok) {
        setReveal({ phase: "passed", result, revealed: CHECK_KEYS.length, error: null });
        await wait(DONE_PAUSE_MS);
        if (alive) finishLoginPreflight();
      } else {
        setReveal({ phase: "failed", result, revealed: CHECK_KEYS.length, error: null });
      }
    })();
    return () => {
      alive = false;
    };
  }, [result, finishLoginPreflight]);

  let state = CHECKING;
  if (loadError && !unsupported) {
    state = { phase: "error", result: null, revealed: CHECK_KEYS.length, error: loadError };
  } else if (result !== undefined && reveal?.result === result) {
    state = reveal;
  }

  const checking = state.phase === "checking";
  const failed = state.phase === "failed" || state.phase === "error";
  const role = admin ? "admin" : "user";

  let title = t(`LoginPreflight.${role}.title`);
  if (state.phase === "passed") title = t(`LoginPreflight.${role}.passedTitle`);
  if (state.phase === "failed") title = t(`LoginPreflight.${role}.failedTitle`);
  if (state.phase === "error") {
    /* 檢查請求本身失敗時沒有任何一項的結果，學生端也不能說成「部分功能不能用」 */
    title = admin ? t("LoginPreflight.admin.errorTitle") : t("LoginPreflight.user.errorTitle");
  }

  const skip = () => finishLoginPreflight();
  const openMonitoring = () => {
    finishLoginPreflight();
    navigate("/monitoring");
  };

  return (
    <main className={shell.page}>
      {/* 背景不疊登入頁的光暈色球，直接露出全站主題背景（body::before），
          檢查完進入系統時背景不會突然換一套 */}
      <section
        className={`${shell.card} ${styles.card} ${admin ? styles.card_admin : ""}`}
        aria-busy={checking}
      >
        <header className={shell.header}>
          <span
            className={`${styles.hero} ${failed ? styles.hero_fail : ""} ${
              state.phase === "passed" ? styles.hero_ok : ""
            }`}
            aria-hidden="true"
          >
            <MIcon
              name={failed ? "error" : admin ? "monitor_heart" : "rocket_launch"}
              size={32}
            />
          </span>
          <h1 className={shell.title}>{title}</h1>
          {!failed && (
            <p className={styles.subtitle}>
              {state.phase === "passed"
                ? t(`LoginPreflight.${role}.passedDesc`)
                : t(`LoginPreflight.${role}.desc`)}
            </p>
          )}
        </header>

        <ul className={styles.checklist} aria-label={t("LoginPreflight.checklistLabel")}>
          {CHECK_KEYS.map((key, index) => {
            const status = rowStatus(key, index, state);
            // 學生／老師看不到「沒設定」這件事：沒啟用的功能對他們來說就是沒問題
            const shown = !admin && status === "skipped" ? "ok" : status;
            const check = state.result?.checks?.find((item) => item.key === key);
            const components = admin && index < state.revealed ? check?.components ?? [] : [];
            return (
              <li key={key} className={`${styles.row} ${styles[`row_${shown}`] ?? ""}`}>
                <StatusRing status={shown} />
                <div className={styles.rowBody}>
                  <div className={styles.rowHead}>
                    <span className={styles.rowLabel}>
                      {admin ? ADMIN_LABELS[key] : t(`LoginPreflight.steps.${key}`)}
                    </span>
                    {admin && (
                      <span className={`${styles.rowStatus} ${styles[`rowStatus_${shown}`] ?? ""}`}>
                        {t(`LoginPreflight.status.${shown}`)}
                      </span>
                    )}
                  </div>
                  {!admin && <span className={styles.rowHint}>{t(`LoginPreflight.hints.${key}`)}</span>}
                  {components.length > 0 && (
                    <ul className={styles.components}>
                      {components.map((component, i) => {
                        const text = formatComponent(component, t);
                        // 只有一個元件時名稱就是這一列本身，不重複顯示；多個（多條 PVE 連線）才逐一標名
                        const showLabel = components.length > 1;
                        if (!showLabel && !text) return null;
                        const broken = component.status === "down" || component.status === "unknown";
                        return (
                          <li key={`${component.label}-${i}`}>
                            {showLabel && (
                              <span className={styles.componentLabel}>{component.label}</span>
                            )}
                            {text && (
                              <span
                                className={`${styles.componentDetail} ${
                                  broken ? styles.componentDetail_fail : ""
                                }`}
                              >
                                {text}
                              </span>
                            )}
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>
              </li>
            );
          })}
        </ul>

        {failed && (
          <div className={`${shell.notice} ${styles.notice_fail}`} role="alert">
            <MIcon name={admin ? "info" : "warning"} size={20} />
            <span>
              {admin
                ? state.phase === "error"
                  ? t("LoginPreflight.admin.errorNotice", {
                      message: state.error?.message || String(state.error?.status ?? ""),
                    })
                  : t("LoginPreflight.admin.failedNotice")
                : state.phase === "error"
                  ? t("LoginPreflight.user.errorNotice")
                  : t("LoginPreflight.user.failedNotice")}
            </span>
          </div>
        )}

        {failed && (
          <div className={shell.actions}>
            <button type="button" className={styles.btnGhost} onClick={logout}>
              <MIcon name="logout" size={18} />
              {t("LoginPreflight.logout")}
            </button>
            <div className={shell.actionGroup}>
              <button
                type="button"
                className={shell.btnSecondary}
                onClick={() => setRun((prev) => ({ attempt: prev.attempt + 1, refresh: admin }))}
              >
                <MIcon name="refresh" size={18} />
                {t("LoginPreflight.retry")}
              </button>
              {admin && (
                <button type="button" className={shell.btnSecondary} onClick={openMonitoring}>
                  <MIcon name="monitor_heart" size={18} />
                  {t("LoginPreflight.admin.openMonitoring")}
                </button>
              )}
              {/* 學生／老師也能帶著警告繼續；壞掉的功能在各頁面自己會報錯 */}
              <button type="button" className={shell.btnPrimary} onClick={skip}>
                {t(`LoginPreflight.${role}.skip`)}
                <MIcon name="arrow_forward" size={18} />
              </button>
            </div>
          </div>
        )}
      </section>
    </main>
  );
}
