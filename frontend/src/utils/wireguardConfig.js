/**
 * 手動匯入用的 WireGuard 設定檔：金鑰在瀏覽器裡產生，私鑰只寫進使用者下載的那份檔案，
 * 送給後端的只有公鑰。
 */

/* 檔名就是匯入後的通道名稱；桌面端的通道叫 SkyLab，這裡要用不同的名字 */
export const WIREGUARD_CONFIG_FILENAME = "skylab-manual.conf";

const KEY_BYTES = 32;

function toBase64(bytes) {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

function fromBase64(text) {
  const binary = atob(text);
  return Uint8Array.from(binary, (char) => char.charCodeAt(0));
}

function fromBase64Url(text) {
  const base64 = text.replace(/-/g, "+").replace(/_/g, "/");
  return fromBase64(base64.padEnd(Math.ceil(base64.length / 4) * 4, "="));
}

function unsupported(cause) {
  const error = new Error("This browser cannot generate WireGuard keys", { cause });
  error.code = "unsupported";
  return error;
}

/**
 * 產生一對 WireGuard 金鑰（X25519），回傳 base64 的 { privateKey, publicKey }。
 * 瀏覽器不支援時丟出 code 為 "unsupported" 的錯誤，畫面改請使用者貼上自己的公鑰。
 */
export async function generateWireGuardKeyPair(subtle = globalThis.crypto?.subtle) {
  if (!subtle) throw unsupported();
  let jwk;
  try {
    const pair = await subtle.generateKey({ name: "X25519" }, true, ["deriveBits"]);
    jwk = await subtle.exportKey("jwk", pair.privateKey);
  } catch (cause) {
    throw unsupported(cause);
  }
  const privateKey = fromBase64Url(jwk.d);
  /* 跟 `wg genkey` 一樣先修整好。X25519 運算本來就會做同樣的修整，公鑰不受影響 */
  privateKey[0] &= 248;
  privateKey[31] = (privateKey[31] & 127) | 64;
  return { privateKey: toBase64(privateKey), publicKey: toBase64(fromBase64Url(jwk.x)) };
}

/** 是不是一把可用的 WireGuard 金鑰：32 個位元組的 base64，且不是全零 */
export function isWireGuardKey(value) {
  const text = String(value ?? "").trim();
  if (!/^[A-Za-z0-9+/]{43}=$/.test(text)) return false;
  const bytes = fromBase64(text);
  return bytes.length === KEY_BYTES && bytes.some((byte) => byte !== 0);
}

/**
 * 組出 .conf 的內容。config 是後端回的連線設定；不給 privateKey 就不寫那一行
 * （使用者用自己的金鑰時，把其餘內容貼進自己的通道設定）。
 */
export function buildWireGuardConfig({ privateKey, config }) {
  const lines = ["[Interface]"];
  if (privateKey) lines.push(`PrivateKey = ${privateKey}`);
  lines.push(
    `Address = ${config.interface_address}`,
    "",
    "[Peer]",
    `PublicKey = ${config.gateway_public_key}`,
    `Endpoint = ${config.endpoint}`,
    `AllowedIPs = ${config.allowed_ips.join(", ")}`,
  );
  if (config.persistent_keepalive) lines.push(`PersistentKeepalive = ${config.persistent_keepalive}`);
  return `${lines.join("\n")}\n`;
}
