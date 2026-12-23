import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { buildWireGuardConfig, generateWireGuardKeyPair, isWireGuardKey } from "./wireguardConfig";

const b64 = (bytes) => Buffer.from(bytes).toString("base64");
const b64url = (bytes) => Buffer.from(bytes).toString("base64url");
const bytes32 = fc.uint8Array({ minLength: 32, maxLength: 32 });

/* 不用真的 X25519：假的 subtle 交出指定的 JWK，檢查我們怎麼把它變成 wg 的金鑰 */
const fakeSubtle = (d, x) => ({
  generateKey: async () => ({ privateKey: "private" }),
  exportKey: async () => ({ kty: "OKP", crv: "X25519", d: b64url(d), x: b64url(x) }),
});

/* 設定檔裡的值都是單行文字 */
const lineValue = fc.string({ minLength: 1, maxLength: 30 }).filter((text) => !/[\r\n]/.test(text));

function parseConf(text) {
  const sections = [];
  for (const line of text.split("\n")) {
    if (/^\[.+\]$/.test(line)) sections.push({ name: line, values: {} });
    else if (line.includes(" = ")) {
      const at = line.indexOf(" = ");
      sections.at(-1).values[line.slice(0, at)] = line.slice(at + 3);
    }
  }
  return sections;
}

describe("isWireGuardKey properties", () => {
  it("accepts the base64 of any 32 bytes except all zeros, with or without surrounding whitespace", async () => {
    await fc.assert(
      fc.property(bytes32, fc.constantFrom("", " ", "\n", "\t "), (bytes, ws) => {
        const expected = bytes.some((byte) => byte !== 0);
        expect(isWireGuardKey(b64(bytes))).toBe(expected);
        expect(isWireGuardKey(`${ws}${b64(bytes)}${ws}`)).toBe(expected);
      }),
    );
  });

  it("rejects keys of any other length and the URL-safe alphabet", async () => {
    await fc.assert(
      fc.property(fc.uint8Array({ maxLength: 64 }).filter((bytes) => bytes.length !== 32), (bytes) => {
        expect(isWireGuardKey(b64(bytes))).toBe(false);
      }),
    );
    await fc.assert(
      fc.property(bytes32.filter((bytes) => /[-_]/.test(b64url(bytes))), (bytes) => {
        expect(isWireGuardKey(`${b64url(bytes)}=`)).toBe(false);
      }),
    );
  });

  it("never throws on any text, null or number", async () => {
    await fc.assert(
      fc.property(fc.oneof(fc.string({ unit: "binary", maxLength: 60 }), fc.constant(null), fc.constant(undefined), fc.double()), (value) => {
        expect(typeof isWireGuardKey(value)).toBe("boolean");
      }),
    );
  });
});

describe("generateWireGuardKeyPair properties", () => {
  it("always hands out a pair the validator accepts, with the public key untouched and the private key clamped", async () => {
    await fc.assert(
      fc.asyncProperty(bytes32, bytes32.filter((bytes) => bytes.some((byte) => byte !== 0)), async (d, x) => {
        const { privateKey, publicKey } = await generateWireGuardKeyPair(fakeSubtle(d, x));
        expect(isWireGuardKey(privateKey)).toBe(true);
        expect(isWireGuardKey(publicKey)).toBe(true);
        expect(publicKey).toBe(b64(x));
        const clamped = Buffer.from(privateKey, "base64");
        expect(clamped[0] & 0b111).toBe(0);
        expect(clamped[31] & 0b1100_0000).toBe(0b0100_0000);
        /* 修整只動第一個位元組的低三位與最後一個位元組的高兩位，其餘照抄 */
        expect([...clamped.subarray(1, 31)]).toEqual([...d.subarray(1, 31)]);
        expect(clamped[0] >> 3).toBe(d[0] >> 3);
        expect(clamped[31] & 0b11_1111).toBe(d[31] & 0b11_1111);
      }),
    );
  });
});

describe("buildWireGuardConfig properties", () => {
  const configArb = fc.record({
    interface_address: lineValue,
    gateway_public_key: bytes32.map(b64),
    endpoint: lineValue,
    allowed_ips: fc.array(lineValue.filter((text) => !text.includes(", ")), { minLength: 1, maxLength: 4 }),
    persistent_keepalive: fc.oneof(fc.constant(0), fc.constant(null), fc.constant(undefined), fc.integer({ min: 1, max: 600 })),
  });

  it("writes a file that parses back to the same settings", async () => {
    await fc.assert(
      fc.property(configArb, fc.option(bytes32.map(b64), { nil: undefined }), (config, privateKey) => {
        const text = buildWireGuardConfig({ privateKey, config });
        expect(text.endsWith("\n")).toBe(true);
        expect(text.endsWith("\n\n")).toBe(false);
        const [iface, peer, ...rest] = parseConf(text);
        expect(rest).toEqual([]);
        expect(iface.name).toBe("[Interface]");
        expect(peer.name).toBe("[Peer]");
        expect(iface.values).toEqual({
          ...(privateKey ? { PrivateKey: privateKey } : {}),
          Address: config.interface_address,
        });
        expect(peer.values.PublicKey).toBe(config.gateway_public_key);
        expect(peer.values.Endpoint).toBe(config.endpoint);
        expect(peer.values.AllowedIPs.split(", ")).toEqual(config.allowed_ips);
        expect("PersistentKeepalive" in peer.values).toBe(Boolean(config.persistent_keepalive));
        if (config.persistent_keepalive) expect(peer.values.PersistentKeepalive).toBe(String(config.persistent_keepalive));
      }),
    );
  });
});
