/**
 * users.test.js
 * 驗證 UsersService 的分頁串接行為。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { UsersService } from "./users";

function fakeStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
  };
}

const jsonRes = (body) => ({ ok: true, status: 200, json: async () => body });

const makeUsers = (count, offset = 0) =>
  Array.from({ length: count }, (_, i) => ({
    id: `u-${offset + i}`,
    email: `user${offset + i}@example.com`,
  }));

let fetchMock;

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

describe("UsersService.listAll", () => {
  test("單頁未滿時只請求一次", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes({ data: makeUsers(3), count: 3 }));

    const all = await UsersService.listAll();

    expect(all).toHaveLength(3);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  test("滿頁時續抓下一頁並串接結果", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonRes({ data: makeUsers(200), count: 250 }))
      .mockResolvedValueOnce(jsonRes({ data: makeUsers(50, 200), count: 250 }));

    const all = await UsersService.listAll();

    expect(all).toHaveLength(250);
    expect(all[0].id).toBe("u-0");
    expect(all[249].id).toBe("u-249");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][0]).toContain("skip=200");
  });

  test("抓滿 count 後停止，不再多打一次", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes({ data: makeUsers(200), count: 200 }));

    const all = await UsersService.listAll();

    expect(all).toHaveLength(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  test("抓滿 25 頁上限還沒看到結尾時明確失敗，不回傳截斷的清單", async () => {
    // 後端共 6000 位：25 頁 × 200 筆只抓到 5000 位，count 還沒到
    fetchMock.mockImplementation(() =>
      Promise.resolve(jsonRes({ data: makeUsers(200), count: 6000 })),
    );

    await expect(UsersService.listAll()).rejects.toMatchObject({
      status: 0,
      message: "使用者數量超過單次載入上限，無法完整載入全部帳號",
    });
    expect(fetchMock).toHaveBeenCalledTimes(25);
  });

  test("後端 count 剛好等於上限時正常回傳，不誤判為截斷", async () => {
    fetchMock.mockImplementation(() =>
      Promise.resolve(jsonRes({ data: makeUsers(200), count: 5000 })),
    );

    const all = await UsersService.listAll();

    expect(all).toHaveLength(5000);
    expect(fetchMock).toHaveBeenCalledTimes(25);
  });
});
