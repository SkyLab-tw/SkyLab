/**
 * submitConnection.js
 * ConnectionDialog 的送出流程：呼叫 API 並整理結果，不碰 UI。
 *
 * 成功與失敗都回傳同一種結構，呼叫端據此決定顯示什麼、要不要通知外部重新載入：
 *   { ok: true,  result: {...} }
 *   { ok: false, error: { key, text?, params? }, partialDone?: number, published?: string[] }
 *
 * partialDone 是入站多筆發布途中失敗時「已經成功幾筆」，
 * 呼叫端要據此先通知外部刷新，否則畫面會看不到已經生效的那幾條。
 * published 是已成功的那幾筆（"port/protocol"），呼叫端要把它們從表單拿掉：
 * 後端不接受重複發布同一個 port，留著的話重送會卡在第一筆。
 */

import { createConnection, createVmRule, publishService, replacePublishedService } from "../../services/firewall";

/** API 失敗一律優先顯示後端訊息，沒有才退回通用文案；逾時帶旗標，呼叫端據此判斷後端可能仍在處理 */
const apiError = (err) => ({
  ok: false,
  error: {
    key: "ConnectionDialog.createFailed",
    text: err?.message,
    timeout: Boolean(err?.timeout || err?.status === 408),
  },
});

export async function submitRule({ vmid, body }) {
  try {
    await createVmRule(vmid, body);
    return { ok: true, result: { kind: "rule", vmid } };
  } catch (err) {
    return apiError(err);
  }
}

export async function submitInbound({ vmid, publish, raw = [] }) {
  let done = 0;
  const published = [];
  for (const payload of publish) {
    try {
      await publishService(vmid, payload);
    } catch (err) {
      return {
        ok: false,
        partialDone: done,
        published,
        error: {
          key: "ConnectionDialog.partialFailed",
          timeout: Boolean(err?.timeout || err?.status === 408),
          params: {
            done,
            port: `${payload.port}/${payload.protocol}`,
            message: err?.message ?? null,
          },
        },
      };
    }
    done += 1;
    published.push(`${payload.port}/${payload.protocol}`);
  }

  if (raw.length > 0) {
    try {
      await createConnection({
        source_vmid: null,
        target_vmid: vmid,
        ports: raw,
        direction: "one_way",
      });
    } catch (err) {
      if (done > 0) {
        /* 前面幾筆已經發布成功：和 publish 失敗一樣回 partialFailed，
           否則畫面只剩後端原文，使用者會以為前面幾筆也失敗了 */
        return {
          ok: false,
          partialDone: done,
          published,
          error: {
            key: "ConnectionDialog.partialFailed",
            timeout: Boolean(err?.timeout || err?.status === 408),
            params: {
              done,
              port: raw.map((entry) => entry.protocol).join(", "),
              message: err?.message ?? null,
            },
          },
        };
      }
      return { ...apiError(err), partialDone: done, published };
    }
  }

  return { ok: true, result: { kind: "publish", vmid, count: done + raw.length } };
}

/**
 * 編輯既有對外服務：只換這一個 port 的發布方式，走替換端點（失敗時後端還原舊服務）。
 * 逾時時後端可能還在處理，錯誤保留 status／timeout，呼叫端才能判斷要提示可能仍在套用。
 */
export async function submitEditedService({ vmid, current, publish, raw = [] }) {
  if (raw.length > 0 || publish.length !== 1) {
    return { ok: false, error: { key: "ConnectionDialog.portsRequired" } };
  }
  try {
    await replacePublishedService(vmid, current, publish[0]);
    return { ok: true, result: { kind: "publish", vmid, count: 1 } };
  } catch (err) {
    const error = {
      key: "ConnectionDialog.createFailed",
      text: err?.message,
      timeout: Boolean(err?.timeout || err?.status === 408),
    };
    if (err?.status != null) error.status = err.status;
    return { ok: false, error };
  }
}

/**
 * 對話框送出的統一入口：依 request.kind 分派到上面三個函式。
 * 課程環境模板不打這裡——它把同樣的 request 收進規格陣列（見 onSubmit prop）。
 */
export async function submitRequest(request) {
  if (request.kind === "rule") {
    return submitRule({ vmid: request.vmid, body: request.body });
  }
  if (request.kind === "inbound") {
    return submitInbound({
      vmid: request.vmid,
      publish: request.publish,
      raw: request.raw,
    });
  }
  return submitEdge({
    sourceVmid: request.sourceVmid,
    targetVmid: request.targetVmid,
    ports: request.ports,
    direction: request.direction,
  });
}

export async function submitEdge({ sourceVmid, targetVmid, ports, direction }) {
  try {
    await createConnection({
      source_vmid: sourceVmid,
      target_vmid: targetVmid,
      ports,
      direction,
    });
    return {
      ok: true,
      result: { kind: "connection", source_vmid: sourceVmid, target_vmid: targetVmid },
    };
  } catch (err) {
    return apiError(err);
  }
}
