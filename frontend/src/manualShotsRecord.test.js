import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, test, vi } from "vitest";
import { Recorder } from "../../website/scripts/manual-shots/lib/record.mjs";

// Recorder 把每一格影格寫進 mkdtempSync 建立的 skylab-clip-* 目錄；
// 錄製或編碼失敗時目錄要一併刪除，否則系統暫存會不斷累積品質 95 的 JPEG。
function makeFrameDir() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "skylab-clip-test-"));
  fs.writeFileSync(path.join(dir, "f00000.jpg"), "x");
  return dir;
}

function fakePageAndCdp() {
  const cdp = {
    send: vi.fn(async () => {}),
    detach: vi.fn(async () => {}),
    on: vi.fn(),
  };
  const page = {
    waitForTimeout: vi.fn(async () => {}),
    context: () => ({ newCDPSession: async () => cdp }),
    mouse: { move: vi.fn(async () => {}) },
  };
  return { page, cdp };
}

describe("Recorder 的暫存影格目錄清理（L-006）", () => {
  test("encode() 的 ffmpeg 起不來時仍刪除暫存目錄", () => {
    const rec = new Recorder({});
    rec.dir = makeFrameDir();
    const dir = rec.dir;
    rec.frames = [
      { file: "f00000.jpg", t: 1 },
      { file: "f00001.jpg", t: 2 },
    ];
    rec.end = 3;
    expect(() =>
      rec.encode({ mp4: path.join(os.tmpdir(), "skylab-clip-test-out.mp4") }, "skylab-no-such-ffmpeg"),
    ).toThrow(/ffmpeg could not start/);
    expect(fs.existsSync(dir)).toBe(false);
  });

  test("stop() 沒有影格時拋錯並刪除暫存目錄", async () => {
    const { page, cdp } = fakePageAndCdp();
    const rec = new Recorder(page);
    rec.dir = makeFrameDir();
    const dir = rec.dir;
    rec.cdp = cdp;
    rec.frames = [];
    await expect(rec.stop(0)).rejects.toThrow("no frames");
    expect(fs.existsSync(dir)).toBe(false);
  });

  test("stop() 正常結束時保留暫存目錄給 encode()", async () => {
    const { page, cdp } = fakePageAndCdp();
    const rec = new Recorder(page);
    rec.dir = makeFrameDir();
    const dir = rec.dir;
    rec.cdp = cdp;
    rec.frames = [
      { file: "f00000.jpg", t: 1 },
      { file: "f00001.jpg", t: 2 },
    ];
    await rec.stop(0);
    expect(fs.existsSync(dir)).toBe(true);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  test("start() 在建立工作階段失敗時刪除剛建立的暫存目錄", async () => {
    // 只檢查 start() 實際建立的那個目錄，不掃整個系統暫存目錄：
    // 另一個行程同時錄製時，掃描前後差異會被別人的目錄干擾。
    const mkdtemp = vi.spyOn(fs, "mkdtempSync");
    try {
      const page = {
        mouse: {
          move: vi.fn(async () => {
            throw new Error("mouse unavailable");
          }),
        },
        context: () => ({
          newCDPSession: async () => {
            throw new Error("should not be reached");
          },
        }),
      };
      const rec = new Recorder(page);
      await expect(rec.start()).rejects.toThrow("mouse unavailable");
      expect(mkdtemp).toHaveBeenCalledTimes(1);
      const created = mkdtemp.mock.results[0].value;
      expect(typeof created).toBe("string");
      expect(fs.existsSync(created)).toBe(false);
    } finally {
      mkdtemp.mockRestore();
    }
  });

  test("clips.mjs 在 clip.run 或 encode 失敗時用 finally 清理暫存目錄", () => {
    // clips.mjs 一匯入就開始錄製，無法在 Vitest 裡匯入執行；
    // 改用來源結構測試鎖住：try/catch 後面要有 finally 呼叫 rec.dispose()，
    // 且必須在 context.close() 之前（與 manualShotsScenes.test.js 同一套做法）。
    const source = fs.readFileSync(
      fileURLToPath(new URL("../../website/scripts/manual-shots/clips.mjs", import.meta.url)),
      "utf8",
    );
    const runIndex = source.indexOf("await clip.run(s, rec);");
    const catchIndex = source.indexOf("} catch (e) {", runIndex);
    const finallyIndex = source.indexOf("} finally {", catchIndex);
    const closeIndex = source.indexOf("await context.close();", finallyIndex);
    expect(runIndex).toBeGreaterThan(-1);
    expect(catchIndex).toBeGreaterThan(runIndex);
    expect(finallyIndex).toBeGreaterThan(catchIndex);
    expect(closeIndex).toBeGreaterThan(finallyIndex);
    expect(source.slice(finallyIndex, closeIndex)).toContain("rec.dispose();");
  });

  test("dispose() 可以重複呼叫，未 start() 時也安全", () => {
    const rec = new Recorder({});
    expect(() => rec.dispose()).not.toThrow();
    rec.dir = makeFrameDir();
    const dir = rec.dir;
    rec.dispose();
    expect(fs.existsSync(dir)).toBe(false);
    expect(() => rec.dispose()).not.toThrow();
  });
});
