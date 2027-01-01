// @vitest-environment happy-dom
import { afterEach, beforeAll, describe, expect, test } from "vitest";
import { enableShotZoom } from "../../website/.vitepress/theme/shotZoom";

function setDoc(innerHTML) {
  document.body.innerHTML = innerHTML;
}

function clickOn(img) {
  img.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
}

beforeAll(() => {
  enableShotZoom();
});

afterEach(() => {
  document.body.innerHTML = "";
});

describe("手冊截圖放大遮罩", () => {
  test("點開截圖後按瀏覽器上一頁（popstate）會關掉遮罩", () => {
    setDoc(`<div class="vp-doc"><img src="/manual-shots/shot.png" alt="截圖" /></div>`);
    clickOn(document.querySelector("img"));
    expect(document.querySelector(".shot-zoom")).not.toBeNull();

    window.dispatchEvent(new PopStateEvent("popstate"));

    expect(document.querySelector(".shot-zoom")).toBeNull();
  });

  test("popstate 時沒有遮罩也無妨，不影響頁面", () => {
    setDoc(`<div class="vp-doc"><p>內文</p></div>`);
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(document.body.innerHTML).toContain("內文");
  });

  test("按 Esc 仍可關掉遮罩", () => {
    setDoc(`<div class="vp-doc"><img src="/manual-shots/shot.png" alt="截圖" /></div>`);
    clickOn(document.querySelector("img"));
    expect(document.querySelector(".shot-zoom")).not.toBeNull();

    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));

    expect(document.querySelector(".shot-zoom")).toBeNull();
  });

  test("非手冊截圖的圖片不會開啟遮罩", () => {
    setDoc(`<div class="vp-doc"><img src="/other/shot.png" alt="其他圖片" /></div>`);
    clickOn(document.querySelector("img"));
    expect(document.querySelector(".shot-zoom")).toBeNull();
  });
});
