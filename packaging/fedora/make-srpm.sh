#!/usr/bin/env bash
# Generate an offline Rust vendor snapshot from the exact release tag.
# The resulting SRPM is ready for a maintainer's COPR upload.
set -euo pipefail
repo=$(git -C "$(dirname "$0")/../.." rev-parse --show-toplevel)
tag=""
if [[ $# -ge 1 ]]; then tag="$1"; fi
out="$repo/dist/fedora"
if [[ $# -ge 2 ]]; then out="$2"; fi
if [[ ! $tag =~ ^v[0-9]+(\.[0-9]+){2}$ ]]; then
    echo 'Usage: packaging/fedora/make-srpm.sh vMAJOR.MINOR.PATCH [output-dir]' >&2
    exit 2
fi
version=$(printf '%s' "$tag" | cut -c2-)
commit=$(git -C "$repo" rev-parse --verify "refs/tags/$tag^{commit}")
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
top=$tmp/rpmbuild
mkdir -p "$top"/{SOURCES,SPECS,RPMS,SRPMS,BUILD,BUILDROOT}
spec=$repo/packaging/fedora/wallforge.spec
grep -Eq "^Version:[[:space:]]+$version\$" "$spec" || {
    echo "Spec Version does not match tag $tag; update before packaging" >&2
    exit 1
}
git -C "$repo" archive --format=tar --prefix="WallForge-$version/" "$commit" |
    gzip -9 > "$top/SOURCES/WallForge-$version.tar.gz"
printf '%s\n' "$commit" > "$top/SOURCES/wallforge-commit-$version.txt"
mkdir -p "$tmp/source"
tar -xzf "$top/SOURCES/WallForge-$version.tar.gz" -C "$tmp/source"
src=$tmp/source/WallForge-$version
cargo vendor --locked --manifest-path "$src/render/Cargo.toml" "$src/render/vendor" \
    > "$tmp/vendor-config.toml"
tar -czf "$top/SOURCES/wallforge-vendor-$version.tar.gz" -C "$src/render" vendor
cp "$spec" "$top/SPECS/wallforge.spec"
rpmbuild -bs --define "_topdir $top" "$top/SPECS/wallforge.spec"
mkdir -p "$out"
cp "$top/SRPMS/"*.src.rpm "$out/"
sha256sum "$out/"*.src.rpm
echo "Source RPM ready for COPR in $out (source commit $commit)"
