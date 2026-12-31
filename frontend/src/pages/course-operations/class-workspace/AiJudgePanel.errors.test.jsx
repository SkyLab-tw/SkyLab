// @vitest-environment happy-dom
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, test } from "vitest";
import {
  CommandLog, ExecutionFailure, aggregateStudentCheckTotals,
  buildBatchReviewTarget, checkpointBadge, checkOutcome, getCheckResultSummary,
  getStudentOverviewStatus, getTargetReviewSummary,
} from "./AiJudgePanel";
import "../../../i18n";

describe("teacher execution diagnostics", () => {
  test.each([
    ["ssh_authentication_failed", "SSH 連線或認證失敗"],
    ["python_missing", "主機執行環境無法執行檢查"],
    ["invalid_json", "檢查腳本或結果格式有誤"],
    ["missing_checks", "檢查結果不完整"],
    ["check_id_mismatch", "檢查結果不完整"],
    ["duplicate_check_ids", "檢查結果不完整"],
    ["download_failed", "檢查結果傳輸失敗"],
    ["missing_vmid", "學生機器尚未就緒"],
    ["target_not_ready", "學生機器尚未就緒"],
    ["vmid_not_in_class", "學生機器尚未就緒"],
    ["vmid_not_runnable", "學生機器尚未就緒"],
    ["vmid_not_registered", "學生機器尚未就緒"],
    ["owner_mismatch", "學生機器尚未就緒"],
    ["ip_lookup_failed", "暫時查不到機器的 IP"],
    ["executor_error", "檢查執行失敗，原因待確認"],
  ])("%s 顯示失敗位置與證據，不判定為學生未通過", (reason, title) => {
    const target = buildBatchReviewTarget({
      execution_status: "failed", reason_code: reason, exit_code: 2,
      failure_stage: "executing", stderr_excerpt: "remote diagnostic",
      stdout_excerpt: "partial output", validation: { valid: false, error: "bad schema" },
      items: [],
    });
    const html = renderToStaticMarkup(<ExecutionFailure target={target} />);
    expect(html).toContain(title);
    expect(html).toContain(`原因代碼：${reason}；失敗階段：executing`);
    expect(html).toContain("remote diagnostic");
    expect(html).toContain("partial output");
    expect(html).toContain("bad schema");
    expect(html).toContain("結束代碼 2");
    expect(html).toContain("無法據此判定學生作業是否通過");
  });

  test("觀察節點不可用的檢查項不計入待核查，學生不卡在待確認", () => {
    const target = buildBatchReviewTarget({
      execution_status: "completed",
      items: [
        {
          rubric_item_id: "item-peer", title: "ping P2", status: "unknown",
          evidence_state: "unavailable", reason_code: "peer_unavailable",
          checks: [{ id: "ping-p2", title: "ping P2", status: "unknown" }],
        },
        {
          rubric_item_id: "item-local", title: "本機檢查", status: "pass",
          evidence_state: "available",
          checks: [{ id: "local", title: "本機檢查", status: "pass" }],
        },
      ],
    });
    expect(target.parsed_result.checks.map((check) => check.id)).toEqual(["local"]);
    expect(getTargetReviewSummary(target)).toMatchObject({ kind: "unavailable", pending: 0 });
    expect(aggregateStudentCheckTotals([{ target }])).toMatchObject({ pass: 1, pending: 0 });
    expect(getStudentOverviewStatus([{ target }]).kind).toBe("unavailable");
  });

  test("有一項不可判定時 checkOutcome 是 unavailable，不算通過也不算尚未檢查", () => {
    const withPass = buildBatchReviewTarget({
      execution_status: "completed",
      items: [
        {
          rubric_item_id: "item-peer", title: "ping P2", status: "unknown",
          evidence_state: "unavailable", reason_code: "peer_unavailable",
          checks: [{ id: "ping-p2", title: "ping P2", status: "unknown" }],
        },
        {
          rubric_item_id: "item-local", title: "本機檢查", status: "pass",
          evidence_state: "available",
          checks: [{ id: "local", title: "本機檢查", status: "pass" }],
        },
      ],
    });
    expect(checkOutcome([{ target: withPass }])).toEqual({ kind: "unavailable", count: 1 });

    const onlyUnavailable = buildBatchReviewTarget({
      execution_status: "completed",
      items: [{
        rubric_item_id: "item-peer", title: "ping P2", status: "unknown",
        evidence_state: "unavailable", reason_code: "peer_unavailable",
        checks: [{ id: "ping-p2", title: "ping P2", status: "unknown" }],
      }],
    });
    expect(checkOutcome([{ target: onlyUnavailable }])).toEqual({ kind: "unavailable", count: 1 });
  });

  test("不可判定外另有一項未通過或待判定時，checkOutcome 仍優先顯示 fail 或 pending", () => {
    const peerItem = {
      rubric_item_id: "item-peer", title: "ping P2", status: "unknown",
      evidence_state: "unavailable", reason_code: "peer_unavailable",
      checks: [{ id: "ping-p2", title: "ping P2", status: "unknown" }],
    };
    const withFail = buildBatchReviewTarget({
      execution_status: "completed",
      items: [
        peerItem,
        {
          rubric_item_id: "item-fail", title: "失敗檢查", status: "fail",
          evidence_state: "available",
          checks: [{ id: "failed", title: "失敗檢查", status: "fail" }],
        },
      ],
    });
    expect(checkOutcome([{ target: withFail }])).toMatchObject({ kind: "fail" });

    const withWarning = buildBatchReviewTarget({
      execution_status: "completed",
      items: [
        peerItem,
        {
          rubric_item_id: "item-warn", title: "需判定檢查", status: "warning",
          evidence_state: "available",
          checks: [{ id: "warn-check", title: "需判定檢查", status: "warning" }],
        },
      ],
    });
    expect(checkOutcome([{ target: withWarning }])).toMatchObject({ kind: "pending" });
  });

  test("待判定項已判為通過且另有不可判定項時，機器摘要與 checkOutcome 都是 unavailable", () => {
    const target = buildBatchReviewTarget({
      execution_status: "completed",
      teacher_review: { feedback: "", decisions: { "warn-check": "pass" } },
      items: [
        {
          rubric_item_id: "item-peer", title: "ping P2", status: "unknown",
          evidence_state: "unavailable", reason_code: "peer_unavailable",
          checks: [{ id: "ping-p2", title: "ping P2", status: "unknown" }],
        },
        {
          rubric_item_id: "item-warn", title: "需判定檢查", status: "warning",
          evidence_state: "available",
          checks: [{ id: "warn-check", title: "需判定檢查", status: "warning" }],
        },
      ],
    });
    expect(getTargetReviewSummary(target).kind).toBe("unavailable");
    expect(checkOutcome([{ target }])).toEqual({ kind: "unavailable", count: 1 });
  });

  test("缺少步驟的檢查點整組不計入待核查", () => {
    const target = buildBatchReviewTarget({
      execution_status: "completed",
      items: [{
        rubric_item_id: "item-1", title: "檢查", status: "unknown",
        evidence_state: "incomplete", missing_check_ids: ["missing-step"],
        checks: [{ id: "got", title: "已取得", status: "unknown" }],
      }],
    });
    expect(target.parsed_result.checks).toEqual([]);
    expect(getTargetReviewSummary(target)).toMatchObject({ kind: "unavailable", pending: 0 });
    expect(aggregateStudentCheckTotals([{ target }]).pending).toBe(0);
  });

  test("缺少步驟優先於部分通過或待核查標籤", () => {
    const badge = checkpointBadge({ status: "unknown", missing_check_ids: ["b"], checks: [{ id: "a", status: "pass" }] });
    expect(badge.label).toBe("證據不完整");
    expect(badge.kind).not.toBe("pass");
  });

  test("失敗執行保留下來的 pass 不計入學生成績", () => {
    const target = { status: "failed", parsed_result: { checks: [{ id: "a", status: "pass" }] } };
    expect(aggregateStudentCheckTotals([{ target }]).pass).toBe(0);
    expect(checkOutcome([{ target }])).toEqual({ kind: "error", count: 1 });
  });

  test("檔案不存在與空檔案仍顯示原始證據，不顯示假的指令例外", () => {
    const raw = JSON.stringify({ exists: false });
    expect(getCheckResultSummary({ raw, evidence: "" })).toBe("檔案或目錄不存在");
    const html = renderToStaticMarkup(<CommandLog raw={raw} />);
    expect(html).toContain("false");
    expect(html).not.toContain("執行例外");

    const emptyRaw = JSON.stringify({ text: "" });
    const emptyHtml = renderToStaticMarkup(<CommandLog raw={emptyRaw} />);
    expect(emptyHtml).toContain("&quot;text&quot;");
    expect(emptyHtml).not.toContain("執行例外");
  });
});
