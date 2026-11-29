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
while [ "$dest" != / ] && [ "${dest%/}" != "$dest" ]; do dest="${dest%/}"; done  # the backup is a sibling folder

# True only when everything committed (on HEAD, a branch or a tag) or edited in the copy at $1 is also upstream
# (in FETCH_HEAD). Anything that cannot be checked counts as local work, so the copy is kept.
upstream_only() {
  local refs=(--branches --tags) changes
  changes="$(git -C "$1" status --porcelain --untracked-files=no 2>/dev/null)" || return 1  # unreadable: keep it
  [ -z "$changes" ] || return 1
  # assume-unchanged and skip-worktree entries hide their edits from status: any flagged entry keeps the copy
  changes="$(git -C "$1" ls-files -v)" || return 1
  [ -z "$(printf '%s\n' "$changes" | grep -v '^H ')" ] || return 1
  git -C "$1" rev-parse -q --verify FETCH_HEAD >/dev/null || return 1
  ! git -C "$1" rev-parse -q --verify refs/stash >/dev/null || return 1
  ! git -C "$1" rev-parse -q --verify HEAD >/dev/null || refs+=(HEAD)
  [ -z "$(git -C "$1" rev-list -n 1 "${refs[@]}" --not FETCH_HEAD 2>&1)" ]
}

if [ -d "$dest/.git" ]; then
  echo "Updating $dest..."
  git -C "$dest" remote set-url origin "$REPO"
  if ! git -C "$dest" fetch -q origin "$REF" || ! git -C "$dest" merge -q --ff-only FETCH_HEAD; then
    echo "Fast-forward failed; downloading a fresh copy instead."
    git clone -q --depth 1 --branch "$REF" "$REPO" "$tmp/src"
    stamp="$(date +%Y%m%d-%H%M%S)"; old="$dest.backup-$stamp"; n=1
    while [ -e "$old" ]; do n=$((n + 1)); old="$dest.backup-$stamp-$n"; done
    mv "$dest" "$old"
    if ! mv "$tmp/src" "$dest"; then
      mv "$old" "$dest"
      echo "update.sh: could not replace $dest; it is unchanged." >&2; exit 1
    fi
    # Classify the moved copy itself, so what is checked is exactly what would be deleted.
    if upstream_only "$old"; then
      rm -rf "$old"
    else
      echo "Your local changes are kept in $old"
    fi
  fi
else
  echo "Downloading $REPO ($REF)..."
  git clone -q --depth 1 --branch "$REF" "$REPO" "$tmp/src"
  dest="$tmp/src"
fi

exec bash "$dest/install.sh" "$@"
