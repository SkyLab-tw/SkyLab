/**
 * 產生一個 UUID v4（小寫、含連字號）。
 *
 * crypto.randomUUID 只有 secure context（https 或 localhost）才有；用 http://<IP 或主機名> 開站時
 * 是 undefined，直接呼叫會丟 TypeError。getRandomValues 沒有這個限制，所以退回時自己組出
 * 同樣格式的 UUID（後端的欄位以 uuid.UUID 驗證）。
 */
export function randomUuid() {
  const cryptoObj = globalThis.crypto;
  if (typeof cryptoObj.randomUUID === "function") return cryptoObj.randomUUID();
  const bytes = cryptoObj.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
  bytes[8] = (bytes[8] & 0x3f) | 0x80; // RFC 4122 variant
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
