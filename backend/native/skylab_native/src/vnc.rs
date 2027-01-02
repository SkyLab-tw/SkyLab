//! RFB server->client 訊息切框器：把任意分片的位元組流切成完整的 RFB 訊息。
//!
//! 行為與 Python 參考版（`backend/tests/native/reference_vnc.py` 的
//! `ServerMessageSplitter`）一致：解析是可續傳的，資料不足時保留游標與
//! 目前階段；錯誤時回到未開始解析的狀態，緩衝區保留原樣；略過像素資料
//! 時只移動游標，不複製位元組。像素格式固定 32bpp。

use pyo3::exceptions::PyException;
use pyo3::prelude::*;
use pyo3::create_exception;

create_exception!(skylab_native.vnc, RfbStreamError, PyException);

const PIXEL_BYTES: usize = 4;

const HEXTILE_RAW: u8 = 0x01;
const HEXTILE_BACKGROUND: u8 = 0x02;
const HEXTILE_FOREGROUND: u8 = 0x04;
const HEXTILE_ANY_SUBRECTS: u8 = 0x08;
const HEXTILE_SUBRECTS_COLOURED: u8 = 0x10;

const ENC_RAW: i32 = 0;
const ENC_COPYRECT: i32 = 1;
const ENC_HEXTILE: i32 = 5;
const ENC_DESKTOP_SIZE: i32 = -223;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Stage {
    Type,
    ColormapHeader,
    CuttextHeader,
    TailSkip,
    FbHeader,
    RectHeader,
    RectSkip,
    HextileTile,
    HextileSubencoding,
    HextileRaw,
    HextileBackground,
    HextileForeground,
    HextileSubrectCount,
    HextileSubrectData,
}

enum AdvanceError {
    /// 緩衝區資料不足以構成完整訊息（等待下一次 feed）。
    NeedMore,
    Stream(String),
}

#[pyclass(name = "ServerMessageSplitter")]
struct ServerMessageSplitter {
    buf: Vec<u8>,
    size: (i64, i64),
    pos: usize,
    stage: Stage,
    rects_remaining: u32,
    new_size: Option<(u16, u16)>,
    skip_remaining: usize,
    rect_width: u16,
    rect_height: u16,
    tile_x: u32,
    tile_y: u32,
    tile_w: u16,
    tile_h: u16,
    subencoding: u8,
}

impl ServerMessageSplitter {
    fn reset_pending(&mut self) {
        self.pos = 0;
        self.stage = Stage::Type;
        self.rects_remaining = 0;
        self.new_size = None;
        self.skip_remaining = 0;
        self.rect_width = 0;
        self.rect_height = 0;
        self.tile_x = 0;
        self.tile_y = 0;
        self.tile_w = 0;
        self.tile_h = 0;
        self.subencoding = 0;
    }

    fn require(&self, n: usize) -> Result<(), AdvanceError> {
        if self.buf.len() - self.pos < n {
            Err(AdvanceError::NeedMore)
        } else {
            Ok(())
        }
    }

    fn read_u8(&mut self) -> Result<u8, AdvanceError> {
        self.require(1)?;
        let value = self.buf[self.pos];
        self.pos += 1;
        Ok(value)
    }

    fn read_u16(&mut self) -> Result<u16, AdvanceError> {
        self.require(2)?;
        let value = u16::from_be_bytes([self.buf[self.pos], self.buf[self.pos + 1]]);
        self.pos += 2;
        Ok(value)
    }

    fn read_i32(&mut self) -> Result<i32, AdvanceError> {
        self.require(4)?;
        let value = i32::from_be_bytes([
            self.buf[self.pos],
            self.buf[self.pos + 1],
            self.buf[self.pos + 2],
            self.buf[self.pos + 3],
        ]);
        self.pos += 4;
        Ok(value)
    }

    /// 只移動游標，不複製被略過的位元組；資料不足時游標不動。
    fn skip(&mut self, n: usize) -> Result<(), AdvanceError> {
        self.require(n)?;
        self.pos += n;
        Ok(())
    }

    /// 目前 rect 已看完；回傳 true 表示這則 FramebufferUpdate 已完成。
    fn finish_rect(&mut self) -> bool {
        self.rects_remaining -= 1;
        if self.rects_remaining != 0 {
            self.stage = Stage::RectHeader;
            return false;
        }
        true
    }

    /// 推進目前訊息的解析，直到完成（回傳長度與新尺寸）或資料不足。
    fn advance(&mut self) -> Result<(usize, Option<(u16, u16)>), AdvanceError> {
        loop {
            match self.stage {
                Stage::Type => {
                    let msg_type = self.read_u8()?;
                    if msg_type == 0 {
                        // FramebufferUpdate
                        self.stage = Stage::FbHeader;
                    } else if msg_type == 1 {
                        // SetColourMapEntries
                        self.stage = Stage::ColormapHeader;
                    } else if msg_type == 2 {
                        // Bell
                        return Ok((self.pos, None));
                    } else if msg_type == 3 {
                        // ServerCutText
                        self.stage = Stage::CuttextHeader;
                    } else {
                        return Err(AdvanceError::Stream(format!(
                            "unsupported server message type {msg_type}"
                        )));
                    }
                }
                Stage::ColormapHeader => {
                    self.require(5)?;
                    self.pos += 3; // padding + first-colour
                    let ncolours = self.read_u16()?;
                    self.skip_remaining = 6 * ncolours as usize;
                    self.stage = Stage::TailSkip;
                }
                Stage::CuttextHeader => {
                    self.require(7)?;
                    self.pos += 3; // padding
                    // Extended Clipboard 偽編碼把長度寫成負數（資料長度取絕對值）
                    self.skip_remaining = self.read_i32()?.unsigned_abs() as usize;
                    self.stage = Stage::TailSkip;
                }
                Stage::TailSkip => {
                    self.skip(self.skip_remaining)?;
                    return Ok((self.pos, None));
                }
                Stage::FbHeader => {
                    self.require(3)?;
                    self.pos += 1; // padding
                    self.rects_remaining = self.read_u16()? as u32;
                    self.new_size = None;
                    if self.rects_remaining == 0 {
                        return Ok((self.pos, None));
                    }
                    self.stage = Stage::RectHeader;
                }
                Stage::RectHeader => {
                    self.require(12)?;
                    self.pos += 4; // x, y
                    self.rect_width = self.read_u16()?;
                    self.rect_height = self.read_u16()?;
                    let encoding = self.read_i32()?;
                    if encoding == ENC_RAW {
                        self.skip_remaining =
                            self.rect_width as usize * self.rect_height as usize * PIXEL_BYTES;
                        self.stage = Stage::RectSkip;
                    } else if encoding == ENC_COPYRECT {
                        self.skip_remaining = 4;
                        self.stage = Stage::RectSkip;
                    } else if encoding == ENC_HEXTILE {
                        self.tile_x = 0;
                        self.tile_y = 0;
                        self.stage = Stage::HextileTile;
                    } else if encoding == ENC_DESKTOP_SIZE {
                        self.new_size = Some((self.rect_width, self.rect_height));
                        if self.finish_rect() {
                            return Ok((self.pos, self.new_size));
                        }
                    } else {
                        return Err(AdvanceError::Stream(format!(
                            "unsupported encoding {encoding}"
                        )));
                    }
                }
                Stage::RectSkip => {
                    self.skip(self.skip_remaining)?;
                    if self.finish_rect() {
                        return Ok((self.pos, self.new_size));
                    }
                }
                Stage::HextileTile => {
                    if self.rect_width == 0 || self.rect_height == 0 {
                        if self.finish_rect() {
                            return Ok((self.pos, self.new_size));
                        }
                    } else if self.tile_x >= self.rect_width as u32 {
                        self.tile_x = 0;
                        self.tile_y += 16;
                        if self.tile_y >= self.rect_height as u32 {
                            if self.finish_rect() {
                                return Ok((self.pos, self.new_size));
                            }
                        } else {
                            self.tile_w = 16.min(self.rect_width as u32 - self.tile_x) as u16;
                            self.tile_h =
                                16.min(self.rect_height as u32 - self.tile_y) as u16;
                            self.stage = Stage::HextileSubencoding;
                        }
                    } else {
                        self.tile_w = 16.min(self.rect_width as u32 - self.tile_x) as u16;
                        self.tile_h = 16.min(self.rect_height as u32 - self.tile_y) as u16;
                        self.stage = Stage::HextileSubencoding;
                    }
                }
                Stage::HextileSubencoding => {
                    self.subencoding = self.read_u8()?;
                    if self.subencoding & HEXTILE_RAW != 0 {
                        self.skip_remaining =
                            self.tile_w as usize * self.tile_h as usize * PIXEL_BYTES;
                        self.stage = Stage::HextileRaw;
                    } else {
                        self.stage = Stage::HextileBackground;
                    }
                }
                Stage::HextileRaw => {
                    self.skip(self.skip_remaining)?;
                    self.tile_x += 16;
                    self.stage = Stage::HextileTile;
                }
                Stage::HextileBackground => {
                    if self.subencoding & HEXTILE_BACKGROUND != 0 {
                        self.skip(PIXEL_BYTES)?;
                    }
                    self.stage = Stage::HextileForeground;
                }
                Stage::HextileForeground => {
                    if self.subencoding & HEXTILE_FOREGROUND != 0 {
                        self.skip(PIXEL_BYTES)?;
                    }
                    self.stage = Stage::HextileSubrectCount;
                }
                Stage::HextileSubrectCount => {
                    if self.subencoding & HEXTILE_ANY_SUBRECTS != 0 {
                        let nsubrects = self.read_u8()?;
                        let per_subrect = 2
                            + if self.subencoding & HEXTILE_SUBRECTS_COLOURED != 0 {
                                PIXEL_BYTES
                            } else {
                                0
                            };
                        self.skip_remaining = nsubrects as usize * per_subrect;
                        self.stage = Stage::HextileSubrectData;
                    } else {
                        self.tile_x += 16;
                        self.stage = Stage::HextileTile;
                    }
                }
                Stage::HextileSubrectData => {
                    self.skip(self.skip_remaining)?;
                    self.tile_x += 16;
                    self.stage = Stage::HextileTile;
                }
            }
        }
    }
}

#[pymethods]
impl ServerMessageSplitter {
    #[new]
    fn new(width: i64, height: i64) -> Self {
        let mut splitter = Self {
            buf: Vec::new(),
            size: (width, height),
            pos: 0,
            stage: Stage::Type,
            rects_remaining: 0,
            new_size: None,
            skip_remaining: 0,
            rect_width: 0,
            rect_height: 0,
            tile_x: 0,
            tile_y: 0,
            tile_w: 0,
            tile_h: 0,
            subencoding: 0,
        };
        splitter.reset_pending();
        splitter
    }

    #[getter]
    fn size(&self) -> (i64, i64) {
        self.size
    }

    fn feed(&mut self, py: Python<'_>, data: &[u8]) -> PyResult<Vec<Vec<u8>>> {
        // 切框是純 CPU 工作、可能餵進數 MB 的像素資料，釋放 GIL 讓其他
        // Python 工作可以並行；guard 攔截 panic，避免穿透 FFI。
        // PyO3 0.30 已把 allow_threads 改名為 detach。
        py.detach(|| crate::guard(|| self.feed_inner(data)))
    }

    fn feed_inner(&mut self, data: &[u8]) -> PyResult<Vec<Vec<u8>>> {
        self.buf.extend_from_slice(data);
        let mut messages: Vec<Vec<u8>> = Vec::new();
        loop {
            match self.advance() {
                Err(AdvanceError::NeedMore) => break,
                Err(AdvanceError::Stream(message)) => {
                    // 還原成未開始解析，緩衝區保留原樣，下次 feed 會從頭
                    // 重新判定並再次報同一個錯誤，不會從中間錯位繼續。
                    self.reset_pending();
                    return Err(RfbStreamError::new_err(message));
                }
                Ok((length, new_size)) => {
                    messages.push(self.buf[..length].to_vec());
                    self.buf.drain(..length);
                    if let Some((width, height)) = new_size {
                        self.size = (width as i64, height as i64);
                    }
                    self.reset_pending();
                }
            }
        }
        Ok(messages)
    }
}

const MAX_CLIENT_CUT_TEXT: usize = 1 << 20; // 1 MiB
const MAX_CLIENT_BUFFER: usize = 4 << 20; // 4 MiB
const MAX_UPSTREAM_FRAME: usize = 64 << 10;
const MAX_HELD_KEYS: usize = 256;
const CLIENT_QEMU_TYPE: u8 = 255;
const CLIENT_INPUT_TYPES: [u8; 3] = [4, 5, 6]; // KeyEvent, PointerEvent, ClientCutText
const CLIENT_VERSIONS: [&[u8]; 2] = [b"RFB 003.007\n", b"RFB 003.008\n"];
const SECURITY_NONE: u8 = 1;
const SECURITY_VNC_AUTH: u8 = 2;

enum ClientParseError {
    NeedMore,
    Stream(String),
}

fn fixed_client_length(msg_type: u8) -> Option<usize> {
    match msg_type {
        0 => Some(20), // SetPixelFormat
        3 => Some(10), // FramebufferUpdateRequest
        4 => Some(8),  // KeyEvent
        5 => Some(6),  // PointerEvent
        _ => None,
    }
}

/// 切出完整的 client->server 訊息，回傳 (msg_type, full_message_bytes)。
///
/// 行為與 Python 參考版（`backend/tests/native/reference_vnc.py` 的
/// `ClientMessageSplitter`）一致：固定長度訊息、SetEncodings 可變長、
/// ClientCutText 長度取絕對值並設上限、QEMU Extended Key Event；報錯時
/// 已切好的訊息放回緩衝區開頭，`pending` 不會少一段。
#[pyclass(name = "ClientMessageSplitter")]
struct ClientMessageSplitter {
    buf: Vec<u8>,
}

impl ClientMessageSplitter {
    fn parse_one(&self) -> Result<(u8, usize), ClientParseError> {
        let msg_type = *self.buf.first().ok_or(ClientParseError::NeedMore)?;
        if let Some(fixed) = fixed_client_length(msg_type) {
            if self.buf.len() < fixed {
                return Err(ClientParseError::NeedMore);
            }
            return Ok((msg_type, fixed));
        }
        if msg_type == 2 {
            // SetEncodings：type + padding + nencodings(u16) + 4 * nencodings
            if self.buf.len() < 4 {
                return Err(ClientParseError::NeedMore);
            }
            let nencodings = u16::from_be_bytes([self.buf[2], self.buf[3]]) as usize;
            let total = 4 + 4 * nencodings;
            if self.buf.len() < total {
                return Err(ClientParseError::NeedMore);
            }
            return Ok((msg_type, total));
        }
        if msg_type == 6 {
            // ClientCutText：type + padding(3) + length(i32) + payload
            // noVNC 走 Extended Clipboard 時長度為負，資料長度取絕對值。
            if self.buf.len() < 8 {
                return Err(ClientParseError::NeedMore);
            }
            let length = i32::from_be_bytes([
                self.buf[4],
                self.buf[5],
                self.buf[6],
                self.buf[7],
            ])
            .unsigned_abs() as usize;
            if length > MAX_CLIENT_CUT_TEXT {
                return Err(ClientParseError::Stream(format!(
                    "ClientCutText length {length} exceeds limit"
                )));
            }
            let total = 8 + length;
            if self.buf.len() < total {
                return Err(ClientParseError::NeedMore);
            }
            return Ok((msg_type, total));
        }
        if msg_type == CLIENT_QEMU_TYPE {
            if self.buf.len() < 2 {
                return Err(ClientParseError::NeedMore);
            }
            if self.buf[1] != 0 {
                return Err(ClientParseError::Stream(format!(
                    "unsupported QEMU client submessage {}",
                    self.buf[1]
                )));
            }
            if self.buf.len() < 12 {
                return Err(ClientParseError::NeedMore);
            }
            return Ok((msg_type, 12));
        }
        Err(ClientParseError::Stream(format!(
            "unsupported client message type {msg_type}"
        )))
    }

    fn feed_inner(&mut self, data: &[u8]) -> PyResult<Vec<(u8, Vec<u8>)>> {
        self.buf.extend_from_slice(data);
        if self.buf.len() > MAX_CLIENT_BUFFER {
            self.buf.clear();
            return Err(RfbStreamError::new_err(format!(
                "client message buffer exceeded {MAX_CLIENT_BUFFER} bytes"
            )));
        }
        let mut messages: Vec<(u8, Vec<u8>)> = Vec::new();
        while !self.buf.is_empty() {
            match self.parse_one() {
                Err(ClientParseError::NeedMore) => break,
                Err(ClientParseError::Stream(message)) => {
                    // 這次已切好的訊息沒有機會回傳，放回去，pending 才不會少一段
                    let mut restored: Vec<u8> = Vec::new();
                    for (_, message) in &messages {
                        restored.extend_from_slice(message);
                    }
                    restored.extend_from_slice(&self.buf);
                    self.buf = restored;
                    return Err(RfbStreamError::new_err(message));
                }
                Ok((msg_type, length)) => {
                    let message = self.buf[..length].to_vec();
                    self.buf.drain(..length);
                    messages.push((msg_type, message));
                }
            }
        }
        Ok(messages)
    }
}

#[pymethods]
impl ClientMessageSplitter {
    #[new]
    fn new() -> Self {
        Self { buf: Vec::new() }
    }

    #[getter]
    fn pending(&self) -> Vec<u8> {
        self.buf.clone()
    }

    fn feed(&mut self, py: Python<'_>, data: &[u8]) -> PyResult<Vec<(u8, Vec<u8>)>> {
        py.detach(|| crate::guard(|| self.feed_inner(data)))
    }
}

/// Python `bytes.__repr__`：版本 banner 錯誤訊息用來對齊 Python 參考版。
/// 含單引號但不含雙引號時 Python 改用雙引號定界，否則用單引號。
fn python_bytes_repr(data: &[u8]) -> String {
    let quote = if data.contains(&b'\'') && !data.contains(&b'"') {
        b'"'
    } else {
        b'\''
    };
    let mut out = String::from("b");
    out.push(quote as char);
    for &byte in data {
        match byte {
            b if b == quote => {
                out.push('\\');
                out.push(quote as char);
            }
            b'\\' => out.push_str("\\\\"),
            b'\n' => out.push_str("\\n"),
            b'\r' => out.push_str("\\r"),
            b'\t' => out.push_str("\\t"),
            0x20..=0x7e => out.push(byte as char),
            _ => out.push_str(&format!("\\x{byte:02x}")),
        }
    }
    out.push(quote as char);
    out
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum HandshakePhase {
    Version,
    SecurityType,
    AuthResponse,
    ClientInit,
}

/// 瀏覽器→PVE 整條 RFB 連線的過濾器：``blocked`` 時擋下鍵盤、滑鼠與剪貼簿。
///
/// 行為與 Python 參考版（`backend/tests/native/reference_vnc.py` 的
/// `ConsoleInputFilter`）一致：握手依長度略過（照樣轉發），之後切框；
/// 攔截時代為放開已經送進機器、還沒放開的按鍵與滑鼠按鈕；失去同步
/// （``out_of_sync``）時不攔截原樣轉發、攔截中則報錯。
#[pyclass(name = "ConsoleInputFilter")]
struct ConsoleInputFilter {
    out_of_sync: bool,
    splitter: ClientMessageSplitter,
    phase: HandshakePhase,
    step_length: usize,
    step: Vec<u8>,
    // (辨識鍵, 對應的放開訊息)，插入順序與 Python dict 一致。
    held_keys: Vec<(Vec<u8>, Vec<u8>)>,
    held_pointer: Option<Vec<u8>>,
}

impl ConsoleInputFilter {
    /// 完成一段握手資料，回傳下一段的長度（0 表示握手結束）。
    fn advance_handshake(&mut self, step: &[u8]) -> Result<usize, String> {
        match self.phase {
            HandshakePhase::Version => {
                if !CLIENT_VERSIONS.contains(&step) {
                    return Err(format!(
                        "unsupported client version banner: {}",
                        python_bytes_repr(step)
                    ));
                }
                self.phase = HandshakePhase::SecurityType;
                Ok(1)
            }
            HandshakePhase::SecurityType => {
                let security_type = step[0];
                if security_type == SECURITY_VNC_AUTH {
                    self.phase = HandshakePhase::AuthResponse;
                    Ok(16)
                } else if security_type != SECURITY_NONE {
                    Err(format!("unsupported security type {security_type}"))
                } else {
                    self.phase = HandshakePhase::ClientInit;
                    Ok(1)
                }
            }
            HandshakePhase::AuthResponse => {
                self.phase = HandshakePhase::ClientInit;
                Ok(1)
            }
            HandshakePhase::ClientInit => Ok(0),
        }
    }

    /// ``data`` 開頭有幾個 bytes 屬於握手。
    fn skip_handshake(&mut self, data: &[u8]) -> Result<usize, String> {
        let mut taken = 0usize;
        while self.step_length != 0 && taken < data.len() {
            let need = self.step_length - self.step.len();
            let piece_len = need.min(data.len() - taken);
            self.step.extend_from_slice(&data[taken..taken + piece_len]);
            taken += piece_len;
            if self.step.len() == self.step_length {
                let step = std::mem::take(&mut self.step);
                self.step_length = self.advance_handshake(&step)?;
            }
        }
        Ok(taken)
    }

    fn track_held_input(&mut self, msg_type: u8, message: &[u8]) {
        if msg_type == 5 {
            // PointerEvent：mask 非零表示按著
            self.held_pointer = if message[1] != 0 {
                Some(message.to_vec())
            } else {
                None
            };
            return;
        }
        let (key, down, release): (Vec<u8>, bool, Vec<u8>) = if msg_type == 4 {
            // KeyEvent：以 keysym 辨識
            let mut key = Vec::with_capacity(5);
            key.extend_from_slice(&message[..1]);
            key.extend_from_slice(&message[4..8]);
            let mut release = Vec::with_capacity(message.len());
            release.extend_from_slice(&message[..1]);
            release.push(0);
            release.extend_from_slice(&message[2..]);
            (key, message[1] != 0, release)
        } else if msg_type == CLIENT_QEMU_TYPE {
            // Extended Key Event：以 keycode 辨識
            let mut key = Vec::with_capacity(5);
            key.extend_from_slice(&message[..1]);
            key.extend_from_slice(&message[8..12]);
            let mut release = Vec::with_capacity(message.len());
            release.extend_from_slice(&message[..2]);
            release.extend_from_slice(&[0, 0]);
            release.extend_from_slice(&message[4..]);
            (key, message[2..4] != [0, 0], release)
        } else {
            return;
        };
        if !down {
            self.held_keys.retain(|(held_key, _)| *held_key != key);
        } else if self.held_keys.len() < MAX_HELD_KEYS {
            if let Some(entry) = self.held_keys.iter_mut().find(|(held_key, _)| *held_key == key) {
                entry.1 = release;
            } else {
                self.held_keys.push((key, release));
            }
        }
    }

    /// 開始攔截後使用者的「放開」也會被擋下，由這裡代為放開。
    fn release_held_input(&mut self) -> Vec<u8> {
        let mut out: Vec<u8> = Vec::new();
        for (_, release) in self.held_keys.drain(..) {
            out.extend_from_slice(&release);
        }
        if let Some(pointer) = self.held_pointer.take() {
            out.extend_from_slice(&[0x05, 0x00]);
            out.extend_from_slice(&pointer[2..]);
        }
        out
    }

    fn feed_inner(&mut self, data: &[u8], blocked: bool) -> PyResult<Vec<Vec<u8>>> {
        if self.out_of_sync {
            if blocked {
                return Err(RfbStreamError::new_err("client stream is out of sync"));
            }
            return Ok(to_frames(data));
        }
        let handshake_length = match self.skip_handshake(data) {
            Ok(length) => length,
            Err(message) => {
                self.out_of_sync = true;
                if blocked {
                    return Err(RfbStreamError::new_err(message));
                }
                // 握手資料一到就轉發，之前的都送出了，只剩這一段
                return Ok(to_frames(data));
            }
        };

        let mut out: Vec<u8> = data[..handshake_length].to_vec();
        if blocked {
            out.extend_from_slice(&self.release_held_input());
        }
        let messages = match self.splitter.feed_inner(&data[handshake_length..]) {
            Ok(messages) => messages,
            Err(exc) => {
                self.out_of_sync = true;
                let remainder = self.splitter.pending();
                // 緩衝區超過上限時 splitter 已把資料清掉，沒有東西可以原樣接續
                if blocked || remainder.is_empty() {
                    return Err(exc);
                }
                out.extend_from_slice(&remainder);
                return Ok(to_frames(&out));
            }
        };
        for (msg_type, message) in &messages {
            if CLIENT_INPUT_TYPES.contains(msg_type) || *msg_type == CLIENT_QEMU_TYPE {
                if blocked {
                    continue;
                }
                self.track_held_input(*msg_type, message);
            }
            out.extend_from_slice(message);
        }
        Ok(to_frames(&out))
    }
}

fn to_frames(data: &[u8]) -> Vec<Vec<u8>> {
    data.chunks(MAX_UPSTREAM_FRAME).map(<[u8]>::to_vec).collect()
}

#[pymethods]
impl ConsoleInputFilter {
    #[new]
    fn new() -> Self {
        Self {
            out_of_sync: false,
            splitter: ClientMessageSplitter::new(),
            phase: HandshakePhase::Version,
            step_length: 12,
            step: Vec::new(),
            held_keys: Vec::new(),
            held_pointer: None,
        }
    }

    #[getter]
    fn out_of_sync(&self) -> bool {
        self.out_of_sync
    }

    #[pyo3(signature = (data, *, blocked))]
    fn feed(
        &mut self,
        py: Python<'_>,
        data: &[u8],
        blocked: bool,
    ) -> PyResult<Vec<Vec<u8>>> {
        py.detach(|| crate::guard(|| self.feed_inner(data, blocked)))
    }
}

/// 把 `vnc` 子模組註冊到父模組。
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("RfbStreamError", m.py().get_type::<RfbStreamError>())?;
    m.add_class::<ServerMessageSplitter>()?;
    m.add_class::<ClientMessageSplitter>()?;
    m.add_class::<ConsoleInputFilter>()?;
    Ok(())
}
