#![no_main]
#[path = "../../src/pkg.rs"]
mod pkg;

libfuzzer_sys::fuzz_target!(|data: &[u8]| {
    if data.len() > 1024 * 1024 { return; }
    if let Ok(text) = std::str::from_utf8(data) {
        let _ = pkg::parse_json(text);
    }
});
