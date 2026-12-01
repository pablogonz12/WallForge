# GNOME web wallpapers: design and compatibility boundary

Status: **design only**, not a working WebKit-on-GNOME implementation. The current
web player still needs zwlr_layer_shell_v1, a protocol GNOME Shell does not expose.

## Existing architecture

WallForge's bundled GNOME Shell 51 extension already recognizes renderer windows
with titles beginning @wallforge! and the monitor connector, keeps them out of
window lists, and inserts a Clutter.Clone of the window actor into the desktop,
overview, and workspace thumbnail background actors. This path is used by the
native video/scene renderer in window mode. See
gnome-extension/wallforge@pgm1207.github.io/extension.js.

The WebKitGTK web player currently opens an undecorated GTK window and anchors
it using Gtk4LayerShell on regular wlroots/KWin desktops. Its --window
option is only for previews and screenshots. Merely rendering into a normal
GTK window without a Shell extension would put that window above the desktop.

## Proposed transport and lifecycle

1. Make a distinct --gnome-window --output CONNECTOR mode of
   wallforge.webplayer. The mode creates a GTK/WebKit window, then sets the
   exact extension-recognized title @wallforge!CONNECTOR after the first
   WebKit frame has been presented. It must not invoke layer-shell.
2. Reuse the extension's monitor resolution and background Clutter.Clone
   pipeline. The extension must identify which window belongs to the target
   connector, reject unrelated windows that spoof the title, and choose the
   newest ready source when switching wallpapers.
3. Keep WebKit's backing surface producing frames after GNOME minimizes the
   source. WebKit frame throttling for occluded/minimized windows is an
   unresolved risk: test actual WebGL/video/canvas animation across desktop,
   overview, workspace changes, DPMS and lock/unlock. If throttling cannot be
   prevented without exposing a normal window, use a separate frame-stream
   bridge (PipeWire or DMA-BUF) instead.
4. Support explicit stop, restart, monitor disconnect/reconnect, audio mute,
   properties, crash recovery and permission boundaries. Prevent an untrusted
   wallpaper from spoofing a privileged extension-managed window by title;
   an application-specific private handshake is required.
5. Preserve the current layer-shell behavior for other compositors; do not
   switch to the GNOME bridge merely because GTK/WebKit libraries exist.

## Acceptance test before declaring support

On an isolated GNOME Shell 51 Wayland session, apply one HTML/CSS animation,
one WebGL/canvas wallpaper and one wallpaper with embedded video to the desktop.
Capture frames before/after at least ten seconds of animation, during overview
and after workspace/monitor switching. Also compare each rendered wallpaper
against that wallpaper's own supplied preview (with documented animation
phase / cropping tolerances), not merely against a blank desktop, before
claiming image fidelity. Then test pause, stop, repeat apply,
mute and multi-output disconnect/reconnect. Check that no wallpaper appears
as a normal task/window and that GNOME does not crash when WebKit exits abruptly.

Until acceptance passes, webplayer.available() returns an explicit GNOME
limitation and the normal UI does not attempt layer-shell playback. The
existing windowed screenshot route remains supported for previews.

Scope note: this is the design alternative explicitly requested in issue #12.
It documents a viable path and open risks but does not claim the feature works
or that a package install can make it work.
