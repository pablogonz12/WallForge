#!/bin/bash
# Download and install a validated candidate without modifying the live checkout.
# Options pass through to install.sh. Local files remain in the retained backup.
set -euo pipefail
REPO="${WALLFORGE_REPO:-https://github.com/pablogonz12/WallForge}"
REF="${WALLFORGE_REF:-main}"
command -v git >/dev/null || { echo 'update.sh: git is required.' >&2; exit 1; }
case "$REF" in ''|-*) echo 'update.sh: invalid source reference.' >&2; exit 2;; esac
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
# Never fetch, merge, reset or build inside the live installation.
git clone -q --depth 1 --branch "$REF" -- "$REPO" "$tmp/src"
# Refuse old, in-place installers rather than silently downgrading the safety contract.
[ -f "$tmp/src/wallforge/deploy.py" ] || { echo 'update.sh: this revision does not support staged installation.' >&2; exit 1; }
# Do not exec: the EXIT trap must still remove the disposable downloaded source.
bash "$tmp/src/install.sh" "$@"
