import { beforeEach, describe, expect, test, vi } from "vitest";
import { FEEDBACK_IMAGE_MAX_BYTES } from "../../services/feedback";

const downscaleImage = vi.fn();
vi.mock("../../utils/image/downscaleImage", () => ({ downscaleImage: (...args) => downscaleImage(...args) }));

const { FEEDBACK_IMAGE_SHRINK_ABOVE_BYTES, prepareFeedbackImage } = await import("./feedbackImages");

const MB = 1024 * 1024;

/* 只需要類型與大小：size 直接指定，不必真的配置好幾 MB */
function fakeImage(type, size) {
  const blob = new Blob(["x"], { type });
  Object.defineProperty(blob, "size", { value: size });
  return blob;
}

const shrinkTo = (size) => downscaleImage.mockResolvedValueOnce({ blob: fakeImage("image/jpeg", size) });

beforeEach(() => {
  downscaleImage.mockReset();
});

describe("prepareFeedbackImage", () => {
  test.each(["image/png", "image/jpeg", "image/webp"])("不大的 %s 照原檔送，不經過 canvas", async (type) => {
    const file = fakeImage(type, FEEDBACK_IMAGE_SHRINK_ABOVE_BYTES);

    await expect(prepareFeedbackImage(file)).resolves.toBe(file);
    expect(downscaleImage).not.toHaveBeenCalled();
  });

  test("不是圖片的檔案直接拒絕", async () => {
    await expect(prepareFeedbackImage(fakeImage("application/pdf", 1000))).rejects.toThrow("只能上傳圖片檔");
    expect(downscaleImage).not.toHaveBeenCalled();
  });

  test("偏大的照片縮到最長邊 2560 再轉 JPEG", async () => {
    const file = fakeImage("image/jpeg", 4 * MB);
    shrinkTo(600 * 1024);

    const result = await prepareFeedbackImage(file);

    expect(downscaleImage).toHaveBeenCalledWith(file, { maxSize: 2560, quality: 0.85 });
    expect(result.type).toBe("image/jpeg");
    expect(result.size).toBe(600 * 1024);
  });

  test("縮完沒有比較小就留原檔（色塊少的截圖 PNG）", async () => {
    const file = fakeImage("image/png", 2 * MB);
    shrinkTo(3 * MB);

    await expect(prepareFeedbackImage(file)).resolves.toBe(file);
  });

  test("後端不收的格式（BMP）一律轉成 JPEG，即使檔案很小", async () => {
    const file = fakeImage("image/bmp", 200 * 1024);
    shrinkTo(300 * 1024);

    const result = await prepareFeedbackImage(file);

    expect(result.type).toBe("image/jpeg");
  });

  test("GIF 只要不超過上限就原檔送，保住動畫", async () => {
    const file = fakeImage("image/gif", FEEDBACK_IMAGE_MAX_BYTES);

    await expect(prepareFeedbackImage(file)).resolves.toBe(file);
    expect(downscaleImage).not.toHaveBeenCalled();
  });

  test("超過上限的 GIF 才縮成靜態圖", async () => {
    shrinkTo(1 * MB);

    const result = await prepareFeedbackImage(fakeImage("image/gif", FEEDBACK_IMAGE_MAX_BYTES + 1));

    expect(result.type).toBe("image/jpeg");
  });

  test("縮完還是超過上限就說清楚上限是多少", async () => {
    shrinkTo(FEEDBACK_IMAGE_MAX_BYTES + 1);

    await expect(prepareFeedbackImage(fakeImage("image/bmp", 30 * MB))).rejects.toThrow("圖片太大，縮小後仍超過 5 MB");
  });

  test("瀏覽器解不開、但原檔本身合格：照原檔送", async () => {
    const file = fakeImage("image/webp", 3 * MB);
    downscaleImage.mockRejectedValueOnce(new Error("無法讀取圖片檔"));

    await expect(prepareFeedbackImage(file)).resolves.toBe(file);
  });

  test("瀏覽器解不開、原檔又超過上限：回報太大", async () => {
    downscaleImage.mockRejectedValueOnce(new Error("無法讀取圖片檔"));

    await expect(prepareFeedbackImage(fakeImage("image/png", 8 * MB))).rejects.toThrow("圖片太大");
  });

  test("瀏覽器解不開的其他格式（HEIC）：回報讀不了", async () => {
    downscaleImage.mockRejectedValueOnce(new Error("無法讀取圖片檔"));

    await expect(prepareFeedbackImage(fakeImage("image/heic", 2 * MB))).rejects.toThrow("無法讀取圖片檔");
  });
});
