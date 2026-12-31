// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import FeedbackPage from "./FeedbackPage";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import { feedbackKeys } from "../../../queries/feedback";

const mocks = vi.hoisted(() => ({
  listAll: vi.fn(),
  setStatus: vi.fn(),
  remove: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
  confirm: vi.fn(),
  trashedToast: vi.fn(),
}));

vi.mock("../../../services/feedback", () => ({
  FEEDBACK_CATEGORIES: [
    { value: "bug", icon: "bug_report", labelKey: "Feedback.categoryBug", color: "danger" },
    { value: "suggestion", icon: "lightbulb", labelKey: "Feedback.categorySuggestion", color: "info" },
    { value: "other", icon: "chat_bubble", labelKey: "Feedback.categoryOther", color: "muted" },
  ],
  FeedbackService: { listAll: mocks.listAll, setStatus: mocks.setStatus, remove: mocks.remove },
  feedbackCategoryMeta: (category) => ({
    bug: { icon: "bug_report", labelKey: "Feedback.categoryBug", color: "danger" },
    suggestion: { icon: "lightbulb", labelKey: "Feedback.categorySuggestion", color: "info" },
    other: { icon: "chat_bubble", labelKey: "Feedback.categoryOther", color: "muted" },
  }[category] ?? { icon: "chat_bubble", labelKey: "Feedback.categoryOther", color: "muted" }),
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../hooks/useTrashedToast", () => ({ useTrashedToast: () => mocks.trashedToast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("../../../components/ErrorState/ErrorState", () => ({
  default: ({ onRetry }) => <button type="button" data-testid="error" onClick={onRetry}>Error.retry</button>,
}));
vi.mock("../../../components/SegmentedControl/SegmentedControl", () => ({
  default: ({ options = [], onChange, ariaLabel }) => (
    <div data-group={ariaLabel}>
      {options.map((option) => (
        <button key={option.value} type="button" data-value={option.value} onClick={() => onChange(option.value)}>
          {option.label}
        </button>
      ))}
    </div>
  ),
}));
vi.mock("../../../components/Pagination/Pagination", () => ({
  default: ({ page, totalPages, onChange }) => (
    <div data-testid="pagination">
      <span>{`${page + 1} / ${totalPages}`}</span>
      {Array.from({ length: totalPages }, (_, index) => (
        <button key={index} type="button" data-testid={`page-${index}`} disabled={index === page} onClick={() => onChange(index)}>
          {index + 1}
        </button>
      ))}
    </div>
  ),
}));
vi.mock("./FeedbackAttachments", () => ({ default: () => null }));
vi.mock("../../../utils/formatDate", () => ({ formatDateTime: (value) => value ?? "—" }));

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function feedbackItem(id, content) {
  return {
    id,
    category: "bug",
    content,
    status: "open",
    user_email: "a@example.com",
    user_full_name: "王小明",
    created_at: "2026-01-01T00:00:00Z",
    attachments: [],
    app_version: null,
    resolved_at: null,
    resolved_by_email: null,
  };
}

const pageResponse = (items, count) => ({ data: items, count });

let host;
let root;

async function settle() {
  for (let round = 0; round < 3; round += 1) {
    for (let i = 0; i < 8; i += 1) await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
}

async function renderPage(client = createTestQueryClient()) {
  await act(async () => { root.render(withQueryClient(<FeedbackPage />, client)); });
  await act(settle);
  return client;
}

const contentEl = () => [...host.querySelectorAll("div")].find((div) => div.className.includes("content"));

beforeEach(() => {
  vi.resetAllMocks();
  mocks.confirm.mockResolvedValue(true);
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

test("首次載入失敗顯示錯誤畫面與重試，不顯示「沒有回饋」", async () => {
  mocks.listAll.mockRejectedValueOnce(new Error("boom"));
  mocks.listAll.mockResolvedValue(pageResponse([feedbackItem("f1", "畫面跑版")], 1));

  await renderPage();

  expect(host.querySelector('[data-testid="error"]')).not.toBeNull();
  expect(host.querySelector('[data-testid="loading"]')).toBeNull();
  expect(host.textContent).not.toContain("FeedbackPage.emptyNone");

  await act(async () => { host.querySelector('[data-testid="error"]').click(); });
  await act(settle);

  expect(host.querySelector('[data-testid="error"]')).toBeNull();
  expect(host.textContent).toContain("畫面跑版");
});

test("翻到後面頁失敗時不退回第一頁，顯示錯誤畫面", async () => {
  mocks.listAll.mockImplementation((params) => {
    if (params.skip === 40) return Promise.reject(new Error("boom"));
    return Promise.resolve(pageResponse([feedbackItem("f1", "第一頁回饋")], 45));
  });

  await renderPage();
  expect(host.querySelector('[data-testid="pagination"]').textContent).toContain("1 / 3");

  await act(async () => { host.querySelector('[data-testid="page-2"]').click(); });
  await act(settle);

  expect(host.querySelector('[data-testid="error"]')).not.toBeNull();
  /* 失敗後不應該因為頁碼被夾回第一頁而多發一次 skip=0 的請求 */
  expect(mocks.listAll.mock.calls.map((call) => call[0].skip)).toEqual([0, 40]);

  /* 重試應該再抓同一頁（skip=40），而不是被夾回第一頁 */
  await act(async () => { host.querySelector('[data-testid="error"]').click(); });
  await act(settle);
  expect(mocks.listAll.mock.calls.map((call) => call[0].skip)).toEqual([0, 40, 40]);
});

test("背景重抓同一組清單時不淡化清單、也不擋住互動", async () => {
  mocks.listAll.mockResolvedValue(pageResponse([feedbackItem("f1", "待處理回饋")], 1));
  const client = await renderPage();

  const pending = deferred();
  mocks.listAll.mockReturnValueOnce(pending.promise);
  await act(async () => { void client.refetchQueries({ queryKey: feedbackKeys.lists }); });
  await act(settle);

  expect(host.textContent).toContain("待處理回饋");
  expect(contentEl().className).not.toContain("refreshing");

  await act(async () => { pending.resolve(pageResponse([feedbackItem("f1", "待處理回饋")], 1)); });
  await act(settle);
  expect(contentEl().className).not.toContain("refreshing");
});

test("換頁等待新資料時保留上一頁清單並淡化，直到新資料回來", async () => {
  const pending = deferred();
  mocks.listAll.mockImplementation((params) => {
    if (params.skip === 20) return pending.promise;
    return Promise.resolve(pageResponse([feedbackItem("f1", "第一頁回饋")], 25));
  });

  await renderPage();
  await act(async () => { host.querySelector('[data-testid="page-1"]').click(); });
  await act(settle);

  expect(host.textContent).toContain("第一頁回饋");
  expect(contentEl().className).toContain("refreshing");

  await act(async () => { pending.resolve(pageResponse([feedbackItem("f2", "第二頁回饋")], 25)); });
  await act(settle);

  expect(host.textContent).toContain("第二頁回饋");
  expect(contentEl().className).not.toContain("refreshing");
});

test("翻頁失敗顯示錯誤畫面後，背景重試期間錯誤畫面不淡化、重試鈕可按", async () => {
  const pending = deferred();
  mocks.listAll.mockImplementation((params) => {
    if (params.skip === 40) return Promise.reject(new Error("boom"));
    return Promise.resolve(pageResponse([feedbackItem("f1", "第一頁回饋")], 45));
  });

  const client = await renderPage();
  await act(async () => { host.querySelector('[data-testid="page-2"]').click(); });
  await act(settle);

  expect(host.querySelector('[data-testid="error"]')).not.toBeNull();
  expect(contentEl().className).not.toContain("refreshing");

  /* 背景重試：skip=40 的請求暫時掛起，期間錯誤畫面不能被淡化擋住 */
  mocks.listAll.mockImplementationOnce(() => pending.promise);
  await act(async () => {
    void client.refetchQueries({
      queryKey: feedbackKeys.list({ skip: 40, limit: 20, status: "open", category: undefined }),
    });
  });
  await act(settle);

  expect(host.querySelector('[data-testid="error"]')).not.toBeNull();
  expect(contentEl().className).not.toContain("refreshing");

  await act(async () => { pending.resolve(pageResponse([feedbackItem("f2", "第三頁回饋")], 45)); });
  await act(settle);

  expect(host.querySelector('[data-testid="error"]')).toBeNull();
  expect(host.textContent).toContain("第三頁回饋");
});
