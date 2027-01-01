#!/usr/bin/env python3
"""AI API 真實環境一次健檢：點數上限、合併排隊、長輸出保活。

對部署好的測試環境（公開 API）跑一組有通過標準的檢查，每項輸出
``[PASS]／[FAIL]／[SKIP] 檢查ID — 證據（實際量到的數字）``，結尾列出摘要與
「未由腳本驗證的手動項目」。預設只讀：不改後台設定、不建立帳號或金鑰。

前置（本機 ignored 檔 ``.env.ai-api-load.local``，範本見 ``.env.ai-api-load.example``）：

    AI_API_PUBLIC_BASE_URL=https://example.test/api/v1
    CCAI_API_KEY_01=ccai_...        # 至少 5 把、屬於不同的非管理員帳號
    AI_API_CAPACITY=model-a=60      # 模型容量 C（queue.* 與 combo.* 用；排隊上限 Q = floor(1.65 * C)）
    AI_API_SEATS=model-a=24         # 模型處理席位 S（combo.* 用；combo 另需 AI_API_CAPACITY）

用法（在專案根目錄）：

    # 列出所有檢查（不連線）
    python scripts/AI_live_test/ai_api_health_live.py --list

    # 先看會跑什麼、各送幾個請求（只讀 /models 與 status，不送生成請求）
    python scripts/AI_live_test/ai_api_health_live.py --dry-run

    # quick 健檢（預設，約 8–12 分鐘）
    python scripts/AI_live_test/ai_api_health_live.py --model M

    # 指定檢查：ID 支援 *；可重複；--suite 選整組；--skip 排除
    python scripts/AI_live_test/ai_api_health_live.py --only points.exhaust --only 'keepalive.*'
    python scripts/AI_live_test/ai_api_health_live.py --suite points,keepalive --skip points.in-progress

    # 長輸出：跨過舊的 300 秒時限（full 預設就是 330 秒）
    python scripts/AI_live_test/ai_api_health_live.py --suite keepalive --long-seconds 330

    # 完整（含重負載項目；combo.* 與超過 120 秒的 retry-storm 需要 --yes），約 25–40 分鐘
    python scripts/AI_live_test/ai_api_health_live.py --profile full --yes --model M

    # 合併到 main 後第一次正式驗收：SKIP 也算失敗
    python scripts/AI_live_test/ai_api_health_live.py --strict --model M

檢查（ID 就是 --only／--skip 的單位；``pre`` 一律會先跑）：

    pre.models / pre.status / pre.window     金鑰、模型清單一致、同時數為 0、點數視窗乾淨
    points.status-math                       每個模型的 remaining 等於 (預算 - 已用) // 扣點
    points.shared-pool                       呼叫模型 A 後，模型 B 的 remaining 同步減少
    points.exhaust (full)                    連續呼叫到第一個 429：次數、scope、Retry-After
    points.no-charge                         不限模型、400、下線模型 403 都不扣點
    points.in-progress                       同時送 M+1 個：M 個 200、1 個 429 in_progress
    points.unlimited-account (full)          點數無限的帳號不出現 429
    queue.burst / queue.fairness             合併排隊：全 200、公平性（需 AI_API_CAPACITY）
    queue.overflow / queue.retry-storm (full) 超出佇列回 503＋Retry-After、被拒重送不出錯
    queue.unlimited-model (full)             平台不限速模型不排隊（需 --allow-admin、管理員 key
                                             與 --unlimited-model 指定平台不限速模型；
                                             每人上限為不限不代表平台不限速）
    keepalive.calibrate / .nonstream / .stream  量速度後長生成：30 秒送 headers、每 15 秒保活
    keepalive.long-prompt / .disconnect (full)  長 prompt（需 --prompt-tokens）、斷線釋放席位
    combo.long-under-queue (full, --yes)     席位數＋2 個長生成同時送（需 AI_API_SEATS 與 AI_API_CAPACITY）

--suite 會跑該組全部檢查（不看 profile）；--only 優先於 profile。其餘旗標（--capacity、
--seats、--unlimited-model、--long-model、--max-calls、--per-key、--keys、--env-file…）
見 --help 與手冊「真實環境健檢」。

退出碼：0 全 PASS（或只有 SKIP）、1 有 FAIL（--strict 時 SKIP 也算）、2 設定錯誤、130 中斷。
報告：``test-results/ai-api-health/latest.json``；金鑰一律遮蔽，只記主機名稱。
SKIP 不是通過：保活檢查在回應沒有跨過 30 秒時會 SKIP 並說明原因（提高 --long-seconds
或換較慢的模型）。耗點檢查會優先換還沒用過的 key，並在每次前等點數視窗歸零。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ai_api_live.health_cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
