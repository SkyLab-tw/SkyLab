import { describe, expect, test } from "vitest";
import { DNS_TYPES, buildConfigBody, buildRecordBody, pickSelectedZone, recordTypeOptions } from "./DomainPage";

const baseForm = {
  type: "A",
  name: " www ",
  content: " 1.1.1.1 ",
  ttl: "1",
  proxied: false,
  comment: "",
  priority: 10,
};

describe("DomainPage zone 選取", () => {
  test("重新載入後原 zone 還在就沿用（換成新物件）", () => {
    const prev = { id: "b", name: "old-b" };
    const items = [{ id: "a" }, { id: "b", name: "new-b" }];
    expect(pickSelectedZone(prev, items)).toBe(items[1]);
  });

  test("換了帳號、原 zone 不在新清單時改選第一個", () => {
    expect(pickSelectedZone({ id: "old" }, [{ id: "x" }, { id: "y" }])).toEqual({ id: "x" });
  });

  test("沒有 zone 時清空選取", () => {
    expect(pickSelectedZone({ id: "old" }, [])).toBeNull();
    expect(pickSelectedZone(null, [])).toBeNull();
  });
});

describe("DomainPage DNS record 表單", () => {
  test("不提供表單無法送出的 SRV", () => {
    expect(DNS_TYPES).not.toContain("SRV");
    expect(DNS_TYPES).toContain("MX");
  });

  test("編輯外部建立的 SRV 紀錄時，類型下拉仍列出原類型", () => {
    expect(recordTypeOptions("SRV")).toContain("SRV");
    expect(recordTypeOptions("A")).toEqual(DNS_TYPES);
    expect(recordTypeOptions(undefined)).toEqual(DNS_TYPES);
  });

  test("MX 一定帶 priority", () => {
    const body = buildRecordBody({ ...baseForm, type: "MX", content: "mail.example.edu", priority: "20" }, false);
    expect(body.priority).toBe(20);
    const fallback = buildRecordBody({ ...baseForm, type: "MX", priority: "" }, false);
    expect(fallback.priority).toBe(10);
  });

  test("非 MX 不帶 priority", () => {
    expect(buildRecordBody(baseForm, false)).not.toHaveProperty("priority");
  });

  test("編輯時清空備註送空字串（代表清除）", () => {
    const body = buildRecordBody({ ...baseForm, comment: "  " }, true);
    expect(body.comment).toBe("");
  });

  test("新增時空備註不送，有值則去掉空白", () => {
    expect(buildRecordBody(baseForm, false)).not.toHaveProperty("comment");
    expect(buildRecordBody({ ...baseForm, comment: " note " }, false).comment).toBe("note");
    expect(buildRecordBody(baseForm, false)).toMatchObject({ name: "www", content: "1.1.1.1", ttl: 1 });
  });

  test("可代理的類型送 proxied，TXT／MX／NS 不送", () => {
    expect(buildRecordBody({ ...baseForm, type: "A", proxied: true }, false).proxied).toBe(true);
    expect(buildRecordBody({ ...baseForm, type: "AAAA", proxied: false }, false).proxied).toBe(false);
    expect(buildRecordBody({ ...baseForm, type: "HTTPS", proxied: true }, false).proxied).toBe(true);
    expect(buildRecordBody({ ...baseForm, type: "SVCB", proxied: true }, false).proxied).toBe(true);
    expect(buildRecordBody({ ...baseForm, type: "TXT", proxied: true }, false)).not.toHaveProperty("proxied");
    expect(buildRecordBody({ ...baseForm, type: "MX", proxied: true }, false)).not.toHaveProperty("proxied");
    expect(buildRecordBody({ ...baseForm, type: "NS", proxied: true }, true)).not.toHaveProperty("proxied");
  });
});

describe("DomainPage 連線設定表單", () => {
  const initial = {
    account_id: "acc-1",
    default_dns_target_type: "A",
    default_dns_target_value: "10.0.0.1",
  };
  const form = { ...initial, api_token: "" };

  test("只換 Token 時不送預設 DNS 目標，讓後端保留目前的值", () => {
    const body = buildConfigBody({ ...form, api_token: "new-token-value" }, initial);
    expect(body).toEqual({ account_id: "acc-1", api_token: "new-token-value" });
    expect(body).not.toHaveProperty("default_dns_target_type");
    expect(body).not.toHaveProperty("default_dns_target_value");
  });

  test("只改預設目標的一邊時兩邊一起送", () => {
    expect(buildConfigBody({ ...form, default_dns_target_type: "CNAME" }, initial)).toMatchObject({
      default_dns_target_type: "CNAME",
      default_dns_target_value: "10.0.0.1",
    });
    expect(buildConfigBody({ ...form, default_dns_target_value: "10.0.0.2" }, initial)).toMatchObject({
      default_dns_target_type: "A",
      default_dns_target_value: "10.0.0.2",
    });
  });

  test("把預設目標清空時送出 null；Token 留空不送", () => {
    const body = buildConfigBody({ ...form, default_dns_target_type: "", default_dns_target_value: "  " }, initial);
    expect(body).toMatchObject({ default_dns_target_type: null, default_dns_target_value: null });
    expect(body).not.toHaveProperty("api_token");
  });

  test("值只差前後空白時視為沒改；初值為空時也照樣判斷", () => {
    expect(buildConfigBody({ ...form, default_dns_target_value: " 10.0.0.1 " }, initial)).not.toHaveProperty("default_dns_target_value");
    expect(buildConfigBody({ account_id: "", api_token: "", default_dns_target_type: "", default_dns_target_value: "" }, null))
      .toEqual({ account_id: null });
  });
});
