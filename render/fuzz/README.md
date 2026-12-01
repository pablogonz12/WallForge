# Renderer parser fuzz targets

These harnesses compile the same `render/src/pkg.rs` functions the renderer uses.
They do not require a Wayland session or Wallpaper Engine assets.

Install `cargo-fuzz` and a recent clang toolchain with a nightly Rust toolchain, then run from the repository root:

```sh
cd render
cargo +nightly fuzz run pkg -- -max_total_time=60 -max_len=1048576
cargo +nightly fuzz run json -- -max_total_time=60 -max_len=1048576
```

Keep newly discovered crashes as regression tests before merging any parser change.
The harnesses cap inputs to 4 MiB (package) and 1 MiB (JSON) to bound each
iteration. These fuzzers target parser panics and memory-safety regressions;
they do not imply that arbitrary Workshop content is safe, nor that coverage
of the full rendering pipeline is complete.

A short coverage-guided run of each target is also scheduled weekly and when
these parser sources change. A plain `cargo run` is not an adequate fuzzing
assessment because it does not instrument Rust code for sanitizer coverage.
