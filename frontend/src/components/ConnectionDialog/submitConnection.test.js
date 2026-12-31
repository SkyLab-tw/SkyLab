/**
 * submitConnection.test.js
 * 蓋住 ConnectionDialog 的送出流程，重點是多筆發布途中失敗的處理：
 * 已經成功的那幾條必須回報出來，呼叫端才知道要先刷新畫面。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";

vi.mock("../../services/firewall", () => ({
  createConnection: vi.fn(),
  createVmRule: vi.fn(),
  publishService: vi.fn(),
  replacePublishedService: vi.fn(),
}));

import { createConnection, createVmRule, publishService, replacePublishedService } from "../../services/firewall";
import { submitEdge, submitEditedService, submitInbound, submitRequest, submitRule } from "./submitConnection";

beforeEach(() => {
  vi.clearAllMocks();
  createConnection.mockResolvedValue({});
  createVmRule.mockResolvedValue({});
  publishService.mockResolvedValue({});
  replacePublishedService.mockResolvedValue({});
});

describe("submitRule", () => {
  test("成功時回傳 rule 結果", async () => {
    const res = await submitRule({ vmid: 101, body: { type: "in", action: "ACCEPT" } });
    expect(createVmRule).toHaveBeenCalledWith(101, { type: "in", action: "ACCEPT" });
    expect(res).toEqual({ ok: true, result: { kind: "rule", vmid: 101 } });
  });

  test("失敗時優先帶出後端訊息", async () => {
    createVmRule.mockRejectedValue(new Error("rule rejected"));
    const res = await submitRule({ vmid: 101, body: {} });
    expect(res.ok).toBe(false);
    expect(res.error).toEqual({ key: "ConnectionDialog.createFailed", text: "rule rejected", timeout: false });
  });

  test("逾時失敗時 error 帶 timeout 旗標", async () => {
    createVmRule.mockRejectedValue({ status: 408, timeout: true, message: "api.requestTimeout" });
    const res = await submitRule({ vmid: 101, body: {} });
    expect(res.ok).toBe(false);
    expect(res.error).toEqual({
      key: "ConnectionDialog.createFailed",
      text: "api.requestTimeout",
      timeout: true,
    });
  });
});

describe("submitInbound：新增發布", () => {
  const publish = [
    { port: 80, protocol: "tcp", mode: "firewall_only" },
    { port: 443, protocol: "tcp", mode: "firewall_only" },
  ];

  test("逐筆發布並回報總數", async () => {
    const res = await submitInbound({ vmid: 101, publish, raw: [] });
    expect(publishService).toHaveBeenCalledTimes(2);
    expect(res).toEqual({ ok: true, result: { kind: "publish", vmid: 101, count: 2 } });
  });

  test("無 port 協定另外走 createConnection，並計入總數", async () => {
    const raw = [{ port: 0, protocol: "icmp" }];
    const res = await submitInbound({ vmid: 101, publish, raw });
    expect(createConnection).toHaveBeenCalledWith({
      source_vmid: null,
      target_vmid: 101,
      ports: raw,
      direction: "one_way",
    });
    expect(res.result.count).toBe(3);
  });

  test("只有無 port 協定時不呼叫 publishService", async () => {
    const res = await submitInbound({ vmid: 101, publish: [], raw: [{ port: 0, protocol: "icmp" }] });
    expect(publishService).not.toHaveBeenCalled();
    expect(res.result.count).toBe(1);
  });

  test("第二筆失敗時回報已成功一筆，並帶出是哪個 port", async () => {
    publishService
      .mockResolvedValueOnce({})
      .mockRejectedValueOnce(new Error("port in use"));

    const res = await submitInbound({ vmid: 101, publish, raw: [] });
    expect(res.ok).toBe(false);
    expect(res.partialDone).toBe(1);
    expect(res.error.key).toBe("ConnectionDialog.partialFailed");
    expect(res.error.timeout).toBe(false);
    expect(res.error.params).toEqual({ done: 1, port: "443/tcp", message: "port in use" });
  });

  test("第二筆逾時時 error 帶 timeout 旗標，並回報已成功的一筆", async () => {
    publishService
      .mockResolvedValueOnce({})
      .mockRejectedValueOnce({ status: 408, timeout: true, message: "api.requestTimeout" });

    const res = await submitInbound({ vmid: 101, publish, raw: [] });
    expect(res.ok).toBe(false);
    expect(res.partialDone).toBe(1);
    expect(res.published).toEqual(["80/tcp"]);
    expect(res.error).toEqual({
      key: "ConnectionDialog.partialFailed",
      timeout: true,
      params: { done: 1, port: "443/tcp", message: "api.requestTimeout" },
    });
  });

  test("第一筆就失敗時 partialDone 為 0，且不再送出後續", async () => {
    publishService.mockRejectedValue(new Error("boom"));
    const res = await submitInbound({ vmid: 101, publish, raw: [] });
    expect(publishService).toHaveBeenCalledTimes(1);
    expect(res.partialDone).toBe(0);
    expect(res.error.params.port).toBe("80/tcp");
  });

  test("後端沒給訊息時留空，讓呼叫端填通用文案", async () => {
    publishService.mockRejectedValue({});
    const res = await submitInbound({ vmid: 101, publish, raw: [] });
    expect(res.error.params.message).toBeNull();
  });

  test("發布都成功但 raw 失敗時，回 partialFailed 並帶出已完成筆數與失敗的協定", async () => {
    createConnection.mockRejectedValue(new Error("conn failed"));
    const res = await submitInbound({
      vmid: 101,
      publish,
      raw: [{ port: 0, protocol: "icmp" }],
    });
    expect(res.ok).toBe(false);
    expect(res.partialDone).toBe(2);
    expect(res.published).toEqual(["80/tcp", "443/tcp"]);
    expect(res.error).toEqual({
      key: "ConnectionDialog.partialFailed",
      timeout: false,
      params: { done: 2, port: "icmp", message: "conn failed" },
    });
  });

  test("raw 有多個無 port 協定時，失敗訊息列出全部協定", async () => {
    createConnection.mockRejectedValue(new Error("conn failed"));
    const res = await submitInbound({
      vmid: 101,
      publish,
      raw: [
        { port: 0, protocol: "icmp" },
        { port: 0, protocol: "icmpv6" },
      ],
    });
    expect(res.error.params).toEqual({ done: 2, port: "icmp, icmpv6", message: "conn failed" });
  });

  test("只有 raw 且失敗時沒有已完成筆數，仍用一般錯誤訊息", async () => {
    createConnection.mockRejectedValue(new Error("conn failed"));
    const res = await submitInbound({
      vmid: 101,
      publish: [],
      raw: [{ port: 0, protocol: "icmp" }],
    });
    expect(res.ok).toBe(false);
    expect(res.partialDone).toBe(0);
    expect(res.error).toEqual({ key: "ConnectionDialog.createFailed", text: "conn failed", timeout: false });
  });

  test("只有 raw 且逾時時 error 帶 timeout 旗標", async () => {
    createConnection.mockRejectedValue({ status: 408, timeout: true, message: "api.requestTimeout" });
    const res = await submitInbound({
      vmid: 101,
      publish: [],
      raw: [{ port: 0, protocol: "icmp" }],
    });
    expect(res.ok).toBe(false);
    expect(res.error).toEqual({
      key: "ConnectionDialog.createFailed",
      text: "api.requestTimeout",
      timeout: true,
    });
  });
});

describe("submitEdge", () => {
  test("出站帶 null 當作網際網路那一端", async () => {
    const ports = [{ port: 0, protocol: "tcp" }];
    const res = await submitEdge({
      sourceVmid: 101,
      targetVmid: null,
      ports,
      direction: "one_way",
    });
    expect(createConnection).toHaveBeenCalledWith({
      source_vmid: 101,
      target_vmid: null,
      ports,
      direction: "one_way",
    });
    expect(res.result).toEqual({ kind: "connection", source_vmid: 101, target_vmid: null });
  });

  test("VM 對 VM 照實帶出方向", async () => {
    await submitEdge({
      sourceVmid: 101,
      targetVmid: 102,
      ports: [{ port: 5432, protocol: "tcp" }],
      direction: "bidirectional",
    });
    expect(createConnection.mock.calls[0][0].direction).toBe("bidirectional");
  });

  test("失敗時帶出後端訊息", async () => {
    createConnection.mockRejectedValue(new Error("nope"));
    const res = await submitEdge({ sourceVmid: 101, targetVmid: 102, ports: [], direction: "one_way" });
    expect(res.ok).toBe(false);
    expect(res.error.text).toBe("nope");
  });
});

describe("submitEditedService", () => {
  const current = { port: 22, protocol: "tcp" };
  const publish = [{ port: 22, protocol: "tcp", mode: "port_forward", external_port: 30022 }];

  test("成功時走替換端點並回報一筆", async () => {
    const res = await submitEditedService({ vmid: 101, current, publish, raw: [] });
    expect(replacePublishedService).toHaveBeenCalledWith(101, current, publish[0]);
    expect(res).toEqual({ ok: true, result: { kind: "publish", vmid: 101, count: 1 } });
  });

  test("不是恰好一筆發布時不呼叫替換端點", async () => {
    const res = await submitEditedService({ vmid: 101, current, publish: [], raw: [] });
    expect(res).toEqual({ ok: false, error: { key: "ConnectionDialog.portsRequired" } });
    expect(replacePublishedService).not.toHaveBeenCalled();
  });

  test("還有無 port 協定要走連線時不呼叫替換端點", async () => {
    const res = await submitEditedService({
      vmid: 101,
      current,
      publish,
      raw: [{ port: 0, protocol: "icmp" }],
    });
    expect(res).toEqual({ ok: false, error: { key: "ConnectionDialog.portsRequired" } });
    expect(replacePublishedService).not.toHaveBeenCalled();
  });

  test("失敗時帶出後端訊息", async () => {
    replacePublishedService.mockRejectedValue(new Error("replace rejected"));
    const res = await submitEditedService({ vmid: 101, current, publish, raw: [] });
    expect(res.ok).toBe(false);
    expect(res.error).toEqual({
      key: "ConnectionDialog.createFailed",
      text: "replace rejected",
      timeout: false,
    });
  });

  test("逾時失敗時保留 status 與 timeout 旗標", async () => {
    replacePublishedService.mockRejectedValue({
      status: 408,
      timeout: true,
      message: "api.requestTimeout",
    });
    const res = await submitEditedService({ vmid: 101, current, publish, raw: [] });
    expect(res.ok).toBe(false);
    expect(res.error).toEqual({
      key: "ConnectionDialog.createFailed",
      text: "api.requestTimeout",
      status: 408,
      timeout: true,
    });
  });
});

/* ── submitRequest：對話框只組描述物件，送去哪由這裡分派 ── */
describe("submitRequest", () => {
  test("rule 交給 createVmRule", async () => {
    const res = await submitRequest({ kind: "rule", vmKey: "101", vmid: 101, body: { type: "in", action: "ACCEPT" } });
    expect(res.ok).toBe(true);
    expect(createVmRule).toHaveBeenCalledWith(101, { type: "in", action: "ACCEPT" });
  });

  test("inbound 逐筆 publishService", async () => {
    const res = await submitRequest({
      kind: "inbound", vmKey: "101", vmid: 101, raw: [],
      publish: [{ port: 80, protocol: "tcp", mode: "port_forward", external_port: 8080 }],
    });
    expect(res.ok).toBe(true);
    expect(publishService).toHaveBeenCalledWith(101, { port: 80, protocol: "tcp", mode: "port_forward", external_port: 8080 });
  });

  test("edge 交給 createConnection，帶方向", async () => {
    const res = await submitRequest({
      kind: "edge", sourceKey: "101", targetKey: "102", sourceVmid: 101, targetVmid: 102,
      ports: [{ port: 22, protocol: "tcp" }], direction: "bidirectional",
    });
    expect(res.ok).toBe(true);
    expect(createConnection).toHaveBeenCalledWith({
      source_vmid: 101, target_vmid: 102, ports: [{ port: 22, protocol: "tcp" }], direction: "bidirectional",
    });
  });
});
