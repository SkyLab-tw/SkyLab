/**
 * feedback.test.js
 * 驗證使用者回饋 service 的 URL／method／query string，以及類型對照 helper。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import {
  FEEDBACK_CATEGORIES,
  FEEDBACK_CONTENT_MAX,
  FEEDBACK_CONTENT_MIN,
  FEEDBACK_IMAGE_MAX_BYTES,
  FEEDBACK_IMAGE_TYPES,
  FEEDBACK_MAX_IMAGES,
  FeedbackService,
  feedbackCategoryMeta,
} from "./feedback";

function fakeStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
  };
}

const jsonRes = (status, body = {}) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

let fetchMock;

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

describe("FeedbackService", () => {
  test("submit 以 POST 打 /feedback/，文字欄位放在 multipart 表單裡", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(201, { id: "f1", status: "open" }));

    const res = await FeedbackService.submit({ category: "bug", content: "按鈕沒反應", app_version: "1.0.0" });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/feedback/");
    expect(init.method).toBe("POST");
    expect(init.body).toBeInstanceOf(FormData);
    expect(Object.fromEntries(init.body)).toEqual({ category: "bug", content: "按鈕沒反應", app_version: "1.0.0" });
    /* multipart 的 boundary 由瀏覽器自己帶，不能手動設 Content-Type */
    expect(init.headers["Content-Type"]).toBeUndefined();
    expect(res.id).toBe("f1");
  });

  test("submit 沒有版本就不帶 app_version，附圖每張一個同名的 images 欄位", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(201, { id: "f2", status: "open" }));
    const first = new File(["a"], "shot.png", { type: "image/png" });
    const second = new Blob(["bb"], { type: "image/jpeg" });

    await FeedbackService.submit({ category: "other", content: "看圖比較快", images: [first, second] });

    const form = fetchMock.mock.calls[0][1].body;
    expect(form.has("app_version")).toBe(false);
    const images = form.getAll("images");
    expect(images).toHaveLength(2);
    expect(images[0].name).toBe("shot.png");
    expect(images[0].type).toBe("image/png");
    /* 貼上的截圖是沒有檔名的 Blob：補一個，後端的 multipart 解析才會當成檔案 */
    expect(images[1].name).toBe("image-2");
    expect(images[1].size).toBe(2);
  });

  test("attachment 以 GET 取圖片內容，回傳 Blob", async () => {
    const blob = new Blob(["png"], { type: "image/png" });
    fetchMock.mockResolvedValueOnce({ ok: true, status: 200, blob: async () => blob });

    const res = await FeedbackService.attachment("f1", "a1");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/feedback/f1/attachments/a1");
    expect(init.method).toBe("GET");
    expect(res).toBe(blob);
  });

  test("listAll 預設帶 skip/limit，只帶有值的篩選", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { data: [], count: 0 }));
    await FeedbackService.listAll();
    expect(fetchMock.mock.calls[0][0]).toContain("/api/v1/feedback/?skip=0&limit=50");
    expect(fetchMock.mock.calls[0][0]).not.toContain("status=");

    fetchMock.mockResolvedValueOnce(jsonRes(200, { data: [], count: 0 }));
    await FeedbackService.listAll({ skip: 20, limit: 20, status: "open", category: "" });
    const url = fetchMock.mock.calls[1][0];
    expect(url).toContain("skip=20");
    expect(url).toContain("limit=20");
    expect(url).toContain("status=open");
    expect(url).not.toContain("category=");
    expect(fetchMock.mock.calls[1][1].method ?? "GET").toBe("GET");
  });

  test("setStatus 以 PATCH 打 /{id} 並帶 status", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { id: "f1", status: "resolved" }));

    await FeedbackService.setStatus("f1", "resolved");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/feedback/f1");
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(init.body)).toEqual({ status: "resolved" });
  });

  test("remove 以 DELETE 打 /{id}，204 回 null", async () => {
    fetchMock.mockResolvedValueOnce({ ok: true, status: 204 });

    const res = await FeedbackService.remove("f1");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/feedback/f1");
    expect(init.method).toBe("DELETE");
    expect(res).toBeNull();
  });
});

describe("feedback helpers", () => {
  test("長度限制與後端一致", () => {
    expect(FEEDBACK_CONTENT_MIN).toBe(5);
    expect(FEEDBACK_CONTENT_MAX).toBe(2000);
  });

  test("附圖上限與後端一致：3 張、每張 5 MB、四種格式", () => {
    expect(FEEDBACK_MAX_IMAGES).toBe(3);
    expect(FEEDBACK_IMAGE_MAX_BYTES).toBe(5 * 1024 * 1024);
    expect([...FEEDBACK_IMAGE_TYPES].sort()).toEqual(["image/gif", "image/jpeg", "image/png", "image/webp"]);
  });

  test("類型對照：三種類型各有文案 key 與顏色，未知值退回「其他」", () => {
    expect(FEEDBACK_CATEGORIES.map((c) => c.value)).toEqual(["bug", "suggestion", "other"]);
    expect(feedbackCategoryMeta("bug")).toMatchObject({ labelKey: "Feedback.categoryBug", color: "danger" });
    expect(feedbackCategoryMeta("nope").value).toBe("other");
  });
});
