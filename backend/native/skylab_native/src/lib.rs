mod diagnostics;
mod guard;
mod terminal_replay;
mod vnc;

use pyo3::exceptions::PyException;
use pyo3::prelude::*;

/// 以 `catch_unwind` 包住一次原生呼叫，避免 Rust panic 穿透 FFI。
///
/// panic 轉成 `PyException` 回傳給 Python 呼叫端；`AssertUnwindSafe` 只用於
/// 包住本 crate 自己的狀態機，panic 時物件可能已部分修改，呼叫端應視該
/// 呼叫為失敗並捨棄該物件（VNC 呼叫端本來就會在錯誤時斷線）。
pub(crate) fn guard<T>(f: impl FnOnce() -> PyResult<T>) -> PyResult<T> {
    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(f)) {
        Ok(result) => result,
        Err(payload) => {
            let message = if let Some(text) = payload.downcast_ref::<&str>() {
                (*text).to_string()
            } else if let Some(text) = payload.downcast_ref::<String>() {
                text.clone()
            } else {
                "unknown panic payload".to_string()
            };
            Err(PyErr::from(PyException::new_err(format!(
                "skylab_native panic: {message}"
            ))))
        }
    }
}

/// 擴充套件版本，與 `Cargo.toml` 的套件版本同步。
#[pyfunction]
fn __version__() -> &'static str {
    env!("CARGO_PKG_VERSION")
}

fn register_submodules(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(__version__, m)?)?;
    let vnc_module = PyModule::new(m.py(), "vnc")?;
    vnc::register(&vnc_module)?;
    m.add_submodule(&vnc_module)?;
    // add_submodule 只掛屬性、不寫 sys.modules，`import skylab_native.vnc`
    // 會找不到；補上完整名稱的註冊，讓 import 語句與屬性存取都能用。
    vnc_module.setattr("__name__", "skylab_native.vnc")?;
    let sys_modules = m.py().import("sys")?.getattr("modules")?;
    sys_modules.set_item("skylab_native.vnc", &vnc_module)?;
    let terminal_replay_module = PyModule::new(m.py(), "terminal_replay")?;
    terminal_replay::register(&terminal_replay_module)?;
    m.add_submodule(&terminal_replay_module)?;
    terminal_replay_module.setattr("__name__", "skylab_native.terminal_replay")?;
    sys_modules.set_item("skylab_native.terminal_replay", &terminal_replay_module)?;
    let diagnostics_module = PyModule::new(m.py(), "diagnostics")?;
    diagnostics::register(&diagnostics_module)?;
    m.add_submodule(&diagnostics_module)?;
    diagnostics_module.setattr("__name__", "skylab_native.diagnostics")?;
    sys_modules.set_item("skylab_native.diagnostics", &diagnostics_module)?;
    let guard_module = PyModule::new(m.py(), "guard")?;
    guard::register(&guard_module)?;
    m.add_submodule(&guard_module)?;
    guard_module.setattr("__name__", "skylab_native.guard")?;
    sys_modules.set_item("skylab_native.guard", &guard_module)?;
    Ok(())
}

#[pymodule]
fn skylab_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    guard(|| register_submodules(m))
}
