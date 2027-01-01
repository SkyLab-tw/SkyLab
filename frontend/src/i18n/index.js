/**
 * i18n/index.js
 * i18next 初始化。命名空間對應 src/locales/<lang>/<namespace>.json。
 * 預設語言（zh-TW，也是 fallback）靜態打包；en／ja 由 lazyLocaleBackend 在
 * 切換到該語言時才以 dynamic import 載入（三語全部打包會讓每個人首次載入
 * 多下載約 700 KB）。changeLanguage() 會等資源載完才切換，呼叫端不必改。
 *
 * 使用方式：
 *   import { useTranslation } from "react-i18next";
 *   const { t } = useTranslation("resource");
 *   t("resource:someKey")  // 或帶 namespace 呼叫 useTranslation 後直接 t("someKey")
 *
 * 非 React 模組（如 services/*.js）：
 *   import i18n from "@/i18n";
 *   i18n.t("someKey", { ns: "services" });
 */
import i18n from "i18next";
import { initReactI18next } from "react-i18next";

import commonZhTW from "../locales/zh-TW/common.json";
import componentsZhTW from "../locales/zh-TW/components.json";
import servicesZhTW from "../locales/zh-TW/services.json";
import loginZhTW from "../locales/zh-TW/login.json";
import personalZhTW from "../locales/zh-TW/personal.json";
import resourceZhTW from "../locales/zh-TW/resource.json";
import aiZhTW from "../locales/zh-TW/ai.json";
import teachingZhTW from "../locales/zh-TW/teaching.json";
import systemZhTW from "../locales/zh-TW/system.json";
import networkZhTW from "../locales/zh-TW/network.json";

export const SUPPORTED_LANGUAGES = ["zh-TW", "en", "ja"];
export const DEFAULT_LANGUAGE = "zh-TW";
export const LANGUAGE_STORAGE_KEY = "skylab.lang";

export const NAMESPACES = [
  "common",
  "components",
  "services",
  "login",
  "personal",
  "resource",
  "ai",
  "teaching",
  "system",
  "network",
];

/**
 * 非預設語言 chunk 載不到時的重試上限。不要用 i18next 預設值（5 次、每次
 * 等待加倍，全部失敗要等約 10.9 秒）：main.jsx 等 i18nReady 才渲染，第一次
 * 開頁會白畫面這麼久；切換語言也同樣卡住。2 次重試（等 300＋600 毫秒）
 * 擋得住短暫的載入失敗，全部失敗後狀態記 0，下次再選同一語言仍會重新載入。
 */
export const LAZY_LOCALE_RETRY_OPTIONS = {
  maxRetries: 2,
  retryTimeout: 300,
};

/** 瀏覽器的偏好語言，依使用者排的順序；讀不到時是空陣列 */
function browserLanguages() {
  if (typeof navigator === "undefined") return [];
  if (navigator.languages?.length) return navigator.languages;
  return navigator.language ? [navigator.language] : [];
}

/**
 * 依瀏覽器偏好挑語言：照順序找第一個中文／日文／英文（中文不分繁簡都給繁體中文）。
 * 偏好裡一個支援的都沒有時給英文，比預設的中文更可能看得懂；完全讀不到偏好才用預設語言。
 */
export function detectLanguage(languages = browserLanguages()) {
  for (const code of languages) {
    const lower = String(code).toLowerCase();
    if (lower.startsWith("zh")) return "zh-TW";
    if (lower.startsWith("ja")) return "ja";
    if (lower.startsWith("en")) return "en";
  }
  return languages.length ? "en" : DEFAULT_LANGUAGE;
}

/** 使用者在語言選單選過就照選的；沒選過依瀏覽器偏好（偵測結果不存，瀏覽器設定改了會跟著變） */
function initialLanguage() {
  if (typeof window === "undefined") return DEFAULT_LANGUAGE;
  try {
    const stored = window.localStorage.getItem(LANGUAGE_STORAGE_KEY);
    if (SUPPORTED_LANGUAGES.includes(stored)) return stored;
  } catch {
    // localStorage 不可用時（無痕模式等）當作沒選過
  }
  return detectLanguage();
}

// 非預設語言的語系檔：vite 會把每個 JSON 拆成獨立 chunk，用到才下載
const lazyLocales = import.meta.glob(["../locales/en/*.json", "../locales/ja/*.json"]);

/**
 * 載入一個非預設語言的命名空間，結果以 backend 的 callback 回報。
 * 失敗時必須連同真值（空物件）一起回報錯誤：i18next 的 Connector 只有在
 * 錯誤與資料同時存在時才會重試，全部重試失敗後把狀態記成 0，下次切換
 * 語言還會再載入；若只回報錯誤（資料為 null），狀態會被記成 -1，之後
 * changeLanguage 直接略過，同一分頁裡再選同一語言也不會重試。
 */
export function loadLazyLocale(load, callback) {
  load().then(
    (mod) => callback(null, mod.default ?? mod),
    (error) => callback(error, {}),
  );
}

const lazyLocaleBackend = {
  type: "backend",
  init() {},
  read(language, namespace, callback) {
    const load = lazyLocales[`../locales/${language}/${namespace}.json`];
    if (!load) {
      // zh-TW 已靜態打包，其他沒有對應檔案的組合當成空資源（t() 會退回 fallback）
      callback(null, {});
      return;
    }
    loadLazyLocale(load, callback);
  },
};

// <html lang> 跟著介面語言，螢幕閱讀器與瀏覽器的翻譯提示才不會把英文介面當中文
if (typeof document !== "undefined") {
  i18n.on("languageChanged", (lang) => {
    document.documentElement.lang = currentLanguage(lang);
  });
}

/** 初始化（含使用者選的或偵測到的語言的資源）完成；main.jsx 等它再渲染，避免先閃一下中文 */
export const i18nReady = i18n.use(lazyLocaleBackend).use(initReactI18next).init({
  resources: {
    "zh-TW": {
      common: commonZhTW,
      components: componentsZhTW,
      services: servicesZhTW,
      login: loginZhTW,
      personal: personalZhTW,
      resource: resourceZhTW,
      ai: aiZhTW,
      teaching: teachingZhTW,
      system: systemZhTW,
      network: networkZhTW,
    },
  },
  partialBundledLanguages: true,
  lng: initialLanguage(),
  fallbackLng: DEFAULT_LANGUAGE,
  supportedLngs: SUPPORTED_LANGUAGES,
  ns: NAMESPACES,
  defaultNS: "common",
  interpolation: { escapeValue: false },
  returnEmptyString: false,
  ...LAZY_LOCALE_RETRY_OPTIONS,
});

/**
 * 把語系代碼收斂到支援清單內；不支援（或尚未初始化）時退回預設語言。
 * 元件內請傳 useTranslation() 拿到的 i18n.language，切換語言時才會跟著重新 render。
 */
export function currentLanguage(lang = i18n.language) {
  return SUPPORTED_LANGUAGES.includes(lang) ? lang : DEFAULT_LANGUAGE;
}

/** 切換語系並持久化到 localStorage（各處語言選單使用）；非預設語言會先載入語系檔 */
export function setLanguage(lang) {
  if (!SUPPORTED_LANGUAGES.includes(lang)) return undefined;
  const switched = i18n.changeLanguage(lang);
  try {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, lang);
  } catch {
    // localStorage 不可用時（無痕模式等）僅本次 session 生效
  }
  return switched;
}

export default i18n;
