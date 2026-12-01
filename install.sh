#!/bin/bash
# Build and validate a complete candidate before replacing the installation.
# ./install.sh                 stage, build, validate, then atomically activate
# ./install.sh --from-git      use a fresh upstream checkout without changing this one
# ./install.sh --no-build      reuse only a verified, source-matched installed renderer
# ./install.sh --web-only      explicitly install without the native renderer
# ./install.sh --rollback DIR  restore a retained installation backup
# ./install.sh --recover       recover an interrupted activation
# Running processes are deliberately left alone; restart them after activation.
set -euo pipefail
command -v python3 >/dev/null && python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1 \
  || { echo 'install.sh: Python 3.11 or newer is required.' >&2; exit 1; }
here="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
exec python3 -I -B "$here/wallforge/deploy.py" --source "$here" "$@"
