# Source RPM for Fedora COPR. Generate the locked Cargo vendor tarball
# with make-srpm.sh; COPR builds the renderer completely offline.
%global _debugsource_packages 0

Name:           wallforge
Version:        0.9.0
Release:        1%{?dist}
Summary:        Wallpaper Engine wallpapers on Wayland
License:        MIT
URL:            https://github.com/pablogonz12/WallForge
Source0:        https://github.com/pablogonz12/WallForge/archive/refs/tags/v%{version}/WallForge-%{version}.tar.gz
Source1:        wallforge-vendor-%{version}.tar.gz
Source2:        wallforge-commit-%{version}.txt

ExclusiveArch:  x86_64 aarch64

BuildRequires:  cargo
BuildRequires:  rust
BuildRequires:  clang
BuildRequires:  clang-devel
BuildRequires:  pkgconfig
BuildRequires:  pkgconfig(libavcodec)
BuildRequires:  pkgconfig(libavformat)
BuildRequires:  pkgconfig(libavutil)
BuildRequires:  pkgconfig(libswresample)
BuildRequires:  pkgconfig(libswscale)
BuildRequires:  pkgconfig(libavfilter)
BuildRequires:  pkgconfig(libavdevice)
BuildRequires:  pkgconfig(libva)
BuildRequires:  pkgconfig(egl)
BuildRequires:  pkgconfig(glesv2)
BuildRequires:  pulseaudio-libs-devel
BuildRequires:  python3-devel

Requires:       python3
Requires:       python3-gobject
Requires:       gtk4
Requires:       libadwaita
Requires:       python3-pillow
Requires:       python3-aiohttp
Requires:       ffmpeg-free
Requires:       libva
Recommends:     webkitgtk6.0
Recommends:     gtk4-layer-shell

%description
WallForge manages Wallpaper Engine Workshop wallpapers on Wayland,
with a GTK4/libadwaita library UI and an EGL/Rust renderer for
scene and video wallpapers. Steam Workshop files are not included.

%prep
%autosetup -n WallForge-%{version}
tar -xzf %{SOURCE1} -C render
mkdir -p render/.cargo
cat > render/.cargo/config.toml <<'CARGO_CONFIG'
[source.crates-io]
replace-with = "vendored-sources"
[source.vendored-sources]
directory = "vendor"
CARGO_CONFIG

%build
# Cargo reads configuration from the working directory. Enter render so its
# source replacement points to render/vendor, not the network registry.
cd render
export CARGO_NET_OFFLINE=true
cargo build --release --locked --offline

%install
root=%{buildroot}
app=$root%{_prefix}/lib/wallforge
install -d "$app"
cp -r wallforge "$app/"
find "$app" -type d -name __pycache__ -prune -exec rm -rf {} +
commit=$(cat %{SOURCE2})
printf 'COMMIT = "%s"\n' "$commit" > "$app/wallforge/_build.py"
install -Dm755 render/target/release/wallforge-render "$app/wallforge-render"
install -d "$root%{_bindir}"
cat > "$root%{_bindir}/wallforge" <<'WALLFORGE_WRAPPER'
#!/bin/sh
exec env PYTHONPATH=/usr/lib/wallforge /usr/bin/python3 -m wallforge "$@"
WALLFORGE_WRAPPER
chmod 755 "$root%{_bindir}/wallforge"

sed 's|@EXEC@|wallforge|' data/dev.wallforge.Wallforge.desktop.in |
    install -Dm644 /dev/stdin "$root%{_datadir}/applications/dev.wallforge.Wallforge.desktop"
install -Dm644 assets/wallforge.svg "$root%{_datadir}/icons/hicolor/scalable/apps/dev.wallforge.Wallforge.svg"
install -Dm644 assets/wallforge-symbolic.svg "$root%{_datadir}/icons/hicolor/symbolic/apps/dev.wallforge.Wallforge-symbolic.svg"
for file in gnome-extension/wallforge@pgm1207.github.io/*; do
    install -Dm644 "$file" "$root%{_datadir}/gnome-shell/extensions/wallforge@pgm1207.github.io/$(basename "$file")"
done
install -Dm644 data/wallforge.service "$root%{_prefix}/lib/systemd/user/wallforge.service"

%files
%license LICENSE
%{_bindir}/wallforge
%{_prefix}/lib/wallforge/
%{_datadir}/applications/dev.wallforge.Wallforge.desktop
%{_datadir}/icons/hicolor/scalable/apps/dev.wallforge.Wallforge.svg
%{_datadir}/icons/hicolor/symbolic/apps/dev.wallforge.Wallforge-symbolic.svg
%{_datadir}/gnome-shell/extensions/wallforge@pgm1207.github.io/
%{_prefix}/lib/systemd/user/wallforge.service

%changelog
* Tue Dec 01 2026 WallForge Maintainers <pgm1207@users.noreply.github.com> - 0.9.0-1
- Initial Fedora COPR source RPM recipe with offline locked Rust dependencies
