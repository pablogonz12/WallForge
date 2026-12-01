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

A normal Flatpak build must run the finish stage. The development command
flatpak-builder --run executes inside the SDK-based builder sandbox and is NOT
proof that an installed application has the intended runtime filesystem
permissions, nor that the host Wayland compositor accepts its layer shell.

For an actual installed-app acceptance test, export to a local repository,
install it for the current user, and run its diagnostics under the GNOME
Platform runtime:

    flatpak-builder --user --force-clean --repo=flatpak-repo \
      --state-dir=.flatpak-builder \
      flatpak-build packaging/flatpak/dev.wallforge.Wallforge.json
    flatpak install --user --noninteractive flatpak-repo dev.wallforge.Wallforge
    flatpak run --user dev.wallforge.Wallforge --doctor

The normal installed Flatpak is subject to finish-args. The test can be
uninstalled without deleting its private application data:

    flatpak uninstall --user dev.wallforge.Wallforge

Use flatpak-builder --run only for developer checks of the build environment.
Neither kind of test can override niri/Sway/Hyprland's layer-shell security
restrictions.

The initial manifest source is the repository source tree for development.
Before publishing to Flathub, use a Git source pinned to an actual reviewed
commit or release tag and update the dependency generators when the Cargo
lockfile or Python requirements change.

## Steam / Workshop content access

By default the manifest grants read-only access to just two paths
beneath host XDG_DATA_HOME/Steam: the Workshop content for app 431960, and
Wallpaper Engine's shared assets. It does not grant access to the entire
Steam directory, Steam account details, ~/.steam, or the rest of your home.

If a Steam library lives on a different disk, grant only the corresponding
Workshop and asset folders, not the entire disk:

    flatpak override --user \
      --filesystem=/mnt/games/Steam/steamapps/workshop/content/431960:ro \
      --filesystem=/mnt/games/Steam/steamapps/common/wallpaper_engine/assets:ro \
      --env=WALLFORGE_STEAM=/mnt/games/Steam dev.wallforge.Wallforge

For the separate Steam Flatpak, give the relevant paths under its own data
directory, which are not shared by default:

    flatpak override --user \
      --filesystem=~/.var/app/com.valvesoftware.Steam/data/Steam/steamapps/workshop/content/431960:ro \
      --filesystem=~/.var/app/com.valvesoftware.Steam/data/Steam/steamapps/common/wallpaper_engine/assets:ro \
      --env=WALLFORGE_STEAM=~/.var/app/com.valvesoftware.Steam/data/Steam \
      dev.wallforge.Wallforge

If a Steam installation is at ~/.steam/steam, grant its specific Workshop
content and shared asset directories in the same way. Secondary libraries
listed in libraryfolders.vdf are not available without explicit grants.

Local WallForge data under ~/.var/app/dev.wallforge.Wallforge is writable,
but host Steam content stays read-only. Discover opens the public Workshop
page through the desktop portal rather than pretending to subscribe through
a Steam process not available in Flatpak. Subscribing or unsubscribing must
be done using Steam outside this app. The sandbox never stops a currently
visible wallpaper merely to attempt host Steam unsubscribe.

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
