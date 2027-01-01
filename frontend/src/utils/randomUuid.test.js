import { afterEach, describe, expect, test, vi } from "vitest";
import { randomUuid } from "./randomUuid";

const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const realCrypto = globalThis.crypto;

/* http://<IP> 開站時瀏覽器的 crypto：有 getRandomValues、沒有 randomUUID */
function stubInsecureCrypto(getRandomValues = (bytes) => realCrypto.getRandomValues(bytes)) {
  vi.stubGlobal("crypto", { getRandomValues });
}

afterEach(() => vi.unstubAllGlobals());

describe("randomUuid", () => {
  test("有 randomUUID 時直接用它（要以 crypto 為 this 呼叫）", () => {
    vi.stubGlobal("crypto", {
      value: "11111111-2222-4333-8444-555555555555",
      randomUUID() { return this.value; },
    });
    expect(randomUuid()).toBe("11111111-2222-4333-8444-555555555555");
  });

  test("非 secure context 沒有 randomUUID 時，產生的仍是合法且不重複的 UUID v4", () => {
    stubInsecureCrypto();
    const ids = Array.from({ length: 500 }, () => randomUuid());
    ids.forEach((id) => expect(id).toMatch(UUID_V4));
    expect(new Set(ids).size).toBe(ids.length);
  });
});
