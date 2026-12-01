# Hyprland 0.57.2 acceptance report

Tested on **2026-12-01**, in a disposable Arch Linux container with a
Hyprland 0.57.2 compositor nested under a **niri Wayland parent**. This is a
functional compositor-integration test, not a claim of physical Hyprland
dual-monitor operation or pixel-perfect screenshot parity.

## Environment

- Hyprland 0.57.2, commit 11cbc6c577b84ffb1edf4df3fc5b6128c3ae6947
- Aquamarine 0.16.0, Wayland nested display backend with GBM allocator
- Host GPU: AMD Radeon RX 9070 (Navi 48), /dev/dri/renderD128 mounted inside
  the container. LIBGL_ALWAYS_SOFTWARE=1 and --software were used, so this
  test does not establish hardware decode or GPU acceleration performance
- WallForge managed build: dc96c8607b40a43161f3a0213500d4da7e10089d
- Docker --network none, --cap-drop ALL, --security-opt no-new-privileges,
  a disposable home, and only a read-only copy of the native app and Steam
  content. The active niri configuration and wallpapers were never changed

## Two-display scene and video results

| Output | Backend | Size | Wallpaper | Renderer submission and lifecycle |
|---|---|---:|---|---|
| WAYLAND-1 | nested Wayland | 1280x2094 | Generated multilayer scene with two effects | Renderer first-frame ACK, mapped WallForge background layer, 2 submitted frames reported before clean SIGTERM |
| WF-AUX | virtual headless | 1920x1080 | Generated MPEG4 test video, 320x180 at 12fps | Renderer first-frame ACK, mapped WallForge background layer, 42 submitted frames reported before clean SIGTERM |

The compositor API (hyprctl -j monitors) listed both outputs and identified
their respective wayland and headless backends. hyprctl -j layers
reported one mapped layer-shell surface with namespace wallforge on each
output. The renderer wrote readiness markers after rendering/submitting
frames and both processes exited cleanly. These observations do **not** prove
that the compositor actually displayed each frame, which would require
independent presentation-feedback or capture.

The installed wallforge --doctor recognized Hyprland on Wayland,
GTK/libadwaita, the validated app/renderer install, Wallpaper Engine assets
and the Workshop library (122 installed wallpapers). It reported no
problems and six warnings, all related to the disposable session having
no user daemon, autostart config, or user settings.

### Limitations

grim screenshot capture timed out through the nested compositor's
screencopy protocol. Therefore this test does not verify the actual decoded
picture at the pixel level, nor direct scanout, DPMS transitions, real
multi-monitor hotplug, HDR display metadata, fullscreen pause behavior,
or hardware decode throughput. Two outputs were virtual, not two physical
connected monitors. These limitations require a separate physical Hyprland
session for full platform certification.

To reproduce, run Hyprland as a nested Wayland compositor, use
hyprctl output create headless WF-AUX, launch wallforge-render with
one scene and one video pinned to their output names, wait for ready-file
ACKs, and verify both surfaces under hyprctl -j layers. Only use temporary
content and isolated Wayland sockets; do not change the host niri monitors.
