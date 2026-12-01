# Flatpak build recipe (restricted preview)

WallForge ships a Flatpak manifest for building the GTK4/libadwaita interface
and the Rust renderer from source. It has **not been submitted to Flathub**.
The manifest deliberately limits host file access and does not request an
unfiltered Wayland socket.

**Important: this is not yet a universal Flatpak wallpaper player.** Starting
with Flatpak 1.16, Wayland clients have security-context metadata. niri,
Sway and Hyprland restrict the privileged layer-shell protocol to trusted
host clients. A native renderer running as this Flatpak will not receive
layer-shell on those compositors. On GNOME, the extension must run on the host
and web wallpapers do not work. KDE KWin does not currently enforce that
particular restriction, but fullscreen, frame timing, and actual hardware
acceptance are still unverified. A separate trusted host display bridge would
be required for general deployment. Do not try to bypass the compositor's
restriction by exposing an unfiltered Wayland socket.

## Build and run diagnostics

From the repository root, install Flatpak, flatpak-builder, and the GNOME 51
SDK with the Freedesktop 26.08 Rust and LLVM extensions:

    flatpak install --user flathub org.gnome.Platform//51 org.gnome.Sdk//51
    flatpak install --user flathub org.freedesktop.Sdk.Extension.rust-stable//26.08
    flatpak install --user flathub org.freedesktop.Sdk.Extension.llvm22//26.08

The committed app manifest includes pinned archive hashes for every Rust
crate in render/Cargo.lock and the pinned Python dependency sources. Rust
and Clang extensions run inside the SDK. Source fetching needs network only
in flatpak-builder's download phase; Cargo runs offline and locked.

    flatpak-builder --user --force-clean \
      --state-dir=.flatpak-builder \
      flatpak-build packaging/flatpak/dev.wallforge.Wallforge.json

The finish stage is required to apply finish-args, including read-only Steam
mounts. Running only --build-only and then invoking --run leaves these mounts
unavailable and produces misleading missing-Workshop warnings.

Run the app's setup diagnostics from the completed local build:

    flatpak-builder --run flatpak-build \
      packaging/flatpak/dev.wallforge.Wallforge.json wallforge --doctor

For isolated UI testing, substitute wallforge without --doctor. You can
also export/install a temporary local repository using --repo=flatpak-repo
and flatpak install --user, without submitting anything to Flathub.

The initial manifest source is the repository source tree for development.
Before publishing to Flathub, use a Git source pinned to an actual reviewed
commit or release tag and update the dependency generators when the Cargo
lockfile or Python requirements change.

## Steam / Workshop content access

By default the manifest grants **read-only** access to the traditional Steam
paths ~/.local/share/Steam and ~/.steam, with no blanket home permission.
It deliberately does not grant arbitrary /mnt mount points. To allow a
secondary library use a narrow override, for example:

    flatpak override --user \
      --filesystem=/mnt/games/Steam:ro \
      --env=WALLFORGE_STEAM=/mnt/games/Steam dev.wallforge.Wallforge

When using Steam's own Flatpak, additionally grant the separate Steam data
directory, which is **not** shared by default:

    flatpak override --user \
      --filesystem=~/.var/app/com.valvesoftware.Steam/data/Steam:ro \
      dev.wallforge.Wallforge

Your local WallForge app data under ~/.var/app/dev.wallforge.Wallforge is
writable, but the shared host Steam files are intentionally read-only. Thus
Discover cannot write new Workshop subscriptions into the host Steam folder.
Use Steam on the host to subscribe, or import files to the app's private
library. Wallpaper Engine's optional shared shader assets must also be
readable under an explicitly permitted Steam directory.

The host systemd user service and GNOME Shell extension are not installed
by the Flatpak recipe. They require separate host packaging. Browsing, native
scene/video rendering, and web wallpapers should not be represented as
generally supported until tested against compositor security restrictions.
The wallforge --doctor command calls out the sandbox limitation on niri, Sway
and Hyprland; missing Steam assets without a Steam installation are expected
diagnostic failures, not build failures.

## Recreate dependency sources

The cargo and Python manifests were produced using Flatpak Builder Tools
(commit 9d86d336a39b9af38b86f114b6ce5820fe260f91):

    python3 flatpak-cargo-generator.py render/Cargo.lock \
      -o packaging/flatpak/cargo-sources.json
    python3 flatpak-pip-generator.py \
      'aiohttp==3.14.3' 'Pillow==13.0.0' --runtime org.gnome.Sdk//51 \
      -o packaging/flatpak/python3-wallforge-deps
    python3 flatpak-pip-generator.py \
      'pybind11==3.0.1' --runtime org.gnome.Sdk//51 \
      -o packaging/flatpak/python3-pybind11

Do not relax the source hash checks, grant full home directory access, or
claim compatibility on sandbox-restricted compositors just to make a test run.
