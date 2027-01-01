import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES } from "../../i18n";
import styles from "./RotatingWelcome.module.scss";

const HOLD_MS = 2100;
const FADE_MS = 400;

/* 系統設定「減少動態效果」時為 true，設定變動會即時跟上 */
function usePrefersReducedMotion() {
  const query = "(prefers-reduced-motion: reduce)";
  const [reduced, setReduced] = useState(() => typeof window !== "undefined" && Boolean(window.matchMedia?.(query).matches));
  useEffect(() => {
    const mq = window.matchMedia?.(query);
    if (!mq) return undefined;
    const onChange = () => setReduced(mq.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  return reduced;
}

/**
 * 歡迎語輪播（h1）：同一句歡迎語依序用每種支援語言顯示，還沒選語言的人也看得懂。
 * 初始化精靈與首次登入引導的歡迎畫面共用。
 *
 * - 從目前介面語言開始輪，換了介面語言就從那個語言重新開始
 * - 離場動畫只在換句前一刻才播：分頁在背景被節流時文字仍停在畫面上，不會變空白
 * - 螢幕閱讀器只讀目前介面語言那一句；系統要求減少動態效果時停在目前語言、不輪播
 *
 * @param {string} i18nKey   歡迎語的翻譯 key
 * @param {string} ns        翻譯 namespace，預設 login
 * @param {string} className h1 的樣式（字級、顏色由頁面決定）
 */
export default function RotatingWelcome({ i18nKey, ns = "login", className }) {
  const { t, i18n } = useTranslation(ns);
  const reducedMotion = usePrefersReducedMotion();
  const current = SUPPORTED_LANGUAGES.includes(i18n.language) ? i18n.language : DEFAULT_LANGUAGE;
  // 已載入的語言用 state 保存：載入完成後更新 state 才會讓 greetings 重算，
  // 直接在 render 查 hasResourceBundle 會被編譯器的快取沿用舊結果。
  const [loadedLangs, setLoadedLangs] = useState(() =>
    SUPPORTED_LANGUAGES.filter((lang) => i18n.hasResourceBundle(lang, ns)),
  );

  // en／ja 的語系檔是切換到該語言時才載入的，getFixedT 不會觸發載入，
  // 未載入的語言會退回 fallback 語言，輪播就會重複顯示同一句。
  // 先載入缺的語言，載入完成前只輪播已經載入的語言。
  useEffect(() => {
    setLoadedLangs(SUPPORTED_LANGUAGES.filter((lang) => i18n.hasResourceBundle(lang, ns)));
    const missing = SUPPORTED_LANGUAGES.filter((lang) => !i18n.hasResourceBundle(lang, ns));
    if (missing.length === 0) return undefined;
    let cancelled = false;
    void Promise.resolve(i18n.loadLanguages(missing)).then(
      () => {
        if (!cancelled) {
          setLoadedLangs(SUPPORTED_LANGUAGES.filter((lang) => i18n.hasResourceBundle(lang, ns)));
        }
      },
      () => {
        if (!cancelled) {
          setLoadedLangs(SUPPORTED_LANGUAGES.filter((lang) => i18n.hasResourceBundle(lang, ns)));
        }
      },
    );
    return () => {
      cancelled = true;
    };
  }, [i18n, ns]);

  // 還沒有任何語言載入時，仍顯示全部（getFixedT 會退回 fallback），避免畫面空白
  const greetings = (loadedLangs.length > 0 ? loadedLangs : SUPPORTED_LANGUAGES).map((lang) => ({
    lang,
    text: i18n.getFixedT(lang, ns)(i18nKey),
  }));
  let startIndex = 0;
  for (let i = 0; i < greetings.length; i += 1) {
    if (greetings[i].lang === current) {
      startIndex = i;
      break;
    }
  }
  const [index, setIndex] = useState(startIndex);
  const [leaving, setLeaving] = useState(false);

  useEffect(() => {
    setIndex(startIndex);
    setLeaving(false);
  }, [startIndex]);

  useEffect(() => {
    if (reducedMotion) return undefined;
    const leaveTimer = setTimeout(() => setLeaving(true), HOLD_MS);
    const nextTimer = setTimeout(() => {
      setLeaving(false);
      setIndex((i) => (i + 1) % greetings.length);
    }, HOLD_MS + FADE_MS);
    return () => {
      clearTimeout(leaveTimer);
      clearTimeout(nextTimer);
    };
  }, [index, reducedMotion, greetings.length]);

  const shown = greetings[reducedMotion ? startIndex : index];
  return (
    <h1 className={className}>
      <span className={styles.srOnly}>{t(i18nKey)}</span>
      <span className={styles.rotator} aria-hidden="true">
        <span key={shown.lang} lang={shown.lang} className={`${styles.text} ${leaving ? styles.leaving : ""}`}>
          {shown.text}
        </span>
      </span>
    </h1>
  );
}
