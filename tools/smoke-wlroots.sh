#!/usr/bin/env bash
# Headless wlroots smoke test for wallforge-render's background layer surface.
# SMOKE_COMPOSITOR picks the compositor: sway (default), labwc or wayfire.
# Requires that compositor, grim, ffmpeg, python3, Mesa EGL/GLES and a built renderer.
# Usage: tools/smoke-wlroots.sh /path/to/wallforge-render [--force]
# Run as a non-root user, preferably in a disposable container. Starts its own
# compositor and never connects to the current session. --force acknowledges
# running while a graphical session is present. Set SMOKE_LOG_DIR to retain logs.
set -euo pipefail
if [[ $# -lt 1 || $# -gt 2 || ${2:-} != "${2:+--force}" ]]; then
    echo "usage: $0 /path/to/wallforge-render [--force]" >&2; exit 2
fi
if [[ -n ${WAYLAND_DISPLAY:-} || -n ${DISPLAY:-} || -n ${SWAYSOCK:-} ]]; then
    if [[ ${2:-} != --force ]]; then
        echo 'Refusing to run in a graphical session without --force.' >&2; exit 2
    fi
fi
if [[ $(id -u) == 0 ]]; then echo 'Run as a non-root user.' >&2; exit 2; fi
renderer=$(realpath "$1")
[[ -x $renderer ]] || { echo 'Renderer is not executable.' >&2; exit 2; }
comp=${SMOKE_COMPOSITOR:-sway}
case $comp in sway|labwc|wayfire) ;; *) echo "SMOKE_COMPOSITOR must be sway, labwc or wayfire" >&2; exit 2;; esac
for cmd in "$comp" grim ffmpeg python3 timeout; do command -v "$cmd" >/dev/null || { echo "Missing $cmd" >&2; exit 2; }; done
work=$(mktemp -d)
logs=${SMOKE_LOG_DIR:-$work/logs}
mkdir -p "$logs" "$work/runtime" "$work/home"
logs=$(realpath "$logs")
chmod 700 "$work/runtime"
spid= rpid=
cleanup() {
    local pid i
    for pid in $rpid $spid; do kill -TERM "$pid" 2>/dev/null || :; done
    for pid in $rpid $spid; do  # up to 5 s each to stop cleanly, then force it
        for ((i=0; i<50; i++)); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
        kill -KILL "$pid" 2>/dev/null || :
    done
    wait 2>/dev/null || :
    rm -rf "$work"
}
trap cleanup EXIT
export HOME="$work/home" XDG_CONFIG_HOME="$work/home/config" XDG_RUNTIME_DIR="$work/runtime"
export WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 WLR_RENDERER=pixman LIBGL_ALWAYS_SOFTWARE=1
unset WAYLAND_DISPLAY DISPLAY SWAYSOCK
export WLR_HEADLESS_OUTPUTS=1
case $comp in
sway)
    cat > "$work/sway.conf" <<'CONFIG'
xwayland disable
output HEADLESS-1 resolution 640x480
seat seat0 fallback true
CONFIG
    sway --unsupported-gpu -c "$work/sway.conf" -d >"$logs/sway.log" 2>&1 & spid=$! ;;
labwc)
    # labwc has no switch to turn Xwayland off; with persistence off it only listens and starts Xwayland if an X11
    # client connects, which this test never does. A forced kill can leave a stale /tmp/.X<n>-lock behind.
    mkdir -p "$work/labwc"
    printf '<?xml version="1.0"?>\n<labwc_config><core><xwaylandPersistence>no</xwaylandPersistence></core></labwc_config>\n' \
        > "$work/labwc/rc.xml"
    labwc -C "$work/labwc" -d >"$logs/labwc.log" 2>&1 & spid=$! ;;
wayfire)
    printf '[core]\nxwayland = false\nplugins = \n' > "$work/wayfire.ini"
    wayfire -c "$work/wayfire.ini" -d >"$logs/wayfire.log" 2>&1 & spid=$! ;;
esac
for ((i=0; i<100; i++)); do
    socket=$(find "$XDG_RUNTIME_DIR" -maxdepth 1 -type s -name 'wayland-*' -print -quit)
    [[ -z $socket ]] || break
    kill -0 "$spid" 2>/dev/null || { echo "$comp failed; see $logs/$comp.log" >&2; exit 1; }
    sleep 0.1
done
[[ -n ${socket:-} ]] || { echo "$comp startup timed out; see $logs/$comp.log" >&2; exit 1; }
export WAYLAND_DISPLAY=${socket##*/}
grim -o HEADLESS-1 "$logs/before.png"
"$renderer" --make-test-scene "$work/scene" >"$logs/scene-gen.log" 2>&1
ffmpeg -v error -y -f lavfi -i testsrc=size=640x480:rate=10 -t 3 -c:v mpeg4 "$work/video.mp4"
check() {
    local kind=$1 input=$2; shift 2
    "$renderer" --output HEADLESS-1 --bg "$input" --layer background --silent "$@" >"$logs/$kind.log" 2>&1 & rpid=$!
    sleep 4
    kill -0 "$rpid" 2>/dev/null || { wait "$rpid" || :; rpid=; echo "$kind exited early; see $logs/$kind.log" >&2; exit 1; }
    grim -o HEADLESS-1 "$logs/$kind.png"
    kill -TERM "$rpid"
    # A bounded wait without losing the renderer's exit status.
    for ((i=0; i<100; i++)); do kill -0 "$rpid" 2>/dev/null || break; sleep 0.1; done
    if kill -0 "$rpid" 2>/dev/null; then kill -KILL "$rpid"; wait "$rpid" || :; rpid=; echo "$kind did not stop on SIGTERM" >&2; exit 1; fi
    if ! wait "$rpid"; then rpid=; echo "$kind exited unsuccessfully on SIGTERM" >&2; exit 1; fi
    rpid=
    ffmpeg -v error -y -i "$logs/$kind.png" -f rawvideo -pix_fmt rgb24 "$work/$kind.rgb"
    python3 - "$work/before.rgb" "$work/$kind.rgb" <<'PY'
import sys
from pathlib import Path
a, b = (Path(p).read_bytes() for p in sys.argv[1:])
if not a or len(a) != len(b):
    raise SystemExit('Screenshot dimensions differ or are empty')
changed = sum(a[i:i+3] != b[i:i+3] for i in range(0, len(a), 3))
print(f'{changed}/{len(a)//3} pixels changed')
if changed < len(a) // 3 // 100:
    raise SystemExit('Less than 1% of screen changed')
PY
}
ffmpeg -v error -y -i "$logs/before.png" -f rawvideo -pix_fmt rgb24 "$work/before.rgb"
check scene "$work/scene"
check video "$work/video.mp4" --software
if [[ -n ${SMOKE_LOG_DIR:-} ]]; then
    echo "$comp headless scene and video passed. Logs: $logs"
else
    echo "$comp headless scene and video passed (temporary logs will be removed)."
fi
