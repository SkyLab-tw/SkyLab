// @vitest-environment happy-dom
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test } from "vitest";
import StatusBadge from "./StatusBadge";

const render = (node) => {
  const host = document.createElement("div");
  host.innerHTML = renderToStaticMarkup(node);
  return host.firstElementChild;
};

test("沒有圖示就只有文字；不認得的 tone 退回中性灰", () => {
  const badge = render(<StatusBadge tone="weird">尚未檢查</StatusBadge>);
  expect(badge.children).toHaveLength(0);
  expect(badge.className).toMatch(/muted/);
  expect(badge.className).not.toMatch(/weird|undefined/);
});
