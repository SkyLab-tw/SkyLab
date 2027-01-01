import { Navigate, useLocation } from "react-router-dom";

function hashParam(hash, name) {
  return new URLSearchParams((hash ?? "").replace(/^#/, "")).get(name) ?? "";
}

/** 是否帶重設密碼 token：查詢字串（舊信件）與 URL 片段（新信件）都認。
 *  只看呼叫端傳入的 search／hash，不讀 window.location：LoginPage 載入後
 *  會用 replaceState 把 token 從網址清掉，此時 router 的 location 還留著
 *  片段，App 依 router 判斷才不會把正在重設密碼的人導走。片段不會送到
 *  伺服器，所以新信件的 token 不會寫進 access log。 */
export function hasResetToken(search, hash) {
  if (new URLSearchParams(search ?? "").get("token")) return true;
  return Boolean(hashParam(hash, "token"));
}

/** 重設密碼信的連結導到 /login 時必須保留 token，否則 LoginPage 讀不到
 *  只會顯示一般登入表單。片段裡的 token 保留在片段裡；舊的查詢字串連結
 *  則原樣保留查詢字串。 */
export function buildResetRedirectTarget(search, hash) {
  const hashToken = hashParam(hash, "token");
  if (hashToken) {
    return { pathname: "/login", search: "", hash: `#token=${encodeURIComponent(hashToken)}` };
  }
  return { pathname: "/login", search: search ?? "" };
}

export default function ResetPasswordRedirect() {
  const { search, hash } = useLocation();
  return <Navigate to={buildResetRedirectTarget(search, hash)} replace />;
}
