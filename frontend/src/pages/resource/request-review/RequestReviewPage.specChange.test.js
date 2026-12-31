import { beforeAll, describe, expect, test } from "vitest";

import i18n from "../../../i18n";
import {
  cancellationNote,
  changeTypeLabel,
  normalizeSpecRequest,
  specChangeLabel,
  specRequestTitle,
  vmCancellationText,
  vmRequestGpuText,
} from "./RequestReviewPage";

// en／ja 語系檔改為用到才載入；三語都要有譯文
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

const tFor = (lng) => i18n.getFixedT(lng, "resource");

describe("規格調整的審核欄位", () => {
  test("變更類型顯示三語標籤，不是後端的 enum 值", () => {
    for (const lng of ["zh-TW", "en", "ja"]) {
      const t = tFor(lng);
      for (const type of ["cpu", "memory", "disk", "combined", "expiry", "gpu"]) {
        const label = changeTypeLabel(type, t);
        expect(label, `${lng} ${type}`).not.toBe(type === "cpu" ? "cpu" : type);
        expect(label, `${lng} ${type}`).not.toContain("RequestReviewPage.");
      }
    }
    expect(changeTypeLabel("combined", tFor("zh-TW"))).toBe("多項規格");
    expect(changeTypeLabel("expiry", tFor("en"))).toBe("Expiry extension");
  });

  test("沒見過的類型照原樣顯示，沒有類型顯示 -", () => {
    const t = tFor("zh-TW");
    expect(changeTypeLabel("somethingElse", t)).toBe("somethingElse");
    expect(changeTypeLabel(null, t)).toBe("-");
  });

  test("changeTypeLabel(\"gpu\") 是「顯卡」", () => {
    expect(changeTypeLabel("gpu", tFor("zh-TW"))).toBe("顯卡");
    expect(changeTypeLabel("gpu", tFor("en"))).not.toBe("顯卡");
    expect(changeTypeLabel("gpu", tFor("ja"))).not.toBe("顯卡");
  });

  test("記憶體跟建立申請一樣以 GB 顯示，箭頭與到期日一致", () => {
    const t = tFor("en");
    const text = specChangeLabel({ current_cpu: 2, requested_cpu: 4, current_memory: 16384, requested_memory: 32768 }, t);
    expect(text).toBe("CPU 2 → 4 / RAM 16.0 → 32.0 GB");
    expect(text).not.toContain("->");
  });

  test("沒有任何數值時退回變更類型的標籤", () => {
    expect(specChangeLabel({ change_type: "combined" }, tFor("zh-TW"))).toBe("多項規格");
  });

  test("延長到期日的申請在清單標題就寫「延長到期日」，不是籠統的「規格調整」", () => {
    const named = { change_type: "expiry", resource_name: "qa-student-lxc", vmid: 223 };
    expect(specRequestTitle(named, tFor("zh-TW"))).toBe("qa-student-lxc（VMID 223）延長到期日");
    expect(specRequestTitle({ change_type: "expiry", vmid: 223 }, tFor("zh-TW"))).toBe("VMID 223 延長到期日");
    expect(specRequestTitle({ change_type: "memory", resource_name: "qa-student-lxc", vmid: 223 }, tFor("zh-TW")))
      .toBe("qa-student-lxc（VMID 223）規格調整");
    for (const lng of ["en", "ja"]) {
      const title = specRequestTitle(named, tFor(lng));
      expect(title, lng).not.toContain("RequestReviewPage.");
      expect(title, lng).toContain("qa-student-lxc");
    }
  });

  test("申請改成無期限：標題與變更摘要都寫明無期限，不是空白的到期日", () => {
    const request = {
      change_type: "expiry",
      resource_name: "lab-gpu",
      vmid: 301,
      current_expiry_date: "2026-12-31",
      requested_expiry_date: null,
      requested_no_expiry: true,
    };
    const t = tFor("zh-TW");
    expect(specRequestTitle(request, t)).toBe("lab-gpu（VMID 301）改成無期限");
    expect(specRequestTitle({ ...request, resource_name: null }, t)).toBe("VMID 301 改成無期限");
    expect(specChangeLabel(request, t)).toContain("2026-12-31");
    expect(specChangeLabel(request, t)).toContain("無期限");
    for (const lng of ["en", "ja"]) {
      expect(specRequestTitle(request, tFor(lng)), lng).not.toContain("RequestReviewPage.");
      expect(specChangeLabel(request, tFor(lng)), lng).not.toContain("RequestReviewPage.");
      expect(specChangeLabel(request, tFor(lng)), lng).not.toContain("null");
    }
  });
});

describe("建立申請的 GPU 與撤銷標記", () => {
  test("選了 vGPU profile 時 GPU 欄同時顯示 mapping 與 profile", () => {
    expect(vmRequestGpuText({ gpu_mapping_id: "h200", gpu_mdev_profile: "h200-4gb" }, tFor("zh-TW")))
      .toBe("h200 · h200-4gb");
    expect(vmRequestGpuText({ gpu_mapping_id: "h200", gpu_mdev_profile: null }, tFor("zh-TW"))).toBe("h200");
    expect(vmRequestGpuText({ gpu_mapping_id: null, gpu_mdev_profile: null }, tFor("zh-TW"))).toBe("未申請");
    for (const lng of ["en", "ja"]) {
      expect(vmRequestGpuText({ gpu_mapping_id: "h200", gpu_mdev_profile: "h200-4gb" }, tFor(lng)))
        .toBe("h200 · h200-4gb");
      expect(vmRequestGpuText({}, tFor(lng)), lng).not.toContain("RequestReviewPage.");
    }
  });

  test("系統撤銷標記不顯示原句，superseded 改寫成翻譯文字", () => {
    const t = tFor("zh-TW");
    for (const marker of [
      "Cancelled by requester",
      "Cancelled by admin",
      "Cancelled by quick-practice reclaim",
      "Cancelled: resource ownership transferred",
      "Resource deleted by user",
    ]) {
      expect(cancellationNote({ cancel_comment: marker }, t), marker).toBeNull();
    }
    const superseded = cancellationNote(
      { cancel_comment: "Superseded: an admin changed the expiry directly" }, t,
    );
    expect(superseded).toBe("管理員已直接更改到期日，這筆延期申請因此不需要再審核。");
    expect(superseded).not.toContain("Superseded");
    expect(cancellationNote({ cancel_comment: "使用者自行撤銷" }, t)).toBe("使用者自行撤銷");
    expect(cancellationNote({}, t)).toBeNull();
    for (const lng of ["en", "ja"]) {
      const text = cancellationNote(
        { cancel_comment: "Superseded: an admin changed the expiry directly" }, tFor(lng),
      );
      expect(text, lng).not.toContain("Superseded");
      expect(text, lng).not.toContain("RequestReviewPage.");
    }
  });

  test("建立申請的取消標記改寫成三語句子，不是審核備註", () => {
    expect(vmCancellationText({ review_comment: "Cancelled by requester" }, tFor("zh-TW"))).toBe("由申請人取消");
    expect(vmCancellationText({ review_comment: "Cancelled by admin" }, tFor("zh-TW"))).toBe("由管理員取消");
    expect(vmCancellationText({ review_comment: "Cancelled by quick-practice reclaim" }, tFor("zh-TW")))
      .toBe("因快速練習回收而取消");
    expect(vmCancellationText({ review_comment: "Cancelled because the account was deleted" }, tFor("zh-TW")))
      .toBe("因帳號已刪除而取消");
    expect(vmCancellationText({ review_comment: "人留的備註" }, tFor("zh-TW"))).toBeNull();
    expect(vmCancellationText({}, tFor("zh-TW"))).toBeNull();
    for (const lng of ["en", "ja"]) {
      expect(vmCancellationText({ review_comment: "Cancelled by requester" }, tFor(lng)), lng)
        .not.toContain("RequestReviewPage.");
      expect(vmCancellationText({ review_comment: "Cancelled because the account was deleted" }, tFor(lng)), lng)
        .not.toContain("RequestReviewPage.");
    }
  });
});

describe("顯卡申請的審核欄位", () => {
  /* 形狀照後端 SpecChangeRequestPublic（task-8 報告擷取的實際回應） */
  const gpuRequest = (overrides = {}) => ({
    id: "d0393e07",
    vmid: 150,
    resource_name: "gpu-vm",
    resource_exists: true,
    user_id: "owner-id",
    user_email: "owner@example.com",
    user_full_name: "Owner O",
    change_type: "gpu",
    reason: "Need a GPU for the deep learning course",
    current_cpu: null,
    current_memory: null,
    current_disk: null,
    requested_cpu: null,
    requested_memory: null,
    requested_disk: null,
    current_expiry_date: null,
    requested_expiry_date: null,
    requested_no_expiry: false,
    status: "pending",
    reviewer_id: null,
    review_comment: null,
    reviewed_at: null,
    applied_at: null,
    apply_started_at: null,
    apply_error: null,
    apply_status: null,
    created_at: "2026-12-17T04:01:29.792881",
    current_gpus: [{ mapping_id: "gpu1", mdev_profile: "nvidia-4", label: "NVIDIA A100 80GB · A100-4C" }],
    requested_gpus: [{ mapping_id: "gpu0", mdev_profile: null, label: "RTX 4090" }],
    current_node: "pve-a",
    target_node: "pve-b",
    direct: false,
    reviewer_name: null,
    ...overrides,
  });

  test("normalizeSpecRequest 顯卡申請", () => {
    const t = tFor("zh-TW");
    const row = normalizeSpecRequest(gpuRequest(), t);
    expect(row.gpuText).toBe("RTX 4090");
    expect(row.nodeText).toBe("pve-a → pve-b");
    expect(row.paramText).toBe("顯卡");
    expect(row.user).toBe("Owner O");
    expect(row.directText).toBeNull();
    expect(row.reason).toBe("Need a GPU for the deep learning course");

    const direct = normalizeSpecRequest(
      gpuRequest({
        direct: true,
        status: "approved",
        reason: "Direct GPU change by admin",
        reviewer_name: "Admin A",
        target_node: null,
      }),
      t,
    );
    /* 申請人照舊是機器擁有者，另外一欄寫是哪位管理員做的 */
    expect(direct.user).toBe("Owner O");
    expect(direct.userSubtext).toBe("owner@example.com");
    expect(direct.directText).toBe("管理員直接調整（執行者：Admin A）");
    /* 後端固定的英文理由不顯示，理由框改寫這一句 */
    expect(direct.reason).toBe("管理員直接調整（執行者：Admin A）");
    /* 不用搬：節點欄照舊是 VMID */
    expect(direct.nodeText).toBe("VMID 150");
  });

  test("direct cancellation preserves the original executor and exposes the canceller", () => {
    const row = normalizeSpecRequest(gpuRequest({
      direct: true,
      status: "cancelled",
      reviewer_name: "Admin A",
      cancelled_by_name: "Admin B",
      cancelled_at: "2026-12-21T06:00:00Z",
      cancel_comment: "Cancelled by admin",
    }), tFor("zh-TW"));

    expect(row.directText).toContain("Admin A");
    expect(row.directText).not.toContain("Admin B");
    expect(row.cancelledByName).toBe("Admin B");
    expect(row.cancelledAt).toBe("2026-12-21T06:00:00Z");
    expect(row.cancelComment).toBe("Cancelled by admin");
  });

  test("normalizeSpecRequest 不知道目前節點但要搬時寫「→ 目標節點」，不寫 null", () => {
    const row = normalizeSpecRequest(gpuRequest({ current_node: null }), tFor("zh-TW"));
    expect(row.nodeText).toBe("→ pve-b");
    expect(row.nodeText).not.toContain("null");
  });

  test("normalizeSpecRequest 目標節點就是目前節點時不算搬移", () => {
    const row = normalizeSpecRequest(gpuRequest({ target_node: "pve-a" }), tFor("zh-TW"));
    expect(row.nodeText).toBe("VMID 150");
  });

  test("拔掉全部顯卡時顯示「無」，不是語系 key（「無」在 personal 命名空間）", () => {
    const request = gpuRequest({ requested_gpus: [], target_node: null });
    expect(normalizeSpecRequest(request, tFor("zh-TW")).gpuText).toBe("無");
    expect(specChangeLabel(request, tFor("zh-TW"))).toBe("顯卡 NVIDIA A100 80GB · A100-4C → 無");
    for (const lng of ["en", "ja"]) {
      const row = normalizeSpecRequest(request, tFor(lng));
      expect(row.gpuText, lng).not.toContain("SpecRequest.");
      expect(row.gpuText, lng).not.toBe("無");
      expect(specChangeLabel(request, tFor(lng)), lng).not.toContain("SpecRequest.");
    }
  });

  test("specChangeLabel 寫出多張顯卡的變化", () => {
    const request = gpuRequest({
      current_gpus: [{ mapping_id: "gpu0", mdev_profile: null, label: "RTX 4090" }],
      requested_gpus: [
        { mapping_id: "gpu0", mdev_profile: null, label: "RTX 4090" },
        { mapping_id: "gpu1", mdev_profile: "nvidia-4", label: "NVIDIA A100 80GB · A100-4C" },
      ],
    });
    expect(specChangeLabel(request, tFor("zh-TW")))
      .toBe("顯卡 RTX 4090 → RTX 4090 + NVIDIA A100 80GB · A100-4C");
    for (const lng of ["en", "ja"]) {
      const text = specChangeLabel(request, tFor(lng));
      expect(text, lng).not.toContain("RequestReviewPage.");
      expect(text, lng).not.toContain("顯卡");
      expect(text, lng).toContain("RTX 4090 + NVIDIA A100 80GB · A100-4C");
      const direct = normalizeSpecRequest({ ...request, direct: true, reviewer_name: "Admin A" }, tFor(lng));
      expect(direct.user, lng).toBe("Owner O");
      expect(direct.directText, lng).toContain("Admin A");
      expect(direct.directText, lng).not.toContain("RequestReviewPage.");
      expect(direct.directText, lng).not.toContain("管理員");
    }
  });

  test("套用中斷與等待套用是不同的進度：中斷不顯示成套用失敗或待申請人套用", () => {
    const interrupted = normalizeSpecRequest(
      gpuRequest({ status: "approved", apply_status: "interrupted", apply_started_at: "2026-12-17T04:02:00Z" }),
      tFor("zh-TW"),
    );
    expect(interrupted.progressText).toBe("套用中斷");
    expect(interrupted.progressText).not.toBe("套用失敗");
    const ready = normalizeSpecRequest(gpuRequest({ status: "approved", apply_status: "ready" }), tFor("zh-TW"));
    expect(ready.progressText).toBe("待申請人套用");
    const failed = normalizeSpecRequest(
      gpuRequest({ status: "approved", apply_status: "failed", apply_error: "boom" }),
      tFor("zh-TW"),
    );
    expect(failed.progressText).toBe("套用失敗");
    for (const lng of ["en", "ja"]) {
      const text = normalizeSpecRequest(
        gpuRequest({ status: "approved", apply_status: "interrupted" }),
        tFor(lng),
      ).progressText;
      expect(text, lng).not.toContain("RequestReviewPage.");
      expect(text, lng).not.toBe("套用中斷");
    }
  });

  test("非顯卡申請的 GPU、節點、申請人欄位照舊", () => {
    const row = normalizeSpecRequest(
      {
        id: "x",
        vmid: 223,
        change_type: "cpu",
        current_cpu: 2,
        requested_cpu: 4,
        user_full_name: "Student S",
        user_email: "s@example.com",
        status: "pending",
        current_gpus: [],
        requested_gpus: [],
        current_node: null,
        target_node: null,
        direct: false,
        reviewer_name: null,
      },
      tFor("zh-TW"),
    );
    expect(row.gpuText).toBe("-");
    expect(row.nodeText).toBe("VMID 223");
    expect(row.user).toBe("Student S");
    expect(row.directText).toBeNull();
    expect(row.specText).toBe("CPU 2 → 4");
  });
});
