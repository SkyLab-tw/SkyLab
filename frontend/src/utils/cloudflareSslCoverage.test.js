import { describe, expect, test } from "vitest";
import { beyondUniversalSsl, matchZone, relativeToZone } from "./cloudflareSslCoverage";

describe("relativeToZone", () => {
  test("完整網域去掉 zone 結尾、zone 本身與 @ 是空字串", () => {
    expect(relativeToZone("WWW.Example.com.", "example.com")).toBe("www");
    expect(relativeToZone("example.com", "example.com")).toBe("");
    expect(relativeToZone("@", "example.com")).toBe("");
    expect(relativeToZone("", "example.com")).toBe("");
  });

  test("不以 zone 結尾的名稱照 Cloudflare 的寫法當成相對名稱", () => {
    expect(relativeToZone("a.b", "example.com")).toBe("a.b");
    expect(relativeToZone("www.other.com", "example.com")).toBe("www.other.com");
  });
});

describe("beyondUniversalSsl", () => {
  test("zone 底下一層以內涵蓋得到", () => {
    expect(beyondUniversalSsl("www", "skylab-tw.com")).toBe(false);
    expect(beyondUniversalSsl("a.skylab-tw.com", "skylab-tw.com")).toBe(false);
    expect(beyondUniversalSsl("skylab-tw.com", "skylab-tw.com")).toBe(false);
  });

  test("兩層以上涵蓋不到", () => {
    expect(beyondUniversalSsl("a.b.c.d.e.g.skylab-tw.com", "skylab-tw.com")).toBe(true);
    expect(beyondUniversalSsl("a.b", "skylab-tw.com")).toBe(true);
  });
});

describe("matchZone", () => {
  test("取最長的 zone 字尾", () => {
    expect(matchZone("a.b.example.com", ["example.com", "b.example.com"])).toBe("b.example.com");
    expect(matchZone("Example.com", ["example.com"])).toBe("example.com");
  });

  test("不在任何 zone 內回 null", () => {
    expect(matchZone("a.other.com", ["example.com"])).toBeNull();
    expect(matchZone("notexample.com", ["example.com"])).toBeNull();
    expect(matchZone("", ["example.com"])).toBeNull();
    expect(matchZone("a.example.com", undefined)).toBeNull();
  });
});
