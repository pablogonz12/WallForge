"""Launch and stop the wallpaper player, one process per output: wallforge-render for videos and scenes, the WebKit
player for web wallpapers, linux-wallpaperengine as a fallback when it is installed."""
from __future__ import annotations

import fcntl
import functools
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import library, paths, texpatch, webplayer

STATE = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "wallforge"

READY_TIMEOUT = 15.0

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_HELD = threading.local()


@contextmanager
def _output_lock(output: str):
    """Serialize UI workers and separate daemon/CLI processes, including nested stop/promote calls."""
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(output, threading.RLock())
    with lock:
        held = getattr(_HELD, "outputs", set())
        if output in held:
            yield
            return
        STATE.mkdir(parents=True, exist_ok=True)
        with (STATE / f"{output}.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            _HELD.outputs = held | {output}
            try:
                yield
            finally:
                _HELD.outputs = held
                fcntl.flock(handle, fcntl.LOCK_UN)


def _serialized(output_index):
    def decorate(fn):
        @functools.wraps(fn)
        def locked(*args, **kwargs):
            output = kwargs["output"] if "output" in kwargs else args[output_index]
            with _output_lock(output):
                return fn(*args, **kwargs)
        return locked
    return decorate


def _fmt(spec: dict, val) -> str:
    t = (spec.get("type") or "").lower()
    if t == "bool":
        return "true" if val in (True, 1, "1", "true", "True") else "false"
    if t == "color":
        if isinstance(val, (list, tuple)):
            return " ".join(str(v) for v in val)
        return str(val)
    return str(val)


_web_missing: str | None = None


def web_missing(*, refresh=False) -> str:
    """Empty when web wallpapers can play. The daemon may refresh capabilities."""
    global _web_missing
    if refresh or _web_missing is None:
        try:
            _web_missing = webplayer.available()
        except Exception as e:
            _web_missing = str(e) or "PyGObject"
    return _web_missing


def use_web(item: library.Item) -> bool:
    return item.kind == "web" and not item.broken and not web_missing()


def build_web_args(cfg, item: library.Item, output: str, overrides: dict | None = None) -> list[str]:
    """Command line of the WebKit player (wallforge/webplayer.py) for a web wallpaper."""
    e = cfg.data["engine"]
    props = item.properties()
    vals = dict(item.defaults())
    vals.update(cfg.values_for(item.id))
    vals.update(overrides or {})
    fps, _scale = effective(cfg)
    a = [sys.executable, "-m", "wallforge.webplayer", "--output", output, "--bg", str(item.run_dir),
         "--fps", str(fps), "--layer", e.get("layer", "background")]
    vol = cfg.volume_for(item.id)
    a += ["--volume", str(vol)] if vol else ["--silent"]
    if not e.get("disable_mouse", True):
        a.append("--mouse")
    for k, v in vals.items():
        spec = props.get(k)
        if isinstance(spec, dict) and v not in (None, ""):
            a += ["--set-property", f"{k}={_fmt(spec, v)}"]
    return a


def use_native(cfg, item: library.Item) -> bool:
    """Native renderer is on, installed, and the wallpaper is a video or a scene (scenes need the assets)."""
    if cfg.data.get("renderer") != "native" or item.broken or paths.find_render() is None:
        return False
    if item.kind == "video":
        return True
    return item.kind == "scene" and paths.find_assets(cfg.data["assets_dir"]) is not None


_ASPECT_CACHE: dict[str, float | None] = {}


def on_battery() -> bool:
    """True when a real battery reports Discharging (fake power supplies whose type is not Battery are ignored)."""
    try:
        for d in Path("/sys/class/power_supply").iterdir():
            try:
                if (d / "type").read_text().strip().lower() != "battery":
                    continue
                if (d / "status").read_text().strip().lower() == "discharging":
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def effective(cfg) -> tuple[int, int]:
    """(fps, render_scale) to use now, lowered when on battery and the setting allows it."""
    e = cfg.data["engine"]
    try:
        fps = max(1, int(e.get("fps", 30)))
    except (TypeError, ValueError):
        fps = 30
    try:
        scale = max(25, min(100, int(e.get("render_scale", 100))))
    except (TypeError, ValueError):
        scale = 100
    if e.get("reduce_on_battery", True) and on_battery():
        fps = max(15, min(fps, 30))
        scale = min(scale, 75)
    return fps, scale


def pause_for_battery(cfg) -> bool:
    """True when wallpapers should be paused because of the battery setting."""
    return bool(cfg.data["engine"].get("pause_on_battery")) and on_battery()



def wallpaper_aspect(item: library.Item) -> float | None:
    """The wallpaper's own width/height, from the scene projection or by probing the video."""
    if item.aspect:
        return item.aspect
    key = str(item.run_dir)
    if key not in _ASPECT_CACHE:
        asp = None
        if item.kind == "video" and paths.find_render():
            try:
                r = subprocess.run([str(paths.find_render()), "--check", key], capture_output=True, text=True, timeout=10)
                j = json.loads(r.stdout.strip().splitlines()[-1])
                if j.get("ok") and j.get("width") and j.get("height"):
                    asp = j["width"] / j["height"]
            except Exception:
                pass
        _ASPECT_CACHE[key] = asp
    return _ASPECT_CACHE[key]


def best_scaling(item: library.Item, output: str) -> str:
    """Auto mode: fill (crop to cover) unless the picture is much narrower than the screen (portrait), which fit keeps whole."""
    from . import monitors
    try:
        mon = next((m for m in monitors.outputs() if m["name"] == output), None)
        wp = wallpaper_aspect(item)
        if not mon or not wp or not mon.get("height"):
            return "fill"
        r = wp / (mon["width"] / mon["height"])
        return "fill" if r >= 0.7 else "fit"
    except Exception:
        return "fill"


def window_mode() -> bool:
    """True where the compositor has no wlr-layer-shell (GNOME): the renderer then runs as a window for the extension."""
    if os.environ.get("WALLFORGE_WINDOW") in ("0", "1"):
        return os.environ["WALLFORGE_WINDOW"] == "1"
    return "GNOME" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper()


def build_native_args(cfg, item: library.Item, output: str, overrides: dict | None = None) -> list[str]:
    e = cfg.data["engine"]
    scaling = e["scaling"]
    if scaling == "auto":
        scaling = best_scaling(item, output)
    elif scaling not in ("fill", "fit", "stretch"):
        scaling = "fill"
    props = item.properties()
    vals = dict(item.defaults())
    vals.update(cfg.values_for(item.id))
    vals.update(overrides or {})
    run = item.run_dir
    if item.kind == "scene":
        imgs = {k: v for k, v in vals.items() if (props.get(k) or {}).get("type") == "scenetexture"}
        if imgs:
            run = texpatch.patched_dir(item.run_dir, imgs) or item.run_dir  # None when there is no package to patch
    fps, scale = effective(cfg)
    a = [str(paths.find_render()), "--output", output, "--bg", str(run), "--scaling", scaling,
         "--fps", str(fps), "--layer", e.get("layer", "background")]
    if window_mode():
        a.append("--window")
    vol = cfg.volume_for(item.id)
    a += ["--volume", str(vol)] if vol else ["--silent"]
    if item.kind == "scene":
        a += ["--scale", str(scale)]
        a_dir = paths.find_assets(cfg.data["assets_dir"])
        if a_dir:
            a += ["--assets-dir", str(a_dir)]
        if e.get("disable_particles"):
            a.append("--disable-particles")
        # The existing battery-saving setting reduces render scale and can
        # skip the expensive bloom chain without disabling HDR tone mapping.
        if e.get("reduce_on_battery", True) and on_battery():
            a.append("--disable-bloom")
        if e.get("no_audio_processing"):
            a.append("--no-audio-processing")
        for k, v in vals.items():
            spec = props.get(k)
            if isinstance(spec, dict) and v not in (None, "") and spec.get("type") != "scenetexture":
                a += ["--set-property", f"{k}={_fmt(spec, v)}"]
    return a


def build_args(cfg, item: library.Item, output: str, overrides: dict | None = None) -> list[str]:
    e = cfg.data["engine"]
    eng = paths.find_engine(cfg.data["engine_dir"])
    if not eng:
        raise RuntimeError("linux-wallpaperengine not found")
    a_dir = paths.find_assets(cfg.data["assets_dir"])
    if not a_dir:
        raise RuntimeError("Wallpaper Engine assets not found (see Settings > Setup)")
    assets = str(a_dir)
    props = item.properties()
    vals = dict(item.defaults())  # base <- preset
    vals.update(cfg.values_for(item.id))  # <- user
    vals.update(overrides or {})
    # engine ignores image properties: bake them into a patched copy of the scene package
    imgs = {k: v for k, v in vals.items() if (props.get(k) or {}).get("type") == "scenetexture"}
    run = texpatch.patched_dir(item.run_dir, imgs) if imgs else None
    a = [str(eng), "--screen-root", output, "--bg", str(run or item.run_dir), "--assets-dir", assets,
         "--scaling", ("fill" if e["scaling"] == "auto" else e["scaling"]), "--clamp", e["clamp"], "--fps", str(e["fps"]),
         "--layer", e.get("layer", "background")]
    vol = cfg.volume_for(item.id)
    a += ["--volume", str(vol)] if vol else ["--silent"]
    for flag, key in (("--no-audio-processing", "no_audio_processing"), ("--disable-particles", "disable_particles"),
                      ("--disable-mouse", "disable_mouse"), ("--disable-parallax", "disable_parallax"),
                      ("--no-fullscreen-pause", "no_fullscreen_pause")):
        if e.get(key):
            a.append(flag)
    if e.get("fullscreen_pause_only_active") and not e.get("no_fullscreen_pause"):
        a.append("--fullscreen-pause-only-active")
    for k, v in vals.items():
        spec = props.get(k)
        if not isinstance(spec, dict) or v in (None, "") or spec.get("type") == "scenetexture":
            continue
        a += ["--set-property", f"{k}={_fmt(spec, v)}"]
    return a


def _env(eng_dir: Path):
    env = dict(os.environ)
    extra = [str(p) for p in (eng_dir / "lib", eng_dir.parent / "lwe-deps/usr/lib") if p.is_dir()]
    env["LD_LIBRARY_PATH"] = ":".join(filter(None, extra + [env.get("LD_LIBRARY_PATH", "")]))
    return env


def _pidfile(output): return STATE / f"{output}.pid"
def _marker(output): return STATE / f"{output}.kind"


def was_native(output: str) -> bool:
    try:
        return _marker(output).read_text() == "native"
    except Exception:
        return False


def _spare_file(output: str): return STATE / f"{output}.spare"


def _layer_file(output: str): return STATE / f"{output}.layer"


def _new_ready(output: str) -> Path:
    return STATE / f"{output}.ready.{uuid.uuid4().hex}"


def _drop_ready(output: str, path) -> None:
    """Delete one launch's ready file: only this output's, and only inside STATE."""
    p = Path(str(path or ""))
    if p.parent == STATE and p.name.startswith(f"{output}.ready."):
        p.unlink(missing_ok=True)


def _clear_ready(output: str) -> None:
    """Remove the canonical ready link and the launch file it points at."""
    ready = STATE / f"{output}.ready"
    if ready.is_symlink():
        _drop_ready(output, STATE / os.readlink(ready))
    ready.unlink(missing_ok=True)


def _spare_ready(f: Path, output: str) -> None:
    try:
        _drop_ready(output, json.loads(f.read_text()).get("ready"))
    except Exception:
        pass


def _point_ready(output: str, target: Path):
    """Keep the canonical reader pointed at this renderer, even before it writes its first frame."""
    ready = STATE / f"{output}.ready"
    old = os.readlink(ready) if ready.is_symlink() else ""
    tmp = STATE / f".{output}.ready.{uuid.uuid4().hex}.tmp"
    try:  # swap atomically: if this fails, the previous link (and renderer) stays as it was
        tmp.symlink_to(target.name)
        os.replace(tmp, ready)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if old.startswith(f"{output}.ready.") and Path(old).name == old and old != target.name:
        try:  # the swap is committed; a leftover file is only clutter
            (STATE / old).unlink(missing_ok=True)
        except OSError:
            pass


def current_layer(output: str) -> str:
    """The layer the visible renderer actually sits on ("bottom" or "background")."""
    try:
        return _layer_file(output).read_text().strip() or "bottom"
    except Exception:
        return "bottom"


def spare(output: str) -> dict | None:
    """The preloaded-but-hidden renderer for this output: {"id", "pid"}, if it is still alive."""
    try:
        d = json.loads(_spare_file(output).read_text())
        return d if _pid_alive(int(d["pid"])) else None
    except Exception:
        return None


def find_pids(output: str) -> list[int]:
    """Every engine process serving this output (ours or another launcher's), by /proc scan."""
    hide = {int((spare(output) or {}).get("pid", -1))}
    res = []
    for p in Path("/proc").glob("[0-9]*"):
        try:
            comm = (p / "comm").read_text()
            if not comm.startswith(("linux-wallpaper", "wallforge-rend", "wallforge-web")):
                continue
            args = (p / "cmdline").read_bytes().split(b"\0")
            for i, a in enumerate(args[:-1]):
                if a in (b"--screen-root", b"-r", b"--output") and args[i + 1].decode(errors="replace") == output:
                    if int(p.name) not in hide:
                        res.append(int(p.name))
                    break
        except Exception:
            continue
    return res


def _native_revision(args: list[str]) -> dict:
    """A spare belongs to the exact launch settings and renderer binary, not just the item id."""
    try:
        st = Path(args[0]).stat()
        binary = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]
    except OSError:
        binary = None
    return {"args": list(args), "binary": binary}


def _pid_alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        return state not in {"Z", "X"}
    except (OSError, IndexError):
        return False


def _wait_ready(output: str, ready: Path, alive) -> bool:
    deadline = time.monotonic() + READY_TIMEOUT
    while alive():
        if ready.exists():
            return True
        if time.monotonic() >= deadline:
            break
        _busy_file(output).touch()  # keep the supervisor out while a large scene is still loading
        time.sleep(0.02)
    return False


@_serialized(2)
def preload(cfg, item: library.Item, output: str) -> bool:
    """Load the wallpaper that will probably be next, on the layer below, so switching to it is one frame.

    The spare runs `--hidden` on the same layer as the visible wallpaper: it loads and renders but never presents until
    promote() signals it, so it is invisible (also to niri's blur, which samples the background layer). Costs the
    spare's VRAM until it is used.
    """
    # The spare lives on the SAME layer as the visible wallpaper (niri's blur/xray samples only `background`, so the
    # visible one must be there if the user chose it) and is started `--hidden`: it never presents until promoted.
    if window_mode():
        return False  # window mode (GNOME) has no layers
    if item.kind == "web" or not use_native(cfg, item):
        return False
    args = build_native_args(cfg, item, output)
    revision = _native_revision(args)
    cur = spare(output)
    if cur and cur.get("id") == item.id and cur.get("revision") == revision:
        return True
    stop_spare(output)
    ready = _new_ready(output)
    args += ["--hidden", "--ready-file", str(ready)]
    STATE.mkdir(parents=True, exist_ok=True)
    log = open(STATE / f"{output}.spare.log", "w")
    try:
        p = subprocess.Popen(args, cwd=str(Path(args[0]).parent), env=dict(os.environ), stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True)
    except Exception:
        return False
    finally:
        log.close()
    try:
        metadata = _spare_file(output).with_suffix(f".spare.{uuid.uuid4().hex}.tmp")
        try:
            metadata.write_text(json.dumps({"id": item.id, "pid": p.pid, "ready": str(ready), "revision": revision}))
            os.replace(metadata, _spare_file(output))
        finally:
            metadata.unlink(missing_ok=True)
    except BaseException:
        p.kill()
        p.wait()
        _drop_ready(output, ready)
        raise
    return True


def stop_spare_all():
    """Drop every preloaded wallpaper under the same output locks used by launchers."""
    for f in STATE.glob("*.spare"):
        stop_spare(f.name[: -len(".spare")])


@_serialized(0)
def stop_spare(output: str):
    sp = spare(output)
    if sp:
        try: os.kill(int(sp["pid"]), signal.SIGTERM)
        except ProcessLookupError: pass
    _spare_ready(_spare_file(output), output)
    _spare_file(output).unlink(missing_ok=True)


@_serialized(2)
def promote(cfg, item: library.Item, output: str, overrides: dict | None = None) -> bool:
    """Retire the current renderer only after a settings-matched spare presents its first frame."""
    sp = spare(output)
    if not sp or sp.get("id") != item.id:
        return False
    args = build_native_args(cfg, item, output, overrides)
    if sp.get("revision") != _native_revision(args):
        stop_spare(output)
        return False
    ready = Path(sp.get("ready") or "")
    if ready.parent != STATE or not ready.name.startswith(f"{output}.ready."):
        stop_spare(output)
        return False
    pids = find_pids(output)
    pid = int(sp["pid"])
    try:
        # A leftover file cannot acknowledge this promotion. Hidden renderers write only after presentation.
        ready.unlink(missing_ok=True)
        os.kill(pid, signal.SIGUSR1)
        if not _wait_ready(output, ready, lambda: _pid_alive(pid)):
            raise RuntimeError(f"{output}: preloaded renderer did not present a frame; kept the previous wallpaper")
        _commit_native(output, pid,
                       args[args.index("--layer") + 1] if "--layer" in args else "bottom",
                       ready, consume_spare=True)
    except BaseException:
        # The spare may have lost its metadata before the failed commit.
        # Always terminate it explicitly; never retire an old visible PID.
        if _spare_file(output).exists():
            stop_spare(output)
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            _drop_ready(output, ready)
        raise
    for old in pids:
        try: os.kill(old, signal.SIGTERM)
        except ProcessLookupError: pass
    return True


def _commit_native(output: str, pid: int, layer: str, ready: Path, *, consume_spare=False) -> None:
    """Write ownership before publishing the new ready link.

    Any error prior to that final publication restores the old pid, marker,
    layer, stopped flag and spare record. The caller then kills the candidate
    while leaving the old renderer visible. No old renderer is killed here.
    """
    files = [_pidfile(output), _marker(output), _layer_file(output), _stopped_file(output)]
    if consume_spare:
        files.append(_spare_file(output))
    original = {path: path.read_bytes() if path.exists() else None for path in files}
    try:
        _pidfile(output).write_text(str(pid))
        _marker(output).write_text("native")
        _layer_file(output).write_text(layer)
        clear_stopped(output)
        if consume_spare:
            _spare_file(output).unlink(missing_ok=True)
        # Must be LAST: _point_ready atomically publishes the new visible owner.
        _point_ready(output, ready)
    except BaseException as error:
        failed = []
        for path, data in original.items():
            try:
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(data)
            except OSError as rollback_error:
                failed.append(f"{path.name}: {rollback_error}")
        if failed:
            raise RuntimeError("Renderer ownership restoration failed: " + "; ".join(failed)) from error
        raise


def _stopped_file(output: str): return STATE / f"{output}.stopped"


def mark_stopped(output: str):
    """The user stopped this output on purpose: the session daemon must not bring it back (cleared by the next start)."""
    STATE.mkdir(parents=True, exist_ok=True)
    _stopped_file(output).touch()


def clear_stopped(output: str):
    _stopped_file(output).unlink(missing_ok=True)


def is_stopped(output: str) -> bool:
    return _stopped_file(output).exists()


def daemon_alive() -> bool:
    """The session daemon (wallforge --daemon) is running; it then owns restarting crashed wallpapers."""
    from . import daemon

    return daemon.running_pid() is not None


def alive_fast(output: str) -> bool:
    """Cheap liveness check from the pidfile (no /proc scan). Only when there is no pidfile (a renderer someone else
    started) does it scan; a dead pidfile pid means dead, even if an unrelated process happens to serve the same output."""
    try:
        pid = int(_pidfile(output).read_text())
    except (OSError, ValueError):
        return running(output) is not None
    try:
        return (Path(f"/proc/{pid}/comm").read_text().startswith(("linux-wallpaper", "wallforge-rend", "wallforge-web", "python"))
                and Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z")
    except OSError:
        return False


def visible_pid(output: str) -> int | None:
    """Pid of the renderer that is shown on this output (the pidfile one; a preloaded spare has its own file), if alive."""
    try:
        pid = int(_pidfile(output).read_text())
        if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
            return pid
    except (OSError, ValueError, IndexError):
        pass
    return None


def pausable(output: str) -> bool:
    """The visible renderer understands SIGUSR2 (native renderer) and has presented its first frame."""
    return was_native(output) and (STATE / f"{output}.ready").exists()


def running(output: str) -> int | None:
    pids = find_pids(output)
    return pids[0] if pids else None


@_serialized(0)
def stop(output: str, wait: float = 3.0):
    STATE.mkdir(parents=True, exist_ok=True)
    _busy_file(output).touch()  # outlives the call by a few seconds, so a restart-after-stop is not mistaken for a crash
    stop_spare(output)
    pids = find_pids(output)
    for pid in pids:
        try: os.kill(pid, signal.SIGTERM)
        except ProcessLookupError: pass
    end = time.time() + wait
    while time.time() < end and any(Path(f"/proc/{p}").exists() for p in pids):
        time.sleep(0.1)
    for pid in pids:
        if Path(f"/proc/{pid}").exists():
            try: os.kill(pid, signal.SIGKILL)
            except ProcessLookupError: pass
    _pidfile(output).unlink(missing_ok=True)
    _clear_ready(output)


def _busy_file(output: str): return STATE / f"{output}.busy"


def busy(output: str, grace: float = 3.0) -> bool:
    """A stop or switch is in progress on this output (or just ended): the session daemon must leave it alone."""
    try:
        return time.time() - _busy_file(output).stat().st_mtime < grace
    except OSError:
        return False


@_serialized(2)
def start(cfg, item: library.Item, output: str, overrides: dict | None = None, legacy: bool = False) -> int:
    STATE.mkdir(parents=True, exist_ok=True)
    _busy_file(output).touch()
    try:
        return _start(cfg, item, output, overrides, legacy)
    finally:
        _busy_file(output).unlink(missing_ok=True)


def _start(cfg, item: library.Item, output: str, overrides: dict | None = None, legacy: bool = False) -> int:
    # The UI, daemon, CLI restore and crash recovery all reach this path.
    # Missing WebKit or GNOME layer-shell must not silently spawn a legacy
    # renderer, replace output ownership, or retire a working wallpaper.
    if item.kind == "web" and not legacy:
        unavailable = web_missing()
        if unavailable:
            raise RuntimeError(f"Web wallpaper cannot start on this compositor: {unavailable}")
    # Switching should look like a cut, not a black frame. Instead of killing the running wallpaper first, start the
    # new one, wait for its first presented frame (the renderer touches --ready-file), and only then retire the old
    # process. Web wallpapers are the exception: two WebKit layers on one output fight, so they stop first.
    if not legacy and promote(cfg, item, output, overrides):
        return int(_pidfile(output).read_text())
    stop_spare(output)  # an unmatched or obsolete plan must not leave a hidden renderer behind
    prev = [] if legacy else [p for p in find_pids(output) if Path(f"/proc/{p}").exists()]
    web_item = use_web(item) and not legacy
    if not prev or web_item:
        stop(output)
    ready = STATE / f"{output}.ready"
    STATE.mkdir(parents=True, exist_ok=True)
    web = use_web(item) and not legacy
    native = not web and use_native(cfg, item) and not legacy
    log = open(STATE / f"{output}.log", "w")
    if web:
        ready.unlink(missing_ok=True)
        args = build_web_args(cfg, item, output, overrides)
        pkg_root = str(Path(__file__).resolve().parent.parent)
        env = dict(os.environ)
        env["PYTHONPATH"] = pkg_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        try:
            p = subprocess.Popen(args, cwd=pkg_root, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        finally:
            log.close()
        clear_stopped(output)
        _marker(output).write_text("web")
        _pidfile(output).write_text(str(p.pid))
        return p.pid
    args = build_native_args(cfg, item, output, overrides) if native else build_args(cfg, item, output, overrides)
    launch_ready = _new_ready(output) if native else None
    if native:
        args += ["--ready-file", str(launch_ready)]
    eng_dir = Path(args[0]).parent
    try:
        p = subprocess.Popen(args, cwd=str(eng_dir), env=dict(os.environ) if native else _env(eng_dir), stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True)
    finally:
        log.close()
    if prev and native:
        try:
            if not _wait_ready(output, launch_ready, lambda: p.poll() is None):
                raise RuntimeError(f"{output}: renderer did not present a frame; kept the previous wallpaper")
        except BaseException:
            if p.poll() is None:
                p.kill()
            p.wait()
            launch_ready.unlink(missing_ok=True)
            raise
    if native:
        try:
            # All ownership writes must succeed before the previous renderer
            # is retired or the canonical readiness link changes.
            _commit_native(output, p.pid,
                           args[args.index("--layer") + 1] if "--layer" in args else "bottom",
                           launch_ready)
        except BaseException:
            if p.poll() is None:
                p.kill()
            p.wait()
            launch_ready.unlink(missing_ok=True)
            raise
    else:
        ready.unlink(missing_ok=True)
        clear_stopped(output)
        _marker(output).write_text("legacy")
        _pidfile(output).write_text(str(p.pid))
        _layer_file(output).write_text("bottom")
    if prev and native:
        for q in prev:
            try: os.kill(q, signal.SIGTERM)
            except ProcessLookupError: pass
    return p.pid


def log_tail(output: str, n=40) -> str:
    try:
        return "".join((STATE / f"{output}.log").read_text(errors="replace").splitlines(True)[-n:])
    except Exception:
        return ""
