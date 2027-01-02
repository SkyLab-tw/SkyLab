//! 診斷輸出與 SSH 指令輸出的敏感資訊遮蔽。
//!
//! 行為與 Python 參考版（`backend/tests/native/reference_diagnostics.py`）一致：
//! 遮蔽規則依 private key → CLI `=` → CLI 空白 → URI → Authorization →
//! Bearer/Basic → 環境變數的順序逐層套用，每層都是左起不重疊掃描；
//! 引號字串認跳脫字元、配不到收尾時退回遮到行尾、引號後緊接的同值內容
//! 一併遮蔽。所有掃描都只往前推進，不回溯重掃整段輸入。

use pyo3::prelude::*;
use pyo3::types::PyString;
use regex::Regex;
use std::sync::OnceLock;

// ---------------------------------------------------------------------------
// 字元類別（對齊 Python `re` 的 Unicode 語意）
// ---------------------------------------------------------------------------

fn is_py_whitespace(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// Python 的 `\w`：字母、數字與底線。
///
/// 不可用 `char::is_alphanumeric`：它把組合符號也算成字母，
/// 緊接在後面的 `Bearer` 會被當成同一個單字而漏遮。
/// regex 的 Unicode 版本比 Python 舊時，新收錄的字不算字母，結果是多遮。
fn is_word_char(c: char) -> bool {
    static LETTER_OR_NUMBER: OnceLock<Regex> = OnceLock::new();
    if c.is_ascii() {
        return c.is_ascii_alphanumeric() || c == '_';
    }
    LETTER_OR_NUMBER
        .get_or_init(|| Regex::new(r"[\p{L}\p{N}]").expect("字元類別必須可編譯"))
        .is_match(c.encode_utf8(&mut [0; 4]))
}

/// Python `(?i)` 的大小寫折疊，只處理會對到 ASCII 的字元：
/// 除了 A-Z，`İ`／`ı`、`ſ`、`K`（U+212A）也分別等同 i、s、k。
fn fold_ci(c: char) -> char {
    match c {
        '\u{130}' | '\u{131}' => 'i',
        '\u{17f}' => 's',
        '\u{212a}' => 'k',
        _ => c.to_ascii_lowercase(),
    }
}

fn skip_py_whitespace(chars: &[char], mut i: usize) -> usize {
    while i < chars.len() && is_py_whitespace(chars[i]) {
        i += 1;
    }
    i
}

fn is_flag_char(c: char) -> bool {
    fold_ci(c).is_ascii_alphanumeric() || c == '_' || c == '-'
}

fn chars_to_string(chars: &[char]) -> String {
    chars.iter().collect()
}

/// 從 `pos` 起不分大小寫比對 `literal`（一律是小寫 ASCII），回傳結尾位置。
///
/// 長文字的每個位置都會呼叫上百次，這裡不可配置記憶體。
fn match_literal_ci(chars: &[char], pos: usize, literal: &str) -> Option<usize> {
    debug_assert!(literal.is_ascii());
    let end = pos + literal.len();
    let window = chars.get(pos..end)?;
    window
        .iter()
        .zip(literal.bytes())
        .all(|(c, expected)| fold_ci(*c) == char::from(expected))
        .then_some(end)
}

// ---------------------------------------------------------------------------
// 遮蔽核心
// ---------------------------------------------------------------------------

/// `_SECRET_CORE` 的各替代式；回傳可能的結尾位置，順序與 regex
/// 試替代式的順序相同（較長的先試，`[_-]?` 先試帶分隔符）。
fn core_ends(chars: &[char], pos: usize) -> Vec<usize> {
    let mut ends = Vec::new();
    let mut push = |end: usize| {
        if !ends.contains(&end) {
            ends.push(end);
        }
    };
    if let Some(end) = match_literal_ci(chars, pos, "password") {
        push(end);
    }
    if let Some(end) = match_literal_ci(chars, pos, "passwd") {
        push(end);
    }
    for (head, tail) in [("private", "key"), ("access", "key"), ("api", "key")] {
        if let Some(head_end) = match_literal_ci(chars, pos, head) {
            if head_end < chars.len() && (chars[head_end] == '_' || chars[head_end] == '-') {
                if let Some(end) = match_literal_ci(chars, head_end + 1, tail) {
                    push(end);
                }
            }
            if let Some(end) = match_literal_ci(chars, head_end, tail) {
                push(end);
            }
        }
    }
    if let Some(end) = match_literal_ci(chars, pos, "apikey") {
        push(end);
    }
    if let Some(end) = match_literal_ci(chars, pos, "secret") {
        push(end);
    }
    if let Some(end) = match_literal_ci(chars, pos, "token") {
        push(end);
    }
    if let Some(end) = match_literal_ci(chars, pos, "pwd") {
        push(end);
    }
    if let Some(end) = match_literal_ci(chars, pos, "pass") {
        push(end);
    }
    ends
}

/// 解析 `_QUOTED_STRING`：回傳 (結尾位置, 開頭字串, 結尾字串)。
/// 內容以跳脫單位掃描；掃不到收尾時退回最近一個「反斜線+引號」當收尾，
/// 與 regex 的貪婪加回溯等價。
fn parse_quoted(chars: &[char], pos: usize) -> Option<(usize, String, String)> {
    if pos >= chars.len() {
        return None;
    }
    let (mut i, quote, opening) = if chars[pos] == '\\'
        && pos + 1 < chars.len()
        && (chars[pos + 1] == '"' || chars[pos + 1] == '\'')
    {
        (pos + 2, chars[pos + 1], format!("\\{}", chars[pos + 1]))
    } else if chars[pos] == '"' || chars[pos] == '\'' {
        (pos + 1, chars[pos], chars[pos].to_string())
    } else {
        return None;
    };
    let mut backtracks: Vec<usize> = Vec::new();
    loop {
        if i >= chars.len() {
            return backtracks.pop().map(|bp| (bp + 2, opening, format!("\\{quote}")));
        }
        let c = chars[i];
        if c == quote {
            return Some((i + 1, opening, quote.to_string()));
        }
        if c == '\\' {
            if i + 1 < chars.len() && chars[i + 1] != '\n' {
                if chars[i + 1] == quote {
                    backtracks.push(i);
                }
                i += 2;
                continue;
            }
            return backtracks.pop().map(|bp| (bp + 2, opening, format!("\\{quote}")));
        }
        if c == '\r' || c == '\n' {
            return backtracks.pop().map(|bp| (bp + 2, opening, format!("\\{quote}")));
        }
        i += 1;
    }
}

fn quoted_tail_end(chars: &[char], pos: usize) -> usize {
    if pos < chars.len()
        && !is_py_whitespace(chars[pos])
        && !matches!(chars[pos], ',' | ';' | '}' | ']' | ')')
    {
        let mut i = pos + 1;
        while i < chars.len()
            && !is_py_whitespace(chars[i])
            && !matches!(chars[i], ',' | ';')
        {
            i += 1;
        }
        i
    } else {
        pos
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PlainKind {
    NonSpace,
    NoCommaSemi,
}

#[derive(Debug)]
struct SecretValue {
    end: usize,
    redacted: String,
    /// 未加引號的 plain 值（Bearer 判斷豁免時要用）。
    plain: Option<String>,
}

fn parse_secret_value(chars: &[char], pos: usize, plain_kind: PlainKind) -> Option<SecretValue> {
    if let Some((end, opening, closing)) = parse_quoted(chars, pos) {
        return Some(SecretValue {
            end: quoted_tail_end(chars, end),
            redacted: format!("{opening}[REDACTED]{closing}"),
            plain: None,
        });
    }
    // 未閉合引號：遮到行尾。
    let opening_len = if chars.get(pos) == Some(&'\\')
        && matches!(chars.get(pos + 1), Some('"') | Some('\''))
    {
        Some(2)
    } else if matches!(chars.get(pos), Some('"') | Some('\'')) {
        Some(1)
    } else {
        None
    };
    if let Some(open_len) = opening_len {
        let mut i = pos + open_len;
        while i < chars.len() && chars[i] != '\r' && chars[i] != '\n' {
            i += 1;
        }
        return Some(SecretValue {
            end: i,
            redacted: format!("{}[REDACTED]", chars_to_string(&chars[pos..pos + open_len])),
            plain: None,
        });
    }
    let mut i = pos;
    while i < chars.len() {
        let c = chars[i];
        let ok = match plain_kind {
            PlainKind::NonSpace => !is_py_whitespace(c),
            PlainKind::NoCommaSemi => !is_py_whitespace(c) && c != ',' && c != ';',
        };
        if !ok {
            break;
        }
        i += 1;
    }
    if i == pos {
        return None;
    }
    Some(SecretValue {
        end: i,
        redacted: "[REDACTED]".to_string(),
        plain: Some(chars_to_string(&chars[pos..i])),
    })
}

/// `\s*[:=]\s*`。
fn parse_colon_eq(chars: &[char], pos: usize) -> Option<usize> {
    let mut i = pos;
    while i < chars.len() && is_py_whitespace(chars[i]) {
        i += 1;
    }
    if i < chars.len() && (chars[i] == ':' || chars[i] == '=') {
        i += 1;
        while i < chars.len() && is_py_whitespace(chars[i]) {
            i += 1;
        }
        Some(i)
    } else {
        None
    }
}

/// `\\?["']?\s*[:=]\s*`。
fn parse_backslash_quote_colon_eq(chars: &[char], pos: usize) -> Option<usize> {
    let mut i = pos;
    if i < chars.len() && chars[i] == '\\' {
        i += 1;
    }
    if i < chars.len() && (chars[i] == '"' || chars[i] == '\'') {
        i += 1;
    }
    parse_colon_eq(chars, i)
}

fn apply_pass<F>(chars: &[char], try_at: F) -> String
where
    F: Fn(&[char], usize) -> Option<(usize, String)>,
{
    let mut out = String::new();
    let mut pos = 0usize;
    while pos < chars.len() {
        match try_at(chars, pos) {
            Some((end, replacement)) => {
                out.push_str(&replacement);
                pos = end.max(pos + 1);
            }
            None => {
                out.push(chars[pos]);
                pos += 1;
            }
        }
    }
    out
}

// -- private key 區塊 ---------------------------------------------------------

fn find_key_marker(chars: &[char], from: usize, begin: bool) -> Option<(usize, usize)> {
    let prefix: Vec<char> = if begin {
        "-----BEGIN ".chars().collect()
    } else {
        "-----END ".chars().collect()
    };
    let mut i = from;
    while i + prefix.len() <= chars.len() {
        if chars[i..i + prefix.len()] != prefix[..] {
            i += 1;
            continue;
        }
        let mut k = i + prefix.len();
        while k < chars.len() && (('A'..='Z').contains(&chars[k]) || chars[k] == ' ') {
            if chars[k..].starts_with(&['P', 'R', 'I', 'V', 'A', 'T', 'E', ' ', 'K', 'E', 'Y', '-', '-', '-', '-', '-'][..]) {
                return Some((i, k + 16));
            }
            k += 1;
        }
        i += 1;
    }
    None
}

fn redact_private_key_blocks(chars: &[char]) -> String {
    let mut out = String::new();
    let mut pos = 0usize;
    loop {
        let Some((begin_start, begin_end)) = find_key_marker(chars, pos, true) else {
            out.push_str(&chars_to_string(&chars[pos..]));
            return out;
        };
        out.push_str(&chars_to_string(&chars[pos..begin_start]));
        match find_key_marker(chars, begin_end, false) {
            Some((_, end_end)) => {
                out.push_str("[REDACTED PRIVATE KEY]");
                pos = end_end;
            }
            None => {
                out.push_str("[REDACTED PRIVATE KEY]");
                return out;
            }
        }
    }
}

// -- CLI 旗標 ------------------------------------------------------------------

fn flag_prefix_max(chars: &[char], pos: usize) -> usize {
    let mut n = 0usize;
    while n < 64 && pos + n < chars.len() && is_flag_char(chars[pos + n]) {
        n += 1;
    }
    n
}

fn try_cli_assign(chars: &[char], pos: usize) -> Option<(usize, String)> {
    if chars[pos] != '-' {
        return None;
    }
    let head = if pos + 1 < chars.len() && chars[pos + 1] == '-' { 2 } else { 1 };
    let max_prefix = flag_prefix_max(chars, pos + head);
    for prefix_len in (0..=max_prefix).rev() {
        let core_pos = pos + head + prefix_len;
        for core_end in core_ends(chars, core_pos) {
            if let Some(after_sep) = parse_colon_eq(chars, core_end) {
                if let Some(value) = parse_secret_value(chars, after_sep, PlainKind::NonSpace) {
                    return Some((
                        value.end,
                        format!("{}={}", chars_to_string(&chars[pos..core_end]), value.redacted),
                    ));
                }
            }
        }
    }
    None
}

fn try_cli_space(chars: &[char], pos: usize) -> Option<(usize, String)> {
    if chars[pos] != '-' {
        return None;
    }
    let head = if pos + 1 < chars.len() && chars[pos + 1] == '-' { 2 } else { 1 };
    let max_prefix = flag_prefix_max(chars, pos + head);
    for prefix_len in (0..=max_prefix).rev() {
        let core_pos = pos + head + prefix_len;
        for core_end in core_ends(chars, core_pos) {
            if core_end < chars.len() && is_py_whitespace(chars[core_end]) {
                let mut v = core_end;
                while v < chars.len() && is_py_whitespace(chars[v]) {
                    v += 1;
                }
                if let Some(value) = parse_secret_value(chars, v, PlainKind::NonSpace) {
                    return Some((
                        value.end,
                        format!("{} {}", chars_to_string(&chars[pos..core_end]), value.redacted),
                    ));
                }
            }
        }
    }
    None
}

// -- URI -----------------------------------------------------------------------

fn try_uri_credentials(chars: &[char], pos: usize) -> Option<(usize, String)> {
    if !fold_ci(chars[pos]).is_ascii_alphabetic() {
        return None;
    }
    let mut i = pos + 1;
    let mut count = 0usize;
    while i < chars.len()
        && count < 31
        && (fold_ci(chars[i]).is_ascii_alphanumeric() || matches!(chars[i], '+' | '.' | '-'))
    {
        i += 1;
        count += 1;
    }
    if chars.get(i) != Some(&':') || chars.get(i + 1) != Some(&'/') || chars.get(i + 2) != Some(&'/') {
        return None;
    }
    let mut u = i + 3;
    while u < chars.len()
        && !is_py_whitespace(chars[u])
        && !matches!(chars[u], '/' | '@' | ':')
    {
        u += 1;
    }
    if chars.get(u) != Some(&':') {
        return None;
    }
    let mut v = u + 1;
    while v < chars.len() && !is_py_whitespace(chars[v]) && !matches!(chars[v], '/' | '@') {
        v += 1;
    }
    if v == u + 1 || chars.get(v) != Some(&'@') {
        return None;
    }
    Some((v + 1, format!("{}[REDACTED]@", chars_to_string(&chars[pos..i + 3]))))
}

// -- Authorization --------------------------------------------------------------

fn authorization_rest_end(chars: &[char], pos: usize) -> usize {
    let mut i = pos;
    while i < chars.len() {
        let c = chars[i];
        if c == '\r' || c == '\n' {
            break;
        }
        if c == '"' || c == '\'' {
            if i + 1 < chars.len() && !is_py_whitespace(chars[i + 1]) {
                i += 1;
                continue;
            }
            break;
        }
        i += 1;
    }
    i
}

fn try_authorization(chars: &[char], pos: usize) -> Option<(usize, String)> {
    let name_end = match_literal_ci(chars, pos, "proxy-authorization")
        .or_else(|| match_literal_ci(chars, pos, "authorization"))?;
    let mut q = name_end;
    if q < chars.len() && chars[q] == '\\' {
        q += 1;
    }
    if q < chars.len() && (chars[q] == '"' || chars[q] == '\'') {
        q += 1;
    }
    // 先找到 [: =]（前面的 \s* 只有一個可行位置）；之後的 \s* 要由
    // 貪婪往回退：rest 可吃空白，值只有空白時（如 "Authorization: "）
    // 也算配到，group1 隨之縮短。
    let mut colon = q;
    while colon < chars.len() && is_py_whitespace(chars[colon]) {
        colon += 1;
    }
    if colon >= chars.len() || !(chars[colon] == ':' || chars[colon] == '=') {
        return None;
    }
    let ws_end = skip_py_whitespace(chars, colon + 1);
    for value_start in (colon + 1..=ws_end).rev() {
        let group1 = chars_to_string(&chars[pos..value_start]);
        if let Some((end, opening, closing)) = parse_quoted(chars, value_start) {
            return Some((
                quoted_tail_end(chars, end),
                format!("{group1}{opening}[REDACTED]{closing}"),
            ));
        }
        let end = authorization_rest_end(chars, value_start);
        if end > value_start {
            return Some((end, format!("{group1}[REDACTED]")));
        }
    }
    None
}

// -- Bearer / Basic ---------------------------------------------------------------

fn try_bearer(chars: &[char], pos: usize) -> Option<(usize, String)> {
    let kw_end = match_literal_ci(chars, pos, "bearer")
        .or_else(|| match_literal_ci(chars, pos, "basic"))?;
    if pos > 0 && is_word_char(chars[pos - 1]) {
        return None;
    }
    if kw_end >= chars.len() || !is_py_whitespace(chars[kw_end]) {
        return None;
    }
    let mut v = kw_end;
    while v < chars.len() && is_py_whitespace(chars[v]) {
        v += 1;
    }
    let group1 = chars_to_string(&chars[pos..v]);
    let value = parse_secret_value(chars, v, PlainKind::NoCommaSemi)?;
    if let Some(plain) = value.plain {
        let core: String = plain
            .chars()
            .rev()
            .skip_while(|c| matches!(c, '.' | '!' | '?' | ':' | ')'))
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .collect();
        let mut prefix_end = pos;
        while prefix_end > 0 && matches!(chars[prefix_end - 1], ' ' | '\t' | '"' | '\'' | '\\') {
            prefix_end -= 1;
        }
        let prefix_last = if prefix_end > 0 { Some(chars[prefix_end - 1]) } else { None };
        let whole: String = chars_to_string(&chars[pos..value.end])
            .chars()
            .rev()
            .skip_while(|c| matches!(c, '.' | '!' | '?' | ':' | ')'))
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .collect();
        if !core.is_empty()
            && prefix_last != Some('=')
            && prefix_last != Some(':')
            && whole.chars().count() < 16
            && core.is_ascii()
            && core.chars().all(|c| c.is_ascii_alphabetic())
        {
            return Some((value.end, chars_to_string(&chars[pos..value.end])));
        }
    }
    Some((value.end, format!("{group1}{}", value.redacted)))
}

// -- 環境變數 ----------------------------------------------------------------------

fn try_env_secret(chars: &[char], pos: usize) -> Option<(usize, String)> {
    let mut max_prefix = 0usize;
    while max_prefix < 32
        && pos + max_prefix < chars.len()
        && is_flag_char(chars[pos + max_prefix])
    {
        max_prefix += 1;
    }
    // 只在可能成為核心字詞開頭的位置試 core_ends：長串普通文字
    // （如 "x" * 200_000）每位都掃 32 個前綴位置仍要保持線性。
    let candidates: Vec<usize> = (0..=max_prefix)
        .filter(|prefix_len| {
            matches!(
                chars.get(pos + *prefix_len).map(|c| fold_ci(*c)),
                Some('p' | 'a' | 's' | 't')
            )
        })
        .collect();
    for prefix_len in candidates {
        let core_pos = pos + prefix_len;
        for core_end in core_ends(chars, core_pos) {
            let mut max_suffix = 0usize;
            while max_suffix < 32
                && core_end + max_suffix < chars.len()
                && is_flag_char(chars[core_end + max_suffix])
            {
                max_suffix += 1;
            }
            for suffix_len in 0..=max_suffix {
                let sep_pos = core_end + suffix_len;
                if let Some(after_sep) = parse_backslash_quote_colon_eq(chars, sep_pos) {
                    if let Some(value) =
                        parse_secret_value(chars, after_sep, PlainKind::NoCommaSemi)
                    {
                        return Some((
                            value.end,
                            format!("{}{}", chars_to_string(&chars[pos..after_sep]), value.redacted),
                        ));
                    }
                }
            }
        }
    }
    None
}

fn redact_sensitive_text_inner(value: &str) -> String {
    let chars: Vec<char> = value.chars().collect();
    let stage = redact_private_key_blocks(&chars);
    let chars: Vec<char> = stage.chars().collect();
    let stage = apply_pass(&chars, try_cli_assign);
    let chars: Vec<char> = stage.chars().collect();
    let stage = apply_pass(&chars, try_cli_space);
    let chars: Vec<char> = stage.chars().collect();
    let stage = apply_pass(&chars, try_uri_credentials);
    let chars: Vec<char> = stage.chars().collect();
    let stage = apply_pass(&chars, try_authorization);
    let chars: Vec<char> = stage.chars().collect();
    let stage = apply_pass(&chars, try_bearer);
    let chars: Vec<char> = stage.chars().collect();
    apply_pass(&chars, try_env_secret)
}

/// 遮蔽期間放開 GIL：256 KB 的輸出要十幾毫秒，其他請求不必等它。
///
/// 輸入可能含孤立代理字元（journalctl 的 JSON 跳脫還原而來），UTF-8 表示
/// 不了，以 U+FFFD 代替而不是丟例外。
#[pyfunction]
fn redact_sensitive_text(py: Python<'_>, value: &Bound<'_, PyString>) -> PyResult<String> {
    let text = value.to_string_lossy();
    let text: &str = &text;
    py.detach(|| crate::guard(|| Ok(redact_sensitive_text_inner(text))))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(redact_sensitive_text, m)?)?;
    Ok(())
}
