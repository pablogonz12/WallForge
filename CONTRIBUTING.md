# Contributing to WallForge

Bug reports and fixes are welcome. The most useful reports are scene wallpapers that render differently from
Wallpaper Engine; see [Reporting a wallpaper](docs/troubleshooting.md#reporting-a-wallpaper-that-renders-wrongly).

## Where to start

- Issues labelled [good first issue](https://github.com/pablogonz12/WallForge/issues?q=is%3Aopen+label%3A%22good+first+issue%22)
  name the file and the acceptance criteria. Comment on one to claim it.
- Questions and ideas go to [Discussions](https://github.com/pablogonz12/WallForge/discussions), bugs to issues.
- Testing on a compositor or GPU you have, and reporting what you see, is a real contribution.

## Quick check before a pull request

```bash
python3 -m unittest discover -s tests          # Python tests, no display needed
pip install ruff==0.17.6 && ruff check wallforge tests # lint (the version CI uses)
cd render && cargo build --release && cargo test --release
```

## Layout

| Path | What |
|---|---|
| `wallforge/` | The GTK4 / libadwaita app (Python). `app.py` is the window, `engine.py` starts and stops players, `library.py` scans wallpapers, `workshop.py` talks to the Steam Workshop, `weimport.py` reads Wallpaper Engine's `config.json`, `webplayer.py` is the WebKit player for web wallpapers. |
| `render/` | `wallforge-render`, the Rust renderer for video and scene wallpapers. See [`render/README.md`](render/README.md). |
| `render/tools/` | `batch.py` renders your whole library headless; `compare.py` builds contact sheets against the previews. |
| `tools/bench.sh` | Measures GPU, CPU, memory and scene texture use per wallpaper, against an idle baseline; reproduces the table in the README. |
| `tests/` | Python unit tests for rotation, config migrations and the setup check: `python3 -m unittest discover -s tests`. |
| `docs/` | User documentation. |
| `packaging/aur/` | The AUR recipe (`wallforge-git`). |
| `packaging/arch-repo/` | The release recipe and the pacman repository layout published to gh-pages. |

## Running from a checkout

```bash
./wallforge.sh                                  # the app; builds the renderer on first start if cargo is installed
cd render && cargo build --release && cargo test --release
```

The app reads `~/.config/wallforge/config.json`. To try things without touching your own settings, point it at a
scratch folder: `XDG_CONFIG_HOME=/tmp/wf-test ./wallforge.sh`.

## Testing renderer changes

For an isolated compositor smoke test, build the renderer and run
`tools/smoke-wlroots.sh /path/to/wallforge-render` as a non-root user. It needs
the compositor, grim, ffmpeg, Python 3 and Mesa EGL/GLES. It starts a private headless
compositor with pixman and checks synthetic scene and software-decoded video
background layers, screenshot changes and clean SIGTERM exits. `SMOKE_COMPOSITOR`
picks `sway` (default), `labwc` or `wayfire`; CI runs all three. Set
`SMOKE_LOG_DIR` to retain screenshots and logs. It refuses to run from a
graphical session without `--force`; a disposable container is recommended.
This does not test physical displays, hardware acceleration, niri, KDE or Hyprland.

CI also compares a generated 320x180 scene against `tests/golden/scene.png`,
using Mesa llvmpipe and surfaceless EGL (no compositor). With Python Pillow and
Mesa installed, run `python tools/golden-render.py render/target/release/wallforge-render`.
The check writes the capture and, on mismatch, an amplified diff to `golden-output/`.
It allows a mean channel difference of 0.1 and at most 0.1% of pixels with any
channel differing by more than 3. Three CI-container captures were identical;
the small allowance is for Mesa rounding differences. To deliberately update the
reference after reviewing an intended rendering change, run the same command with
`--update` in an Arch container with Mesa software rendering, then review the PNG.
This synthetic test does not replace checking real wallpapers.

Run `python tools/bloom-render.py render/target/release/wallforge-render` in the same
container for generated, asset-free bloom behavior checks. Standard bloom is an
independently implemented LDR approximation, not a match for Wallpaper Engine or HDR.
The opt-in GL resource and resize check is
`WF_TEST_SURFACELESS=1 EGL_PLATFORM=surfaceless LIBGL_ALWAYS_SOFTWARE=1 cargo test --release --manifest-path render/Cargo.toml bloom_gl_tests -- --test-threads=1`;
run it in the disposable container, not in a live session.

Scene rendering is checked against real wallpapers, because that is where the surprises are. You need some scene
wallpapers installed through Steam.

```bash
cd render
python3 -I tools/batch.py --out /tmp/before            # before your change
cargo build --release
python3 -I tools/batch.py --out /tmp/after              # after
python3 -I tools/compare.py /tmp/after --before /tmp/before
```

`batch.py` renders each scene to a PNG without opening a window and sorts it into `works`, `partial` (a layer or
effect was skipped), `unsupported` or `fails`. `compare.py` puts before, after and the wallpaper's own preview side
by side, 16 wallpapers per sheet. Look at the sheets: a wallpaper can be in `works` and still look wrong.

A change is ready when:

- no wallpaper moves to a worse class and none that looked right looks worse,
- `cargo test --release` passes,
- the fix is general. Do not special-case a wallpaper id, name or file name. If a feature cannot be drawn correctly
  yet, skip it by a rule on the feature and print one `wallforge-render: note:` line.

One wallpaper at a time:

```bash
target/release/wallforge-render --bg <wallpaper folder> --silent \
    --screenshot /tmp/x.png --screenshot-size 1920x1080 --screenshot-time 2
target/release/wallforge-render --check <wallpaper folder>     # JSON report, no rendering
```

## Testing app changes

- Web wallpapers: `python3 -m wallforge.webplayer --bg <wallpaper folder> --window 960x540 --screenshot /tmp/x.png`
  opens a normal window, saves a PNG and exits.
- Import: `./wallforge.sh --import-we some-config.json --dry-run` prints what would be imported.
- Unit tests (settings, migrations, rotation; no display needed): `python3 -m unittest discover -s tests -v`.
- Lint: `ruff check wallforge tests` (rules in `pyproject.toml`).
- Both run on every push and pull request; see `.github/workflows/ci.yml`. The renderer job builds in an Arch
  container with ffmpeg, the same packages the AUR package needs.

## Style

- Python: standard library plus PyGObject; no new dependencies without a good reason. Keep user-facing text plain.
- Rust: the renderer is written densely on purpose. Match the surrounding code, keep new features in their own file
  where that is natural, and avoid new crates unless they are small and pure Rust.
- Commit messages say what changed for the user, in one line, with details below if needed.

## Legal

Do not add Wallpaper Engine's files, shaders or Workshop content to the repository, including in tests. Tests use
scenes generated by `wallforge-render --make-test-scene`.
