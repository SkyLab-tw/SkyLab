/* __SKYLAB_ABOUT__ 由 vite.config.js 在建置時注入（scripts/aboutInfo.mjs）；
   測試或其他工具沒注入時退回最小資料，「關於」分頁仍能顯示授權與連結。
   「關於」分頁與全站的回報問題對話框（送出時附上版本）共用，所以不放在頁面元件裡 */
const FALLBACK = {
  name: "SkyLab",
  version: "",
  commit: "",
  builtAt: "",
  license: "AGPL-3.0",
  repository: "https://github.com/SkyLab-tw/SkyLab",
  dependencies: [],
};

export const aboutInfo =
  typeof __SKYLAB_ABOUT__ !== "undefined" && __SKYLAB_ABOUT__ ? __SKYLAB_ABOUT__ : FALLBACK;
