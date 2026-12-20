/**
 * cloudflareSslCoverage.js
 * Cloudflare 免費的 Universal SSL 憑證只涵蓋主網域與下一層（example.com、*.example.com）。
 * 經 Cloudflare 代理（橘色雲）的網域在 zone 底下有兩層以上（a.b.example.com）時，
 * DNS 紀錄建得出來，HTTPS 連線卻會在 Cloudflare 握手失敗。
 *
 * 管理員的設定（平台入口、手動 DNS 紀錄）只提醒不擋：學校在 Cloudflare 買了進階憑證就連得上。
 * 一般使用者發布的網址開頭直接擋（ConnectionDialog 的 isMultiLevelPrefix，後端也擋）。
 */

const clean = (value) => String(value ?? "").trim().toLowerCase().replace(/^\.+|\.+$/g, "");

/**
 * 名稱相對於 zone 的部分；zone 本身或「@」回空字串。
 * 不以 zone 結尾的名稱照 Cloudflare 的寫法當成相對名稱（www → www.example.com）。
 */
export function relativeToZone(name, zoneName) {
  const host = clean(name);
  const zone = clean(zoneName);
  if (!host || host === "@" || host === zone) return "";
  return zone && host.endsWith(`.${zone}`) ? host.slice(0, -(zone.length + 1)) : host;
}

/** 經代理時免費憑證涵蓋不到（zone 底下兩層以上） */
export function beyondUniversalSsl(name, zoneName) {
  return relativeToZone(name, zoneName).includes(".");
}

/** 完整網域屬於哪個 zone：取最長的字尾（b.example.com 與 example.com 都符合時取前者）；都不符合回 null */
export function matchZone(domain, zoneNames) {
  const host = clean(domain);
  if (!host) return null;
  let best = null;
  for (const name of zoneNames ?? []) {
    const zone = clean(name);
    if (zone && (host === zone || host.endsWith(`.${zone}`)) && (!best || zone.length > best.length)) {
      best = zone;
    }
  }
  return best;
}
