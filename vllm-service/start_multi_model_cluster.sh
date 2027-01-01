#!/usr/bin/env bash

# Start only the local vLLM instances listed in models.json.  The public
# multi-model API is LiteLLM, which is started separately (scripts/prepare-ai-stack.sh).
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG_DIR="$PROJECT_ROOT/logs"
RUNTIME_DIR="$PROJECT_ROOT/.runtime"
MAIN_LOG="$LOG_DIR/cluster.log"
PID_FILE="$RUNTIME_DIR/multi-model-cluster.pid"
STOPPING_FILE="$RUNTIME_DIR/multi-model-cluster.stopping"
# nohup 後確認子程序仍存活的秒數：預檢查失敗或參數錯誤時 main.py 通常在
# 幾秒內就結束，短一點的等待會漏掉；長一點只會讓啟動指令多等幾秒。
STARTUP_CHECK_SECONDS=5
# 等待正在關閉的舊 launcher 結束的上限（秒）：每個模型最多約 35 秒要停，
# 600 秒可容納十餘個模型仍有餘裕；超過上限就以非 0 結束，不可無限等。
# 測試可用 VLLM_STOPPING_WAIT_SECONDS 縮短。
if [[ "${VLLM_STOPPING_WAIT_SECONDS:-}" =~ ^[0-9]+$ ]]; then
    STOPPING_WAIT_SECONDS="$VLLM_STOPPING_WAIT_SECONDS"
else
    STOPPING_WAIT_SECONDS=600
fi

if [[ -x "$PROJECT_ROOT/.venv/bin/python" ]]; then
    PYTHON_BIN="$PROJECT_ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
else
    echo "找不到可用的 Python（需要 python3）。"
    exit 1
fi

mkdir -p "$LOG_DIR" "$RUNTIME_DIR"

# 取得程序的完整命令列。取不到（例如沒有 /proc 且沒有 ps）時回傳 1，
# 呼叫端不可把這種情形當成「確認不是本服務」。
process_cmdline() {
    local pid="$1"
    if [[ -r "/proc/$pid/cmdline" ]]; then
        tr '\0' ' ' < "/proc/$pid/cmdline"
        return 0
    fi
    if command -v ps >/dev/null 2>&1; then
        local args
        args="$(ps -p "$pid" -o args= 2>/dev/null || true)"
        if [[ -n "$args" ]]; then
            printf '%s' "$args"
            return 0
        fi
    fi
    return 1
}

# 回傳 0 表示程序仍在（不是 zombie），1 表示已結束或不存在。
# 剛退出的背景子程序在父程序 wait 之前是 zombie，kill -0 仍會成功，
# 所以只用 kill -0 會把已死掉的程序誤判為活著。
process_is_alive() {
    local pid="$1"
    kill -0 "$pid" >/dev/null 2>&1 || return 1
    if [[ -r "/proc/$pid/stat" ]]; then
        local stat_text state
        stat_text="$(cat "/proc/$pid/stat" 2>/dev/null || true)"
        # comm 可能含空格或括號，state 在最後一個 ") " 之後的第一個字元。
        state="${stat_text##*) }"
        state="${state%% *}"
        [[ -n "$state" && "$state" != "Z" ]]
        return
    fi
    if command -v ps >/dev/null 2>&1; then
        local ps_state
        ps_state="$(ps -p "$pid" -o stat= 2>/dev/null || true)"
        [[ -n "$ps_state" && "$ps_state" != Z* ]]
        return
    fi
    return 0
}

# PID 是否為本腳本啟動的 cluster launcher。只用 kill -0 不夠：PID 檔留在
# .runtime/，主機重開機後該 PID 可能被別的程序重用。PROCESS_CMDLINE_UNKNOWN
# 在取不到命令列時設為 1，讓呼叫端用非 0 結束而非誤報已在執行。
PROCESS_CMDLINE_UNKNOWN=0
is_cluster_launcher() {
    local pid="$1"
    local cmdline
    if ! cmdline="$(process_cmdline "$pid")"; then
        PROCESS_CMDLINE_UNKNOWN=1
        return 1
    fi
    PROCESS_CMDLINE_UNKNOWN=0
    [[ "$cmdline" == *"main.py cluster"* ]]
}

# 讀取 stopping 標記內的 PID；標記不存在或內容不是數字時回傳 1，
# 呼叫端視為沒有正在關閉的 launcher（舊標記由呼叫端刪除）。
stopping_pid() {
    [[ -f "$STOPPING_FILE" ]] || return 1
    local pid
    pid="$(cat "$STOPPING_FILE" 2>/dev/null || true)"
    [[ "$pid" =~ ^[0-9]+$ ]] || return 1
    printf '%s' "$pid"
}

# 等待正在關閉的 launcher 結束；逾時回傳 1，呼叫端以非 0 結束。
# 舊 vLLM 還在停、GPU 與埠還被占著時啟動新的只會失敗，不可跳過等待。
wait_for_stopping_launcher() {
    local pid="$1"
    local wait_polls=$((STOPPING_WAIT_SECONDS * 2))
    local attempt
    echo "多模型 cluster 正在關閉 (PID: $pid)，等待它結束後再啟動..." >&2
    for ((attempt = 0; attempt <= wait_polls; attempt++)); do
        if ! process_is_alive "$pid"; then
            return 0
        fi
        if (( attempt == wait_polls )); then
            break
        fi
        sleep 0.5
    done
    if process_is_alive "$pid"; then
        echo "多模型 cluster 仍在關閉 (PID: $pid)，等待 ${STOPPING_WAIT_SECONDS} 秒後仍未結束，拒絕啟動新的程序。" >&2
        echo "主控日誌: $MAIN_LOG" >&2
        return 1
    fi
    return 0
}

if [[ -f "$PID_FILE" ]]; then
    EXISTING_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ "$EXISTING_PID" =~ ^[0-9]+$ ]] && process_is_alive "$EXISTING_PID"; then
        if is_cluster_launcher "$EXISTING_PID"; then
            STOPPING_PID=""
            if STOPPING_PID="$(stopping_pid)"; then
                if [[ "$STOPPING_PID" == "$EXISTING_PID" ]]; then
                    # 標記內的 PID 與活著的 launcher 相同：它正在關閉，
                    # 等它結束再往下啟動新的，不要誤報「已在背景執行中」。
                    if ! wait_for_stopping_launcher "$EXISTING_PID"; then
                        exit 1
                    fi
                    echo "舊的多模型 cluster 程序已結束，改為重新啟動。"
                else
                    # 標記內的 PID 與 launcher 不符，是上次關閉留下的
                    # 過期標記，刪除後照常回報已在執行中。
                    rm -f "$STOPPING_FILE"
                    echo "多模型 cluster 已在背景執行中 (PID: $EXISTING_PID)。"
                    echo "主控日誌: $MAIN_LOG"
                    exit 0
                fi
            else
                # 沒有標記（或標記內容無效）：仍在服務中。
                rm -f "$STOPPING_FILE"
                echo "多模型 cluster 已在背景執行中 (PID: $EXISTING_PID)。"
                echo "主控日誌: $MAIN_LOG"
                exit 0
            fi
        elif [[ "$PROCESS_CMDLINE_UNKNOWN" -eq 1 ]]; then
            echo "無法確認 PID $EXISTING_PID 是否為多模型 cluster，拒絕重複啟動。" >&2
            echo "主控日誌: $MAIN_LOG" >&2
            exit 1
        else
            echo "PID 檔中的 PID $EXISTING_PID 已不是多模型 cluster（可能已被其他程序重用），改為重新啟動。"
        fi
    fi
    rm -f "$PID_FILE"
fi
# 沒有活著的舊 launcher 時，剩下的 stopping 標記都是過期的，
# 啟動前先刪掉，不要讓新 launcher 的標記被舊內容混淆。
rm -f "$STOPPING_FILE"

cd "$PROJECT_ROOT"
# flashinfer JIT compile 需要 ninja 等工具，必須讓 venv/bin 在 PATH 中
export PATH="$PROJECT_ROOT/.venv/bin:$PATH"
export VLLM_STOPPING_MARKER_FILE="$STOPPING_FILE"
nohup "$PYTHON_BIN" main.py cluster --base-env .env.API "$@" >> "$MAIN_LOG" 2>&1 &
PID="$!"
echo "$PID" > "$PID_FILE"

# nohup 只是把程序丟到背景，不代表啟動成功：預檢查失敗或參數錯誤時
# main.py 會在幾秒內結束，必須等一小段時間確認它還活著再回報成功。
report_startup_failure() {
    echo "多模型 vLLM cluster 啟動後立刻結束（PID: $PID），請檢查主控日誌。" >&2
    echo "主控日誌: $MAIN_LOG" >&2
    rm -f "$PID_FILE"
    if [[ -f "$MAIN_LOG" ]]; then
        tail -n 50 "$MAIN_LOG" >&2 || true
    fi
    exit 1
}

STARTUP_CHECKS=$((STARTUP_CHECK_SECONDS * 2))
for ((attempt = 0; attempt <= STARTUP_CHECKS; attempt++)); do
    if ! process_is_alive "$PID"; then
        report_startup_failure
    fi
    if ((attempt < STARTUP_CHECKS)); then
        sleep 0.5
    fi
done

echo "多模型 vLLM cluster 已背景啟動 (PID: $PID)。"
echo "主控日誌: $MAIN_LOG"
