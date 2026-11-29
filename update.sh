#!/bin/bash
# update.sh — update an installed WallForge to the latest main, in one line:
#
#   curl -fsSL https://raw.githubusercontent.com/pgm1207/WallForge/main/update.sh | bash
#
# Downloads the current main branch into a temporary folder, installs it over ~/.local/opt/wallforge (rebuilding the
# native renderer) and restarts a running session. Options pass through to install.sh, e.g.
#   curl -fsSL .../update.sh | bash -s -- --no-build
set -euo pipefail
REPO="${WALLFORGE_REPO:-https://github.com/pgm1207/WallForge}"
REF="${WALLFORGE_REF:-main}"

if ! command -v git >/dev/null; then
  echo "update.sh: git is required (it fetches the source)." >&2; exit 1
fi
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# The installed copy keeps its own .git so updates are small; clone or fetch that, and fall back to a fresh clone.
dest="${WALLFORGE_PREFIX:-$HOME/.local/opt/wallforge}"
if [ -d "$dest/.git" ]; then
  echo "Updating $dest..."
  git -C "$dest" remote set-url origin "$REPO"
  if ! git -C "$dest" fetch -q origin "$REF" || ! git -C "$dest" merge -q --ff-only FETCH_HEAD; then
    echo "Fast-forward failed; downloading a fresh copy instead."
    git clone -q --depth 1 --branch "$REF" "$REPO" "$tmp/src"
    # Edited files or commits that are not upstream are moved aside, never deleted.
    local_work=""
    if [ -n "$(git -C "$dest" status --porcelain --untracked-files=no 2>/dev/null)" ]; then
      local_work=1
    elif git -C "$dest" rev-parse -q --verify HEAD >/dev/null && git -C "$dest" rev-parse -q --verify FETCH_HEAD >/dev/null \
        && [ -n "$(git -C "$dest" rev-list -n 1 HEAD --not FETCH_HEAD)" ]; then
      local_work=1
    fi
    old="$dest.backup-$(date +%Y%m%d-%H%M%S)"
    mv "$dest" "$old"
    if ! mv "$tmp/src" "$dest"; then
      mv "$old" "$dest"
      echo "update.sh: could not replace $dest; it is unchanged." >&2; exit 1
    fi
    if [ -n "$local_work" ]; then
      echo "Your local changes are kept in $old"
    else
      rm -rf "$old"
    fi
  fi
else
  echo "Downloading $REPO ($REF)..."
  git clone -q --depth 1 --branch "$REF" "$REPO" "$tmp/src"
  dest="$tmp/src"
fi

exec bash "$dest/install.sh" "$@"
