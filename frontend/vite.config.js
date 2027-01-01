import { defineConfig, loadEnv } from "vite";
import react, { reactCompilerPreset } from "@vitejs/plugin-react";
import babel from "@rolldown/plugin-babel";
import path from "path";
import { buildAboutInfo } from "./scripts/aboutInfo.mjs";

export default defineConfig(({ mode }) => {
  const rootEnv = loadEnv(mode, path.resolve(import.meta.dirname, ".."), "");
  const frontendPort = Number(
    process.env.FRONTEND_PORT || process.env.PORT || rootEnv.FRONTEND_HOST_PORT,
  ) || 5173;
  const backendPort = Number(
    process.env.BACKEND_PORT || rootEnv.BACKEND_HOST_PORT,
  ) || 8000;
  // 「關於」分頁的原始碼連結覆寫：shell 環境變數優先，否則用根目錄 .env 的值
  const repoUrl = process.env.SKYLAB_REPO_URL || rootEnv.SKYLAB_REPO_URL;

  return {
    define: {
      // 帳號設定「關於」分頁：版本、commit、授權與直接依賴清單，建置時從 package.json 產生
      __SKYLAB_ABOUT__: JSON.stringify(
        buildAboutInfo(import.meta.dirname, repoUrl),
      ),
    },
    plugins: [
      react(),
      // React Compiler：建置時自動 memo 化元件與 hook，取代手寫 useMemo／useCallback。
      // 違反 hooks 規則的元件會被整個略過（不報錯），既有行為不變。
      // plugin-react 6 不再接受 babel 選項，要經 @rolldown/plugin-babel 掛 preset。
      // @babel/core 停在 7：用 8 編譯時，解構參數有預設值的元件與 hook 會整批被略過。
      babel({ presets: [reactCompilerPreset()] }),
    ],
    server: {
      host: process.env.HOST || "127.0.0.1",
      port: frontendPort,
      // 前端開發埠與本機 CORS/代理設定固定對齊；占用時直接失敗，
      // 避免 Vite 靜默改用下一個埠造成前端與後端 origin 不一致。
      strictPort: true,
      // VITE_API_URL 留空（same-origin）時，/api 由 dev server 轉發到後端，
      // 讓 dev server 不必落在後端 CORS 白名單的埠
      proxy: {
        "/api": {
          target: `http://localhost:${backendPort}`,
          changeOrigin: true,
          ws: true,
        },
        "/ws": {
          target: `http://localhost:${backendPort}`,
          changeOrigin: true,
          ws: true,
        },
      },
    },
    resolve: {
      alias: {
        "@": path.resolve(import.meta.dirname, "src"),
      },
    },
    test: {
      setupFiles: ["./vitest.setup.js"],
    },
    css: {
      preprocessorOptions: {
        scss: {
          additionalData: `
          @use "@/assets/styles/variables" as *;
          @use "@/assets/styles/mixins" as *;
        `,
        },
      },
    },
  };
});
