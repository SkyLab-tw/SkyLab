// @vitest-environment happy-dom
/**
 * 錨定選單的圖層：從對話框（或任何較高的浮層）裡打開時，選單要疊到那一層之上，
 * 不然會被畫在對話框後面、點不到；在一般頁面裡打開時維持選單自己的 z-index。
 */
import { act, useRef } from "react";
import { createPortal } from "react-dom";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test } from "vitest";
import useAnchoredMenu from "./useAnchoredMenu";
import { anchorLayer } from "./anchoredMenuPosition";

let host;
let root;

function Menu({ anchorRef }) {
  const { ref } = useAnchoredMenu({ anchorRef, onClose: () => {} });
  /* 選單自己的層級（同 ListboxPopover 的 z-index: 150） */
  return createPortal(<div ref={ref} data-testid="menu" className="menu" />, document.body);
}

function Harness({ overlayZ }) {
  const anchorRef = useRef(null);
  const trigger = <button ref={anchorRef} type="button">open</button>;
  return (
    <>
      {overlayZ == null ? trigger : <div style={{ position: "fixed", zIndex: overlayZ }}><div role="dialog">{trigger}</div></div>}
      <Menu anchorRef={anchorRef} />
    </>
  );
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const style = document.createElement("style");
  style.id = "menu-style";
  style.textContent = ".menu { position: fixed; z-index: 150; }";
  document.head.append(style);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  document.getElementById("menu-style")?.remove();
});

const menu = () => document.querySelector('[data-testid="menu"]');

test("在一般頁面裡打開：維持選單自己的 z-index，不寫 inline", async () => {
  await act(async () => root.render(<Harness overlayZ={null} />));
  expect(menu().style.zIndex).toBe("");
});

test("在對話框（遮罩 z-index 300）裡打開：疊到對話框之上", async () => {
  await act(async () => root.render(<Harness overlayZ={300} />));
  expect(menu().style.zIndex).toBe("301");
});

test("在畫面型對話框（2100）裡打開：疊到 2101", async () => {
  await act(async () => root.render(<Harness overlayZ={2100} />));
  expect(menu().style.zIndex).toBe("2101");
});

test("所在的層比選單低（例如 sticky 標題列 100）：維持選單自己的 150", async () => {
  await act(async () => root.render(<Harness overlayZ={100} />));
  expect(menu().style.zIndex).toBe("");
});

test("anchorLayer 取祖先裡最大的數字 z-index，沒有就是 null", () => {
  const outer = document.createElement("div");
  outer.style.zIndex = "300";
  const mid = document.createElement("div");
  mid.style.zIndex = "5";
  const leaf = document.createElement("button");
  mid.append(leaf);
  outer.append(mid);
  document.body.append(outer);
  expect(anchorLayer(leaf)).toBe(300);
  const loose = document.createElement("button");
  document.body.append(loose);
  expect(anchorLayer(loose)).toBeNull();
  outer.remove();
  loose.remove();
});
