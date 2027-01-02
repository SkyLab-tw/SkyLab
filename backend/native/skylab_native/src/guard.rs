//! 安全 pattern 預篩選：只搬 Rust `regex` 可直接對應的規則。
//!
//! 規則來源與順序：
//! 1. `app.ai.pve_log.ssh_guard._BLACKLIST_RULES` 中不含 lookaround、
//!    backreference 與指令位置判斷的可搬移規則（依該清單順序）。
//! 2. `app.ai.teacher_judge.script_policy.DENY_PATTERNS` 中不含
//!    lookaround 的可搬移規則（依該清單順序）。
//!
//! 留在 Python 的規則：`rm -rf`（lookahead）、Fork Bomb（backreference）、
//! `curl`／`wget`／`base64` 經 `_SHELL_AFTER` 的包裝位置判斷、`crontab`
//! 的指令位置判斷、`_SHELL_C_PATTERN`，以及 `script_policy` 的
//! `remove-item -Recurse`／`find -delete`（lookbehind）與
//! `delete from`（lookahead）。本模組回傳的命中只作候選，Python 仍以原
//! pattern 重新驗證並保留最終政策判斷；回傳順序依本清單順序，每條
//! 規則最多回傳一次。所有 pattern 以 case-insensitive 與 DOTALL
//! （`dot_matches_new_line`）編譯，與 Python 的
//! `re.IGNORECASE | re.DOTALL` 一致。

use pyo3::prelude::*;
use regex::RegexBuilder;
use std::sync::OnceLock;

type Rule = (&'static str, &'static str);

const RULES: &[Rule] = &[
    // --- ssh_guard._BLACKLIST_RULES（可搬移規則，依原清單順序）---
    (r"\bmkfs\b", "格式化磁碟（mkfs）"),
    (r"\bdd\b.+of=/dev/", "磁碟覆寫（dd ... of=/dev/）"),
    (
        r"chmod\s+[0-9]*7[0-9]*7\s+/(?:\s|$|[;&|)])|chmod\s+-R.+777\s+/",
        "危險全域權限設定",
    ),
    (
        r">\s*/dev/(?:sd[a-z]|vd[a-z]|xvd[a-z]|nvme\d+n\d+|mmcblk\d+)",
        "直接寫入磁碟設備",
    ),
    (
        r"\bsystemctl\s+(?:--\S+\s+|-[A-Za-z]+\s+)*(?:stop|disable|mask)\s+(?:sshd|ssh|network|networking)\b",
        "停用 SSH 或網路服務",
    ),
    (
        r"\biptables\b[^;&|\n]*?(?:^|\s)(?:-F|--flush)\b|\bufw\s+(?:--force\s+)?disable\b|\bufw\s+--force\s+reset\b|\bnft\s+flush\b",
        "清空防火牆規則",
    ),
    (
        r">>?\s*~?/?(root|home/[^/\s]+)?/?\.ssh/authorized_keys",
        "寫入 SSH 授權金鑰",
    ),
    (r"\b(nc|ncat|netcat)\b.*\s-e\s|/dev/tcp/", "反向 shell"),
    (r"\b(useradd|adduser|usermod)\b", "新增或修改系統帳號"),
    (
        r"\bchmod\s+[ug]?\+s\b|\bchmod\s+0?[2-7][0-9]{3}\b",
        "設定 setuid/setgid",
    ),
    (r"\$\{IFS\}|\$IFS", "利用 IFS 拆解指令"),
    // --- script_policy.DENY_PATTERNS（可搬移規則，依原清單順序）---
    (r"\brm\s+-rf\b", "禁止使用 rm -rf 刪除檔案"),
    (r"\bdel\s+/s\b", "禁止使用 del /s 刪除檔案"),
    (r"\bdrop\s+database\b", "禁止刪除資料庫"),
    (r"\btruncate\s+table\b", "禁止清空資料表"),
    (r"\bshutdown\b", "禁止關機"),
    (r"\breboot\b", "禁止重啟"),
    (r"\bapt(?:-get)?\s+install\b", "禁止安裝系統套件"),
    (r"\bpip3?\s+install\b", "禁止安裝 Python 套件"),
    (r"\bnpm\s+install\b", "禁止安裝 npm 套件"),
    (
        r"\bchmod\b|\bchown\b|\bsystemctl\s+(?:enable|disable|restart|stop|start)\b",
        "禁止修改系統設定或服務狀態",
    ),
    (
        r"\breset\b|\bcleanup\b|\bclean\s+up\b|\bfix\b|\brepair\b",
        "禁止產生修復、清理或重設類反向操作",
    ),
];

fn compiled_rules() -> &'static [(regex::Regex, &'static str, &'static str)] {
    static COMPILED: OnceLock<Vec<(regex::Regex, &'static str, &'static str)>> = OnceLock::new();
    COMPILED.get_or_init(|| {
        RULES
            .iter()
            .map(|&(pattern, description)| {
                let regex = RegexBuilder::new(pattern)
                    .case_insensitive(true)
                    .dot_matches_new_line(true)
                    .build()
                    .expect("guard pattern 必須可編譯");
                (regex, pattern, description)
            })
            .collect()
    })
}

#[pyfunction]
fn dangerous_pattern_hits(text: &str) -> Vec<(String, String)> {
    compiled_rules()
        .iter()
        .filter(|(regex, _, _)| regex.is_match(text))
        .map(|(_, pattern, description)| ((*pattern).to_string(), (*description).to_string()))
        .collect()
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(dangerous_pattern_hits, m)?)?;
    Ok(())
}
