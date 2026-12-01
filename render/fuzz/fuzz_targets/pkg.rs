#![no_main]
// Build the production parser verbatim, not a simplified surrogate.
#[path = "../../src/pkg.rs"]
mod pkg;

libfuzzer_sys::fuzz_target!(|data: &[u8]| {
    if data.len() > 4 * 1024 * 1024 { return; }
    if let Ok(package) = pkg::Pkg::parse(data.to_vec()) {
        for path in package.names.iter().take(100) {
            let _ = package.get(path);
            let _ = package.get(&path.to_ascii_uppercase());
        }
        let _ = package.get("scene.json");
        let _ = package.get("../scene.json");
    }
});
