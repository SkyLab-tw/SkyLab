import { createPrivateKey, createPublicKey } from "node:crypto";
import { describe, expect, test } from "vitest";

import {
  WIREGUARD_CONFIG_FILENAME,
  buildWireGuardConfig,
  generateWireGuardKeyPair,
  isWireGuardKey,
} from "./wireguardConfig";

const CONFIG = {
  interface_address: "10.250.0.2/32",
  gateway_public_key: "CQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQk=",
  endpoint: "vpn.example.edu:51821",
  allowed_ips: ["10.10.0.0/16"],
  persistent_keepalive: 25,
};

/* 用 Node 的實作從私鑰算出公鑰，確認我們匯出的兩把真的是一對 */
function publicKeyOf(privateKey) {
  const pkcs8 = Buffer.concat([
    Buffer.from("302e020100300506032b656e04220420", "hex"),
    Buffer.from(privateKey, "base64"),
  ]);
  return createPublicKey(createPrivateKey({ key: pkcs8, format: "der", type: "pkcs8" }))
    .export({ format: "der", type: "spki" })
    .subarray(-32)
    .toString("base64");
}

describe("generateWireGuardKeyPair", () => {
  test("returns a private key and the public key that belongs to it", async () => {
    const { privateKey, publicKey } = await generateWireGuardKeyPair();

    expect(Buffer.from(privateKey, "base64")).toHaveLength(32);
    expect(privateKey).toHaveLength(44);
    expect(publicKey).toHaveLength(44);
    expect(publicKeyOf(privateKey)).toBe(publicKey);
  });

  test("clamps the private key the way `wg genkey` does", async () => {
    const { privateKey } = await generateWireGuardKeyPair();
    const bytes = Buffer.from(privateKey, "base64");

    expect(bytes[0] & 0b111).toBe(0);
    expect(bytes[31] & 0b1000_0000).toBe(0);
    expect(bytes[31] & 0b0100_0000).toBe(0b0100_0000);
  });

  test("never hands out the same key twice", async () => {
    const first = await generateWireGuardKeyPair();
    const second = await generateWireGuardKeyPair();

    expect(first.privateKey).not.toBe(second.privateKey);
    expect(first.publicKey).not.toBe(second.publicKey);
  });

  test("reports browsers that cannot generate X25519 keys", async () => {
    const subtle = {
      generateKey: async () => {
        throw new DOMException("Unrecognized name.", "NotSupportedError");
      },
    };

    await expect(generateWireGuardKeyPair(subtle)).rejects.toMatchObject({ code: "unsupported" });
  });

  test("reports pages without WebCrypto (plain http)", async () => {
    await expect(generateWireGuardKeyPair(null)).rejects.toMatchObject({ code: "unsupported" });
  });
});

describe("buildWireGuardConfig", () => {
  test("writes a file WireGuard can import as is", () => {
    const privateKey = "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=";

    expect(buildWireGuardConfig({ privateKey, config: CONFIG })).toBe(
      [
        "[Interface]",
        `PrivateKey = ${privateKey}`,
        "Address = 10.250.0.2/32",
        "",
        "[Peer]",
        "PublicKey = CQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQk=",
        "Endpoint = vpn.example.edu:51821",
        "AllowedIPs = 10.10.0.0/16",
        "PersistentKeepalive = 25",
        "",
      ].join("\n"),
    );
  });

  test("leaves the PrivateKey line out when the user keeps their own key", () => {
    const text = buildWireGuardConfig({ config: CONFIG });

    expect(text).not.toContain("PrivateKey");
    expect(text.startsWith("[Interface]\nAddress = 10.250.0.2/32\n")).toBe(true);
  });

  test("lists every allowed network and skips a disabled keepalive", () => {
    const text = buildWireGuardConfig({
      config: { ...CONFIG, allowed_ips: ["10.10.0.0/16", "192.168.60.0/24"], persistent_keepalive: 0 },
    });

    expect(text).toContain("AllowedIPs = 10.10.0.0/16, 192.168.60.0/24\n");
    expect(text).not.toContain("PersistentKeepalive");
  });

  test("names the file so the tunnel does not collide with the desktop app's", () => {
    /* 桌面端的通道叫 SkyLab；Windows 的通道名稱不分大小寫，Linux 介面名稱最長 15 個字 */
    const tunnel = WIREGUARD_CONFIG_FILENAME.replace(/\.conf$/, "");

    expect(WIREGUARD_CONFIG_FILENAME.endsWith(".conf")).toBe(true);
    expect(tunnel.toLowerCase()).not.toBe("skylab");
    expect(tunnel.length).toBeLessThanOrEqual(15);
    expect(tunnel).toMatch(/^[a-zA-Z0-9_=+.-]+$/);
  });
});

describe("isWireGuardKey", () => {
  test("accepts a 32-byte key in base64", () => {
    expect(isWireGuardKey("AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=")).toBe(true);
    expect(isWireGuardKey("  AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=\n")).toBe(true);
  });

  test("rejects anything that is not a usable key", () => {
    expect(isWireGuardKey("")).toBe(false);
    expect(isWireGuardKey("not-a-key")).toBe(false);
    // 31 個位元組
    expect(isWireGuardKey("AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQ==")).toBe(false);
    // 長度對但不是 base64
    expect(isWireGuardKey("!".repeat(43) + "=")).toBe(false);
    // 全零的金鑰後端會拒絕
    expect(isWireGuardKey("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")).toBe(false);
  });
});
