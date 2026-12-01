# Reliability repair batch: 1 December 2026

This is the original five-commit batch through `ea74ed3`. The later same-day deployment work is recorded in
[staged installation validation](staging-validation-2026-12-01.md). The remaining-work list below describes the
state at the end of this original batch, not the later branch head.

## Scope

Local development branch: `fix/reliability-20261201`.
Base: `7a058efe7aa9fc280e7bf3ae86b8ce91887def3b`.
Development checkout: `/home/pgm1207/Documents/Scripts/WallForge`.

This is an implementation and validation record, not a release announcement. The installed checkout,
its two existing edits, running wallpapers, user settings and startup ownership have not been changed.
No branch or pull request has been published. Draft scene-sound PR #40 remains separate and disabled.

## Implemented

| Area | Changes and regression coverage |
| --- | --- |
| Output enumeration | Require an active niri mode and positive logical size, including valid mode index zero. Successful empty snapshots remain authoritative; query failures are distinct. Synthetic supervisor tests cover one or all outputs disabled, retained assignments, and one restart per output on re-enable. A read-only query against the real desktop returned only its active HDMI output. |
| Apply completion | Separate `_applied_ids` state from `_on_apply_finished`. Tests extract actual constructor state, check for method shadowing, execute success/error completion, and submit the callback to real GLib without opening a window. |
| Session startup | XDG and generated compositor hooks request `--session-start`; that imports session variables and starts the user unit. The unit itself still runs `--daemon`. Missing manager/unit tests cover direct-launch fallback. Existing user startup files were not migrated in this batch. |
| UI requests | Per-item property debounce; generation guards on every asynchronous Discover result and error; worker-based library scans; bounded batches of 24 cards; stale scan/batch cancellation; malformed nested scene and preset data isolation. |
| Preload and switching | A reusable per-output next-item plan is consumed by rotation. Spare metadata records launch arguments and binary identity. Cross-process locks serialize lifecycle operations. Both cold switching and spare promotion require a fresh first-frame acknowledgement; timeout or early exit keeps the previous renderer and its state. The readiness wait is bounded at 15 seconds and keeps the supervisor busy marker fresh. |
| GL ownership | Explicit scene texture and effect-program ownership, including failed effect chains; shared targets freed once; particle VAO/VBO cleanup; final program, buffer and cache cleanup; context checks on engine/text destruction. |
| Audio reactivity | Coalesced eventfd wakeups for changed spectrum snapshots. Audio dirtiness remains pending until a successful frame and presentation remains subject to the existing frame-rate gate. Capture notifications do not wake presentation while paused or hidden. |
| Embedded video | Condition-variable suspension on presentation pause/hidden state, a media clock that excludes paused time, and stop notifications that wake parked workers. One decode already in flight can finish at the pause boundary. |
| Updates and packaging | Fresh-clone fallbacks always retain the complete previous installation. Tests recover original untracked and ignored binary data. Package builds validate and check out the requested tag; invalid tag input fails without checking out another source. Repository URLs and Arch refresh/install commands are corrected. |

## Validation

- Host Python suite: **219 tests passed**, compared with **174** on the untouched upstream baseline. No tests skipped on this host.
- Ruff 0.17.6: passed. Python compilation, shell syntax checks and `git diff --check`: passed.
- Rust release suite: **34 tests passed**, compared with **30** on the upstream baseline.
- The opt-in surfaceless EGL test was also executed with software Mesa, not merely included in the ordinary Rust run.
  It verifies deletion of textures, programs and framebuffers before names can be reused, across 24 generated-scene
  rebuild cycles spanning valid and deliberately failing effect chains. Final renderer allocations are checked after drop.
- The graphics test also uses an ffmpeg-generated embedded clip: initially paused decoding stays stopped, three
  pause/resume cycles stabilize decoded-frame counts while paused, and a parked worker can be stopped and joined.
- Audio wakeup tests cover silence to tone to silence to tone, coalescing, draining and unchanged-snapshot suppression.
  Separate clock tests verify that paused time is excluded from embedded-video playback.
- Generated-scene visual comparison: **zero differing pixels**, maximum channel delta **0**, out of 57,600 pixels.
  Explicitly disabled bloom, bloom strength/threshold, orientation and opaque screenshot alpha checks pass.
- Headless Sway smoke: generated scene and generated video both present successfully and stop cleanly.
- Additional headless Sway handoff check: a real hidden preload has no presentation acknowledgement until shown;
  the old renderer is retired only after the new acknowledgement. Missing and deliberately stalled replacements
  are cancelled while preserving the visible renderer, PID record and ready-file state.

All GL and compositor execution used a disposable, network-isolated container without the user's Wayland,
PulseAudio or GPU device mounts. Software rendering was used. The container's capability-bearing Sway executable
was copied without file capabilities for the unprivileged headless test; no host permissions were changed.

## Preserved local state and evidence

Original installed edits were backed up before implementation:

`/home/pgm1207/.local/state/wallforge/backups/pre-reliability-20261201-1451`

That directory contains the original files, a binary-capable Git patch, the installed HEAD and its status.
The installed files retain these original Git blob identities:

- `install.sh`: `1214da139de4ca54fd991c89dcef8989d5f0c924`
- `wallforge/app.py`: `796a6a8d3a498a2c477b8e66e9351298e7b306bd`

Validation logs, the one-off isolated handoff harness and a local patch bundle are retained under:

`/home/pgm1207/.local/state/wallforge/reliability-20261201`

The work remains in local commits on the development branch. The tested renderer has not been substituted for
the user's running renderer or copied into the active installation.

## Remaining work and limits

1. **Whole-install staging and activation remains unresolved.** `updater.py` still has best-effort renderer rebuild
   behavior, and `install.sh` still copies before building. A complete candidate must be built and validated before
   activation, with rollback-safe replacement and recorded app/renderer source identities. The preserved-backup
   change does not close this issue. Fresh source-install metadata and unknown-revision update reporting also remain.
2. **A shared structured capability report remains unresolved.** Sound-object accounting, particle support and
   material-less copy-pass reporting still need reconciliation between renderer checks, UI and batch tooling.
3. **Deployment and independent review remain.** No live monitor was toggled, no real user service was restarted,
   and no interactive GTK window was exercised. Read-only niri enumeration plus simulated hotplug tests are not a
   live disable/enable acceptance test. Headless Sway does not establish current Hyprland, niri, GNOME, labwc or
   Wayfire runtime compatibility. No real-GPU VRAM-growth measurement or end-to-end system-audio capture test was made.
4. Scene sound enablement remains with draft PR #40; signing and branch protection remain with the existing
   repository-governance work. This batch does not claim to resolve those independent tracks.

Do not describe this batch as a transactional updater, a completed rollout, or full closure of the original audit.
