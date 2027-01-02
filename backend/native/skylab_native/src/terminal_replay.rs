//! 終端機輸出重播緩衝：保留最近一段輸出，並記住被淘汰部分留下的終端模式。
//!
//! 行為與 Python 參考版（`backend/tests/native/reference_terminal_replay.py` 的
//! `ReplayBuffer`）一致：追蹤 DEC 私有模式的群組、軟重設與 `ESC c`；上一塊結尾
//! 還沒寫完的模式序列先扣住、等下一塊再一起存；淘汰切點落在模式序列中間時
//! 往後挪到序列結尾，留下來的部分不能以半截序列開頭。

use std::collections::{BTreeMap, VecDeque};

use pyo3::prelude::*;

const ALT_SCREEN_MODES: &[u32] = &[47, 1047, 1049];
const MOUSE_PROTOCOL_MODES: &[u32] = &[1000, 1002, 1003];
const MOUSE_ENCODING_MODES: &[u32] = &[1006, 1016];
const MODE_GROUPS: &[&[u32]] = &[
    ALT_SCREEN_MODES,
    MOUSE_PROTOCOL_MODES,
    MOUSE_ENCODING_MODES,
];
const SOFT_RESET_MODES: &[u32] = &[1, 7, 25, 1004, 2004];
const TRACKED_MODES: &[u32] = &[
    1, 7, 25, 47, 1000, 1002, 1003, 1004, 1005, 1006, 1015, 1016, 1047, 1049, 2004,
];
const ON_BY_DEFAULT: &[u32] = &[7, 25];
const MAX_PARAM_CHARS: usize = 32;

/// 一次模式變化；`Reset` 代表整個終端重設（`ESC c`）。
#[derive(Clone, Debug)]
enum Change {
    Reset,
    Set(u32, bool),
}

fn is_tracked(mode: u32) -> bool {
    TRACKED_MODES.contains(&mode)
}

fn is_on_by_default(mode: u32) -> bool {
    ON_BY_DEFAULT.contains(&mode)
}

fn group_of(mode: u32) -> Option<&'static [u32]> {
    MODE_GROUPS
        .iter()
        .find(|group| group.contains(&mode))
        .copied()
}

fn changes_for_params(params: &[u8], enabled: bool) -> Vec<Change> {
    let mut changes = Vec::new();
    for token in params.split(|byte| *byte == b';') {
        if token.is_empty() {
            continue;
        }
        // 參數長度上限 32，數字可能超過 u32；只看是否落在追蹤範圍內即可，
        // 超過 2004 的值一定不追蹤，累積時夾住避免溢位。
        let mut value: u32 = 0;
        for digit in token {
            value = value.saturating_mul(10).saturating_add((*digit - b'0') as u32);
            if value > 2004 {
                break;
            }
        }
        if value <= 2004 && is_tracked(value) {
            changes.push(Change::Set(value, enabled));
        }
    }
    changes
}

fn soft_reset_changes() -> Vec<Change> {
    SOFT_RESET_MODES
        .iter()
        .map(|mode| Change::Set(*mode, is_on_by_default(*mode)))
        .collect()
}

/// 掃描一段資料，回傳所有模式變化與它們在資料裡的起訖位置。
fn find_switches(data: &[u8]) -> Vec<(usize, usize, Change)> {
    let mut switches = Vec::new();
    let mut i = 0;
    while i < data.len() {
        if data[i] == 0x1B && i + 1 < data.len() && data[i + 1] == b'[' {
            if i + 2 < data.len() && data[i + 2] == b'?' {
                // CSI ? <參數> h|l：參數 1–32 個數字／分號，否則不是完整序列
                let mut j = i + 3;
                while j < data.len() && (data[j].is_ascii_digit() || data[j] == b';') {
                    j += 1;
                }
                let param_len = j - (i + 3);
                if (1..=MAX_PARAM_CHARS).contains(&param_len)
                    && j < data.len()
                    && (data[j] == b'h' || data[j] == b'l')
                {
                    let enabled = data[j] == b'h';
                    for change in changes_for_params(&data[i + 3..j], enabled) {
                        switches.push((i, j + 1, change));
                    }
                    i = j + 1;
                    continue;
                }
                i += 1;
                continue;
            }
            if i + 2 < data.len()
                && data[i + 2] == b'!'
                && i + 3 < data.len()
                && data[i + 3] == b'p'
            {
                for change in soft_reset_changes() {
                    switches.push((i, i + 4, change));
                }
                i += 4;
                continue;
            }
            i += 1;
            continue;
        }
        if data[i] == 0x1B && i + 1 < data.len() && data[i + 1] == b'c' {
            switches.push((i, i + 2, Change::Reset));
            i += 2;
            continue;
        }
        i += 1;
    }
    switches
}

/// 資料結尾可能是被切開的模式序列前半段時，回傳那段的起始位置。
fn unfinished_start(data: &[u8]) -> Option<usize> {
    for i in 0..data.len() {
        if data[i] != 0x1B {
            continue;
        }
        let rest = &data[i + 1..];
        if rest.is_empty() {
            return Some(i);
        }
        if rest[0] != b'[' {
            continue;
        }
        if rest.len() == 1 {
            return Some(i);
        }
        match rest[1] {
            b'?' => {
                let params = &rest[2..];
                if params.len() <= MAX_PARAM_CHARS
                    && params.iter().all(|b| b.is_ascii_digit() || *b == b';')
                {
                    return Some(i);
                }
            }
            b'!' => {
                if rest.len() == 2 {
                    return Some(i);
                }
            }
            _ => {}
        }
    }
    None
}

#[pyclass(name = "ReplayBuffer")]
struct ReplayBuffer {
    max_bytes: usize,
    chunks: VecDeque<(Vec<u8>, Vec<Change>)>,
    size: usize,
    head_modes: BTreeMap<u32, bool>,
    unfinished: Vec<u8>,
}

impl ReplayBuffer {
    fn apply(&mut self, change: &Change) {
        match change {
            Change::Reset => {
                self.head_modes.clear();
            }
            Change::Set(mode, enabled) => match group_of(*mode) {
                None => {
                    self.head_modes.insert(*mode, *enabled);
                }
                Some(group) => {
                    if *enabled {
                        for other in group {
                            if *other != *mode {
                                self.head_modes.remove(other);
                            }
                        }
                        self.head_modes.insert(*mode, true);
                    } else {
                        for other in group {
                            self.head_modes.remove(other);
                        }
                    }
                }
            },
        }
    }

    fn evict_all(&mut self) {
        let drained: Vec<(Vec<u8>, Vec<Change>)> = self.chunks.drain(..).collect();
        for (_chunk, changes) in drained {
            for change in &changes {
                self.apply(change);
            }
        }
        self.size = 0;
    }

    fn restore_modes(&self) -> Vec<u8> {
        let mut ordered: Vec<&u32> = self.head_modes.keys().collect();
        ordered.sort_by_key(|mode| (!ALT_SCREEN_MODES.contains(mode), **mode));
        let mut out = Vec::new();
        for mode in ordered {
            let enabled = self.head_modes[mode];
            if enabled != is_on_by_default(*mode) {
                out.extend_from_slice(b"\x1b[?");
                let mut digits = [0u8; 5];
                let mut count = 0;
                let mut value = *mode;
                while value > 0 {
                    digits[count] = b'0' + (value % 10) as u8;
                    value /= 10;
                    count += 1;
                }
                for digit in digits[..count].iter().rev() {
                    out.push(*digit);
                }
                out.push(if enabled { b'h' } else { b'l' });
            }
        }
        out
    }
}

#[pymethods]
impl ReplayBuffer {
    #[new]
    fn new(max_bytes: i64) -> Self {
        Self {
            max_bytes: max_bytes.max(0) as usize,
            chunks: VecDeque::new(),
            size: 0,
            head_modes: BTreeMap::new(),
            unfinished: Vec::new(),
        }
    }

    fn append(&mut self, data: &[u8]) {
        let mut combined = std::mem::take(&mut self.unfinished);
        combined.extend_from_slice(data);
        let data: &[u8] = if let Some(start) = unfinished_start(&combined) {
            self.unfinished = combined[start..].to_vec();
            &combined[..start]
        } else {
            &combined[..]
        };
        if data.is_empty() {
            return;
        }

        let mut switches = find_switches(data);
        let data = if data.len() > self.max_bytes {
            let mut cut = data.len() - self.max_bytes;
            for (start, end, _change) in &switches {
                if *start < cut && cut < *end {
                    cut = *end;
                }
            }
            self.evict_all();
            for (_start, end, change) in &switches {
                if *end <= cut {
                    self.apply(change);
                }
            }
            switches.retain(|(_start, end, _change)| *end > cut);
            let retained = &data[cut..];
            if retained.is_empty() {
                return;
            }
            retained
        } else {
            data
        };
        self.chunks.push_back((
            data.to_vec(),
            switches
                .into_iter()
                .map(|(_start, _end, change)| change)
                .collect(),
        ));
        self.size += data.len();

        while self.size > self.max_bytes {
            if let Some((old, changes)) = self.chunks.pop_front() {
                self.size -= old.len();
                for change in &changes {
                    self.apply(change);
                }
            } else {
                break;
            }
        }
    }

    fn snapshot(&self) -> Vec<u8> {
        let mut out = self.restore_modes();
        for (chunk, _changes) in &self.chunks {
            out.extend_from_slice(chunk);
        }
        out.extend_from_slice(&self.unfinished);
        out
    }

    // 以下只供既有 property 測試檢查內部狀態，生產路徑不使用。
    #[getter]
    fn _size(&self) -> usize {
        self.size
    }

    #[getter]
    fn _unfinished(&self) -> Vec<u8> {
        self.unfinished.clone()
    }

    #[getter]
    fn _chunks(&self, py: Python<'_>) -> PyResult<Vec<(Vec<u8>, Vec<Py<PyAny>>)>> {
        let mut out = Vec::with_capacity(self.chunks.len());
        for (chunk, changes) in &self.chunks {
            let mut py_changes = Vec::with_capacity(changes.len());
            for change in changes {
                match change {
                    Change::Reset => py_changes.push(py.None()),
                    Change::Set(mode, enabled) => {
                        py_changes.push(
                            (*mode, *enabled)
                                .into_pyobject(py)?
                                .unbind()
                                .into(),
                        );
                    }
                }
            }
            out.push((chunk.clone(), py_changes));
        }
        Ok(out)
    }

    fn _restore_modes(&self) -> Vec<u8> {
        self.restore_modes()
    }
}

/// 把 `terminal_replay` 子模組註冊到父模組。
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ReplayBuffer>()?;
    Ok(())
}
