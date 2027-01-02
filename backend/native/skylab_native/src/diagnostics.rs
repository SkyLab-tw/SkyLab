//! 診斷遮蔽與 parser：`systemctl list-units`、`ps -eo`、`journalctl -o json`
//! 的解析，以及敏感資訊遮蔽。
//!
//! 行為與 Python 參考版（`backend/tests/native/reference_diagnostics.py`）一致：
//! 遮蔽規則依 private key → CLI `=` → CLI 空白 → URI → Authorization →
//! Bearer/Basic → 環境變數的順序逐層套用，每層都是左起不重疊掃描；
//! 引號字串認跳脫字元、配不到收尾時退回遮到行尾、引號後緊接的同值內容
//! 一併遮蔽。所有掃描都只往前推進，不回溯重掃整段輸入。

use pyo3::prelude::*;
use pyo3::types::PyDict;
use regex::Regex;
use std::sync::OnceLock;

const MAX_ARGS_CHARS: usize = 200;
const MAX_MESSAGE_CHARS: usize = 300;
const DEFAULT_SERVICE_MAX_ROWS: i64 = 2000;
const DEFAULT_PROCESS_LIMIT: i64 = 10;
const DEFAULT_JOURNAL_LIMIT: i64 = 100;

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

fn trim_py(s: &str) -> &str {
    s.trim_matches(is_py_whitespace)
}

fn split_py_lines(s: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0usize;
    let mut chars = s.char_indices().peekable();
    while let Some((idx, c)) = chars.next() {
        match c {
            '\n' => {
                lines.push(&s[start..idx]);
                start = idx + c.len_utf8();
            }
            '\r' => {
                if let Some(&(_, '\n')) = chars.peek() {
                    chars.next();
                }
                lines.push(&s[start..idx]);
                start = idx + c.len_utf8() + if s[idx..].chars().nth(1) == Some('\n') { 1 } else { 0 };
            }
            '\u{b}' | '\u{c}' | '\u{1c}' | '\u{1d}' | '\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}' => {
                lines.push(&s[start..idx]);
                start = idx + c.len_utf8();
            }
            _ => {}
        }
    }
    if start < s.len() {
        lines.push(&s[start..]);
    } else if start == 0 && s.is_empty() {
        // splitlines("") == []
    }
    lines
}

/// 以 Python `split(None, maxsplit)` 的語意切欄：空白為任意 Python
/// whitespace 的連續段，末欄保留其餘文字（含內部空白）。
fn split_fields(s: &str, maxsplit: usize) -> Vec<&str> {
    let mut fields = Vec::new();
    let mut rest = s;
    loop {
        rest = rest.trim_start_matches(is_py_whitespace);
        if rest.is_empty() {
            break;
        }
        if fields.len() == maxsplit {
            fields.push(rest);
            break;
        }
        match rest.find(is_py_whitespace) {
            Some(end) => {
                fields.push(&rest[..end]);
                rest = &rest[end..];
            }
            None => {
                fields.push(rest);
                break;
            }
        }
    }
    fields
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

fn truncate_chars(value: &str, limit: usize) -> String {
    if value.chars().count() <= limit {
        return value.to_string();
    }
    let keep = limit.saturating_sub(1);
    let mut out: String = value.chars().take(keep).collect();
    out.push('…');
    out
}

fn redact_and_truncate(value: &str, limit: usize) -> String {
    let window_limit = limit.saturating_mul(16);
    let window: String = if value.chars().count() > window_limit {
        value.chars().take(window_limit).collect()
    } else {
        value.to_string()
    };
    truncate_chars(&redact_sensitive_text_inner(&window), limit)
}

#[pyfunction]
fn redact_sensitive_text(value: &str) -> String {
    redact_sensitive_text_inner(value)
}

// ---------------------------------------------------------------------------
// parse_service_units
// ---------------------------------------------------------------------------

#[pyfunction(signature = (output, *, max_rows = DEFAULT_SERVICE_MAX_ROWS))]
fn parse_service_units<'py>(
    py: Python<'py>,
    output: &str,
    max_rows: i64,
) -> PyResult<Bound<'py, PyDict>> {
    let mut total: i64 = 0;
    let mut skipped: i64 = 0;
    let mut hit_cap = false;
    let mut active_counts: Vec<(String, i64)> = Vec::new();
    let mut sub_counts: Vec<(String, i64)> = Vec::new();
    for line in split_py_lines(output) {
        let line = trim_py(line);
        if line.is_empty() {
            continue;
        }
        let fields = split_fields(line, 4);
        if fields.len() < 4 {
            skipped += 1;
            continue;
        }
        if !fields[0].ends_with(".service") {
            skipped += 1;
            continue;
        }
        if total >= max_rows {
            hit_cap = true;
            break;
        }
        total += 1;
        for (counts, key) in [(&mut active_counts, fields[2]), (&mut sub_counts, fields[3])] {
            match counts.iter_mut().find(|(name, _)| name == key) {
                Some((_, count)) => *count += 1,
                None => counts.push((key.to_string(), 1)),
            }
        }
    }
    let dict = PyDict::new(py);
    dict.set_item("total", total)?;
    dict.set_item("by_active_state", counts_to_dict(py, &active_counts)?)?;
    dict.set_item("by_sub_state", counts_to_dict(py, &sub_counts)?)?;
    dict.set_item("skipped_rows", skipped)?;
    dict.set_item("hit_row_cap", hit_cap)?;
    Ok(dict)
}

fn counts_to_dict<'py>(py: Python<'py>, counts: &[(String, i64)]) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    for (name, count) in counts {
        dict.set_item(name, *count)?;
    }
    Ok(dict)
}

// ---------------------------------------------------------------------------
// parse_process_list
// ---------------------------------------------------------------------------

fn parse_ps_number(chars: &[char], pos: usize) -> Option<(usize, f64)> {
    if pos >= chars.len() {
        return None;
    }
    if chars[pos].is_ascii_digit() {
        let mut i = pos;
        while i < chars.len() && chars[i].is_ascii_digit() {
            i += 1;
        }
        if i < chars.len() && chars[i] == '.' {
            i += 1;
            while i < chars.len() && chars[i].is_ascii_digit() {
                i += 1;
            }
        }
        let token: String = chars_to_string(&chars[pos..i]);
        token.parse::<f64>().ok().map(|v| (i, v))
    } else if chars[pos] == '.' && pos + 1 < chars.len() && chars[pos + 1].is_ascii_digit() {
        let mut i = pos + 1;
        while i < chars.len() && chars[i].is_ascii_digit() {
            i += 1;
        }
        let token: String = chars_to_string(&chars[pos..i]);
        token.parse::<f64>().ok().map(|v| (i, v))
    } else {
        None
    }
}

fn skip_py_whitespace(chars: &[char], mut i: usize) -> usize {
    while i < chars.len() && is_py_whitespace(chars[i]) {
        i += 1;
    }
    i
}

struct ParsedProcess {
    pid: i64,
    user: String,
    comm: String,
    cpu_pct: f64,
    mem_pct: f64,
    uptime_seconds: i64,
    args: String,
}

fn parse_process_line(line: &str) -> Option<ParsedProcess> {
    let chars: Vec<char> = line.chars().collect();
    let mut i = skip_py_whitespace(&chars, 0);
    let pid_start = i;
    while i < chars.len() && chars[i].is_ascii_digit() {
        i += 1;
    }
    if i == pid_start || i >= chars.len() || !is_py_whitespace(chars[i]) {
        return None;
    }
    let pid: i64 = chars_to_string(&chars[pid_start..i]).parse().ok()?;
    i = skip_py_whitespace(&chars, i);
    let user_start = i;
    while i < chars.len() && !is_py_whitespace(chars[i]) {
        i += 1;
    }
    if i == user_start || i >= chars.len() || !is_py_whitespace(chars[i]) {
        return None;
    }
    let user = chars_to_string(&chars[user_start..i]);
    let comm_start = skip_py_whitespace(&chars, i);
    if comm_start >= chars.len() {
        return None;
    }
    // comm 非貪婪：取最早能接上「三個數字欄位 + 尾巴」的位置。
    let mut comm_end = comm_start + 1;
    while comm_end < chars.len() {
        if !is_py_whitespace(chars[comm_end]) {
            comm_end += 1;
            continue;
        }
        let cpu_start = skip_py_whitespace(&chars, comm_end);
        if let Some((after_cpu, cpu_pct)) = parse_ps_number(&chars, cpu_start) {
            if after_cpu < chars.len() && is_py_whitespace(chars[after_cpu]) {
                let mem_start = skip_py_whitespace(&chars, after_cpu);
                if let Some((after_mem, mem_pct)) = parse_ps_number(&chars, mem_start) {
                    if after_mem < chars.len() && is_py_whitespace(chars[after_mem]) {
                        let etimes_start = skip_py_whitespace(&chars, after_mem);
                        let mut j = etimes_start;
                        while j < chars.len() && chars[j].is_ascii_digit() {
                            j += 1;
                        }
                        if j > etimes_start {
                            let uptime_seconds: i64 =
                                chars_to_string(&chars[etimes_start..j]).parse().ok()?;
                            let args = if j >= chars.len() {
                                String::new()
                            } else if is_py_whitespace(chars[j]) {
                                let arg_start = skip_py_whitespace(&chars, j);
                                chars_to_string(&chars[arg_start..])
                            } else {
                                return None;
                            };
                            return Some(ParsedProcess {
                                pid,
                                user,
                                comm: chars_to_string(&chars[comm_start..comm_end]),
                                cpu_pct,
                                mem_pct,
                                uptime_seconds,
                                args,
                            });
                        }
                    }
                }
            }
        }
        comm_end += 1;
    }
    None
}

#[pyfunction(signature = (output, *, limit = DEFAULT_PROCESS_LIMIT))]
fn parse_process_list<'py>(
    py: Python<'py>,
    output: &str,
    limit: i64,
) -> PyResult<Bound<'py, PyDict>> {
    let mut entries: Vec<Bound<'py, PyDict>> = Vec::new();
    let mut skipped: i64 = 0;
    let mut hit_cap = false;
    for raw_line in split_py_lines(output) {
        let line = raw_line.trim_end_matches(is_py_whitespace);
        if line.is_empty() {
            continue;
        }
        if entries.len() as i64 >= limit {
            hit_cap = true;
            break;
        }
        match parse_process_line(line) {
            Some(parsed) => {
                let entry = PyDict::new(py);
                entry.set_item("pid", parsed.pid)?;
                entry.set_item("user", parsed.user)?;
                entry.set_item("comm", parsed.comm)?;
                entry.set_item("cpu_pct", parsed.cpu_pct)?;
                entry.set_item("mem_pct", parsed.mem_pct)?;
                entry.set_item("uptime_seconds", parsed.uptime_seconds)?;
                entry.set_item("args", redact_and_truncate(&parsed.args, MAX_ARGS_CHARS))?;
                entries.push(entry);
            }
            None => skipped += 1,
        }
    }
    let dict = PyDict::new(py);
    dict.set_item("entries", entries)?;
    dict.set_item("skipped_rows", skipped)?;
    dict.set_item("hit_row_cap", hit_cap)?;
    Ok(dict)
}

// ---------------------------------------------------------------------------
// journalctl -o json
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
enum JsonValue {
    Null,
    Bool(bool),
    Int(i128),
    Float(f64),
    Str(String),
    Array(Vec<JsonValue>),
    Object(Vec<(String, JsonValue)>),
}

impl JsonValue {
    fn get(&self, key: &str) -> Option<&JsonValue> {
        match self {
            JsonValue::Object(entries) => entries
                .iter()
                .rev()
                .find(|(name, _)| name == key)
                .map(|(_, value)| value),
            _ => None,
        }
    }
    fn is_truthy(&self) -> bool {
        match self {
            JsonValue::Null => false,
            JsonValue::Bool(v) => *v,
            JsonValue::Int(v) => *v != 0,
            JsonValue::Float(v) => *v != 0.0,
            JsonValue::Str(v) => !v.is_empty(),
            JsonValue::Array(v) => !v.is_empty(),
            JsonValue::Object(v) => !v.is_empty(),
        }
    }
}

struct JsonParser {
    chars: Vec<char>,
    pos: usize,
}

impl JsonParser {
    fn skip_ws(&mut self) {
        while self.pos < self.chars.len() && matches!(self.chars[self.pos], ' ' | '\t' | '\n' | '\r') {
            self.pos += 1;
        }
    }
    fn parse_value(&mut self) -> Option<JsonValue> {
        self.skip_ws();
        match self.chars.get(self.pos)? {
            'n' => self.parse_literal("null", JsonValue::Null),
            't' => self.parse_literal("true", JsonValue::Bool(true)),
            'f' => self.parse_literal("false", JsonValue::Bool(false)),
            'N' => self.parse_literal("NaN", JsonValue::Float(f64::NAN)),
            'I' => self.parse_literal("Infinity", JsonValue::Float(f64::INFINITY)),
            '-' => {
                if self.chars.get(self.pos + 1) == Some(&'I') {
                    self.parse_literal("-Infinity", JsonValue::Float(f64::NEG_INFINITY))
                } else {
                    self.parse_number()
                }
            }
            '"' => self.parse_string().map(JsonValue::Str),
            '[' => self.parse_array(),
            '{' => self.parse_object(),
            c if *c == '-' || c.is_ascii_digit() => self.parse_number(),
            _ => None,
        }
    }
    fn parse_literal(&mut self, literal: &str, value: JsonValue) -> Option<JsonValue> {
        for expected in literal.chars() {
            if self.chars.get(self.pos) != Some(&expected) {
                return None;
            }
            self.pos += 1;
        }
        Some(value)
    }
    fn parse_number(&mut self) -> Option<JsonValue> {
        let start = self.pos;
        if self.chars.get(self.pos) == Some(&'-') {
            self.pos += 1;
        }
        match self.chars.get(self.pos)? {
            '0' => self.pos += 1,
            '1'..='9' => {
                while matches!(self.chars.get(self.pos), Some(c) if c.is_ascii_digit()) {
                    self.pos += 1;
                }
            }
            _ => return None,
        }
        let mut is_float = false;
        if self.chars.get(self.pos) == Some(&'.') {
            is_float = true;
            self.pos += 1;
            if !matches!(self.chars.get(self.pos), Some(c) if c.is_ascii_digit()) {
                return None;
            }
            while matches!(self.chars.get(self.pos), Some(c) if c.is_ascii_digit()) {
                self.pos += 1;
            }
        }
        if matches!(self.chars.get(self.pos), Some('e') | Some('E')) {
            is_float = true;
            self.pos += 1;
            if matches!(self.chars.get(self.pos), Some('+') | Some('-')) {
                self.pos += 1;
            }
            if !matches!(self.chars.get(self.pos), Some(c) if c.is_ascii_digit()) {
                return None;
            }
            while matches!(self.chars.get(self.pos), Some(c) if c.is_ascii_digit()) {
                self.pos += 1;
            }
        }
        let token: String = self.chars[start..self.pos].iter().collect();
        if is_float {
            token.parse::<f64>().ok().map(JsonValue::Float)
        } else {
            token.parse::<i128>().ok().map(JsonValue::Int)
        }
    }
    fn parse_hex4(&mut self) -> Option<u32> {
        let mut value: u32 = 0;
        for _ in 0..4 {
            let digit = self.chars.get(self.pos)?.to_digit(16)?;
            value = value * 16 + digit;
            self.pos += 1;
        }
        Some(value)
    }
    fn parse_string(&mut self) -> Option<String> {
        if self.chars.get(self.pos) != Some(&'"') {
            return None;
        }
        self.pos += 1;
        let mut out = String::new();
        loop {
            let c = *self.chars.get(self.pos)?;
            self.pos += 1;
            match c {
                '"' => return Some(out),
                '\\' => {
                    let esc = *self.chars.get(self.pos)?;
                    self.pos += 1;
                    match esc {
                        '"' => out.push('"'),
                        '\\' => out.push('\\'),
                        '/' => out.push('/'),
                        'b' => out.push('\u{8}'),
                        'f' => out.push('\u{c}'),
                        'n' => out.push('\n'),
                        'r' => out.push('\r'),
                        't' => out.push('\t'),
                        'u' => {
                            let first = self.parse_hex4()?;
                            if (0xD800..=0xDBFF).contains(&first)
                                && self.chars.get(self.pos) == Some(&'\\')
                                && self.chars.get(self.pos + 1) == Some(&'u')
                            {
                                let saved = self.pos;
                                self.pos += 2;
                                if let Some(second) = self.parse_hex4() {
                                    if (0xDC00..=0xDFFF).contains(&second) {
                                        let code = 0x10000
                                            + ((first - 0xD800) << 10)
                                            + (second - 0xDC00);
                                        out.push(char::from_u32(code).unwrap_or('\u{fffd}'));
                                    } else {
                                        self.pos = saved;
                                        out.push('\u{fffd}');
                                    }
                                } else {
                                    self.pos = saved;
                                    out.push('\u{fffd}');
                                }
                            } else if (0xD800..=0xDFFF).contains(&first) {
                                out.push('\u{fffd}');
                            } else {
                                out.push(char::from_u32(first).unwrap_or('\u{fffd}'));
                            }
                        }
                        _ => return None,
                    }
                }
                c if (c as u32) < 0x20 => return None,
                c => out.push(c),
            }
        }
    }
    fn parse_array(&mut self) -> Option<JsonValue> {
        self.pos += 1;
        let mut items = Vec::new();
        self.skip_ws();
        if self.chars.get(self.pos) == Some(&']') {
            self.pos += 1;
            return Some(JsonValue::Array(items));
        }
        loop {
            items.push(self.parse_value()?);
            self.skip_ws();
            match self.chars.get(self.pos)? {
                ',' => self.pos += 1,
                ']' => {
                    self.pos += 1;
                    return Some(JsonValue::Array(items));
                }
                _ => return None,
            }
        }
    }
    fn parse_object(&mut self) -> Option<JsonValue> {
        self.pos += 1;
        let mut entries: Vec<(String, JsonValue)> = Vec::new();
        self.skip_ws();
        if self.chars.get(self.pos) == Some(&'}') {
            self.pos += 1;
            return Some(JsonValue::Object(entries));
        }
        loop {
            self.skip_ws();
            let key = self.parse_string()?;
            self.skip_ws();
            if self.chars.get(self.pos) != Some(&':') {
                return None;
            }
            self.pos += 1;
            let value = self.parse_value()?;
            if let Some(existing) = entries.iter_mut().find(|(name, _)| *name == key) {
                existing.1 = value;
            } else {
                entries.push((key, value));
            }
            self.skip_ws();
            match self.chars.get(self.pos)? {
                ',' => self.pos += 1,
                '}' => {
                    self.pos += 1;
                    return Some(JsonValue::Object(entries));
                }
                _ => return None,
            }
        }
    }
}

fn parse_json_line(line: &str) -> Option<JsonValue> {
    let mut parser = JsonParser {
        chars: line.chars().collect(),
        pos: 0,
    };
    let value = parser.parse_value()?;
    parser.skip_ws();
    if parser.pos == parser.chars.len() {
        Some(value)
    } else {
        None
    }
}

fn python_repr_float(value: f64) -> String {
    if value.is_nan() {
        return "nan".to_string();
    }
    if value.is_infinite() {
        return if value > 0.0 { "inf".to_string() } else { "-inf".to_string() };
    }
    let text = format!("{value}");
    if text.contains('.') || text.contains('e') || text.contains('E') {
        text
    } else {
        format!("{text}.0")
    }
}

fn python_repr_string(value: &str) -> String {
    let mut out = String::from("'");
    for c in value.chars() {
        match c {
            '\'' => out.push_str("\\'"),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 || (c as u32) == 0x7f => {
                out.push_str(&format!("\\x{:02x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('\'');
    out
}

fn python_str(value: &JsonValue) -> String {
    match value {
        JsonValue::Null => "None".to_string(),
        JsonValue::Bool(v) => if *v { "True" } else { "False" }.to_string(),
        JsonValue::Int(v) => v.to_string(),
        JsonValue::Float(v) => python_repr_float(*v),
        JsonValue::Str(v) => v.clone(),
        JsonValue::Array(items) => format!(
            "[{}]",
            items
                .iter()
                .map(python_repr)
                .collect::<Vec<_>>()
                .join(", ")
        ),
        JsonValue::Object(entries) => format!(
            "{{{}}}",
            entries
                .iter()
                .map(|(key, value)| format!("{}: {}", python_repr_string(key), python_repr(value)))
                .collect::<Vec<_>>()
                .join(", ")
        ),
    }
}

fn python_repr(value: &JsonValue) -> String {
    match value {
        JsonValue::Str(v) => python_repr_string(v),
        _ => python_str(value),
    }
}

fn parse_python_int(text: &str) -> Option<i128> {
    let text = trim_py(text);
    let bytes: Vec<char> = text.chars().collect();
    if bytes.is_empty() {
        return None;
    }
    let mut i = 0usize;
    let mut negative = false;
    if bytes[0] == '+' || bytes[0] == '-' {
        negative = bytes[0] == '-';
        i = 1;
    }
    if i >= bytes.len() {
        return None;
    }
    let mut value: i128 = 0;
    let mut previous_digit = false;
    for c in &bytes[i..] {
        if *c == '_' {
            if !previous_digit {
                return None;
            }
            previous_digit = false;
            continue;
        }
        if !c.is_ascii_digit() {
            return None;
        }
        value = value.checked_mul(10)?.checked_add((*c as i128) - ('0' as i128))?;
        previous_digit = true;
    }
    if !previous_digit {
        return None;
    }
    Some(if negative { -value } else { value })
}

fn days_to_civil(days: i64) -> (i64, u32, u32) {
    // Howard Hinnant 的 civil-from-days（以 1970-01-01 為 0）。
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if month <= 2 { y + 1 } else { y }, month, day)
}

fn journal_timestamp(record: &JsonValue) -> Option<String> {
    let raw = record.get("__REALTIME_TIMESTAMP")?;
    if matches!(raw, JsonValue::Null) {
        return None;
    }
    let micros = parse_python_int(&python_str(raw))?;
    let seconds = micros.div_euclid(1_000_000);
    if !(-62_135_596_800..=253_402_300_799).contains(&seconds) {
        return None;
    }
    let days = i64::try_from(seconds.div_euclid(86_400)).ok()?;
    let secs_of_day = seconds.rem_euclid(86_400);
    let (year, month, day) = days_to_civil(days);
    Some(format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        secs_of_day / 3600,
        (secs_of_day % 3600) / 60,
        secs_of_day % 60
    ))
}

fn journal_priority(record: &JsonValue) -> Option<i64> {
    let raw = record.get("PRIORITY")?;
    if !raw.is_truthy() {
        return None;
    }
    let value = parse_python_int(&python_str(raw))?;
    i64::try_from(value).ok()
}

fn journal_unit(record: &JsonValue) -> String {
    for key in ["UNIT", "USER_UNIT", "_SYSTEMD_UNIT", "SYSLOG_IDENTIFIER", "_COMM"] {
        if let Some(value) = record.get(key) {
            if value.is_truthy() {
                let owned = python_str(value);
                let text = trim_py(&owned);
                if !text.is_empty() {
                    return text.to_string();
                }
            }
        }
    }
    String::new()
}

fn strip_ansi_and_controls(value: &str) -> String {
    let chars: Vec<char> = value.chars().collect();
    let mut out: Vec<char> = Vec::new();
    let mut i = 0usize;
    while i < chars.len() {
        if chars[i] == '\u{1b}' && i + 1 < chars.len() {
            match chars[i + 1] {
                '[' => {
                    let mut j = i + 2;
                    while j < chars.len() && ('\u{30}'..='\u{3f}').contains(&chars[j]) {
                        j += 1;
                    }
                    while j < chars.len() && ('\u{20}'..='\u{2f}').contains(&chars[j]) {
                        j += 1;
                    }
                    if j < chars.len() && ('\u{40}'..='\u{7e}').contains(&chars[j]) {
                        i = j + 1;
                        continue;
                    }
                }
                ']' => {
                    let mut j = i + 2;
                    let mut end = None;
                    while j < chars.len() && chars[j] != '\u{7}' && chars[j] != '\u{1b}' {
                        j += 1;
                    }
                    if j < chars.len() && chars[j] == '\u{7}' {
                        end = Some(j + 1);
                    } else if j + 1 < chars.len() && chars[j] == '\u{1b}' && chars[j + 1] == '\\' {
                        end = Some(j + 2);
                    }
                    if let Some(next) = end {
                        i = next;
                        continue;
                    }
                }
                c if ('\u{40}'..='\u{5a}').contains(&c) || ('\u{5c}'..='\u{5f}').contains(&c) => {
                    i += 2;
                    continue;
                }
                _ => {}
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    out.into_iter()
        .filter(|c| {
            !matches!(*c, '\u{0}'..='\u{8}' | '\u{b}' | '\u{c}' | '\u{e}'..='\u{1f}' | '\u{7f}')
        })
        .collect()
}

/// MESSAGE 還原結果：`None` 代表該列應略過（位元組陣列格式異常）。
enum JournalMessage {
    Text(String),
    /// MESSAGE 為 null，且未傳入 `message_too_long`：以 Python `None` 標記。
    TooLongSentinel,
    Invalid,
}

fn journal_message(record: &JsonValue, message_too_long: Option<&str>) -> JournalMessage {
    let Some(raw) = record.get("MESSAGE") else {
        return JournalMessage::Text(String::new());
    };
    match raw {
        JsonValue::Null => match message_too_long {
            Some(text) => JournalMessage::Text(text.to_string()),
            None => JournalMessage::TooLongSentinel,
        },
        JsonValue::Array(items) => {
            let mut bytes: Vec<u8> = Vec::new();
            for item in items {
                match item {
                    JsonValue::Bool(v) => bytes.push(if *v { 1 } else { 0 }),
                    JsonValue::Int(v) if (0..=255).contains(v) => bytes.push(*v as u8),
                    _ => return JournalMessage::Invalid,
                }
            }
            JournalMessage::Text(strip_ansi_and_controls(&String::from_utf8_lossy(&bytes)))
        }
        JsonValue::Str(v) => JournalMessage::Text(strip_ansi_and_controls(v)),
        _ => JournalMessage::Text(python_str(raw)),
    }
}

#[pyfunction(signature = (output, *, limit = DEFAULT_JOURNAL_LIMIT, message_too_long = None))]
fn parse_journal_entries<'py>(
    py: Python<'py>,
    output: &str,
    limit: i64,
    message_too_long: Option<String>,
) -> PyResult<Bound<'py, PyDict>> {
    let mut entries: Vec<Bound<'py, PyDict>> = Vec::new();
    let mut skipped: i64 = 0;
    let mut hit_cap = false;
    for raw_line in split_py_lines(output) {
        let line = trim_py(raw_line);
        if line.is_empty() {
            continue;
        }
        if entries.len() as i64 >= limit {
            hit_cap = true;
            break;
        }
        let Some(record) = parse_json_line(line) else {
            skipped += 1;
            continue;
        };
        if !matches!(record, JsonValue::Object(_)) {
            skipped += 1;
            continue;
        }
        let message = match journal_message(&record, message_too_long.as_deref()) {
            JournalMessage::Text(text) => {
                Some(redact_and_truncate(&text, MAX_MESSAGE_CHARS))
            }
            JournalMessage::TooLongSentinel => None,
            JournalMessage::Invalid => {
                skipped += 1;
                continue;
            }
        };
        let entry = PyDict::new(py);
        match journal_timestamp(&record) {
            Some(text) => entry.set_item("timestamp", text)?,
            None => entry.set_item("timestamp", py.None())?,
        }
        entry.set_item("unit", journal_unit(&record))?;
        match journal_priority(&record) {
            Some(value) => entry.set_item("priority", value)?,
            None => entry.set_item("priority", py.None())?,
        }
        match message {
            Some(text) => entry.set_item("message", text)?,
            None => entry.set_item("message", py.None())?,
        }
        entries.push(entry);
    }
    let dict = PyDict::new(py);
    dict.set_item("entries", entries)?;
    dict.set_item("skipped_rows", skipped)?;
    dict.set_item("hit_row_cap", hit_cap)?;
    Ok(dict)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(redact_sensitive_text, m)?)?;
    m.add_function(wrap_pyfunction!(parse_service_units, m)?)?;
    m.add_function(wrap_pyfunction!(parse_process_list, m)?)?;
    m.add_function(wrap_pyfunction!(parse_journal_entries, m)?)?;
    Ok(())
}
