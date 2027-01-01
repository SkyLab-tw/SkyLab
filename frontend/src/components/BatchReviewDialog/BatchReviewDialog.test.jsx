// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import BatchReviewDialog from "./BatchReviewDialog";
import styles from "./BatchReviewDialog.module.scss";

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  document.body.innerHTML = "";
});

async function renderDialog(items) {
  await act(async () => {
    root.render(
      <BatchReviewDialog
        tone="approve"
        title="核准 2 筆申請？"
        description="下列申請會被核准："
        items={items}
        moreLabel={(count) => `等 ${count} 筆`}
        commentLabel="審核備註"
        commentPlaceholder="選填"
        confirmLabel="核准"
        cancelLabel="取消"
        closing={false}
        onClose={() => {}}
        onSubmit={() => {}}
      />,
    );
  });
}

function findByClass(el, className) {
  return [...el.querySelectorAll("span")].find((node) => node.classList.contains(className));
}

test("the name and the secondary text stack, each with the full text in title", async () => {
  const name = "thesis-gpu (VMID 10401) Spec Change";
  const sub = "Alex Wan · alex.wan@example.edu";
  await renderDialog([{ id: "1", icon: "tune", name, sub }]);

  const row = document.querySelector("ul li");
  const nameEl = findByClass(row, styles.itemName);
  const subEl = findByClass(row, styles.itemSub);
  expect(nameEl).toBeDefined();
  expect(nameEl.textContent).toBe(name);
  expect(nameEl.getAttribute("title")).toBe(name);
  /* 次要文字在名稱下面，兩者同屬一個文字區塊；圖示仍在最左邊 */
  expect(subEl).toBeDefined();
  expect(subEl.textContent).toBe(sub);
  expect(subEl.getAttribute("title")).toBe(sub);
  expect(nameEl.parentElement).toBe(subEl.parentElement);
  expect(nameEl.nextElementSibling).toBe(subEl);
  expect(row.querySelector(".material-icons-outlined").textContent).toBe("tune");
});

test("an item without secondary text shows only the name", async () => {
  await renderDialog([{ id: "1", name: "host-1" }]);

  const row = document.querySelector("ul li");
  expect(findByClass(row, styles.itemName).textContent).toBe("host-1");
  expect(findByClass(row, styles.itemSub)).toBeUndefined();
});
