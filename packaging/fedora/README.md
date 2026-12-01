# Fedora COPR source package

This directory provides an RPM spec targeting Fedora 45 and a source-RPM
generator. It installs the native Rust renderer and GTK/libadwaita Python
application together. This is not an active COPR project and no RPM has yet
been published or signed.

## Build an SRPM from a release tag

Install rpm-build, cargo and Git, then run:

    packaging/fedora/make-srpm.sh v0.9.0

The generator archives the exact tag, records the commit SHA, vendors every
crate in the locked Rust dependency graph, and packages the sources into a
local source RPM under dist/fedora. COPR builds with Cargo --offline and
--locked, without accessing crates.io at package build time.

Once the source RPM passes a clean Fedora 45 build, upload it to a COPR
project. Before publishing it to users, install the resulting RPM in a
separate Fedora Wayland test session; run wallforge --doctor, render a real
Workshop scene and video, and verify user-daemon start/stop and upgrades.

## Dependencies and limitations

GTK4/libadwaita, PyGObject, Pillow, aiohttp, FFmpeg libraries, libva and
OpenGL/EGL are required. WebKitGTK 6 and gtk4-layer-shell are recommended
for web wallpapers. Steam and Wallpaper Engine's Workshop library and shared
assets are user-supplied; nothing from Workshop is redistributed.

GNOME Shell 51 uses the bundled extension for supported native wallpapers,
but GNOME web wallpapers remain unsupported. AUR registration and Flatpak
packaging are tracked separately in issue #6.

COPR registration, repository publication, package signing and
physical-compositor acceptance remain maintainer responsibilities. A
successful SRPM build does not establish those outcomes.
