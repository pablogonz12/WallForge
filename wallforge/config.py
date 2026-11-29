"""Persistent settings (~/.config/wallforge/config.json)."""
from __future__ import annotations

import copy
import fcntl
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "wallforge"
CONFIG_FILE = CONFIG_DIR / "config.json"
_output_mutex = threading.RLock()
_lock_state = threading.local()


@contextmanager
def output_lock():
    """Serialize config read/modify/write across threads and processes, including nested saves."""
    with _output_mutex:
        if getattr(_lock_state, "held", False):
            yield
            return
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_DIR / "config.lock", "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            _lock_state.held = True
            try:
                yield
            finally:
                _lock_state.held = False
                fcntl.flock(fh, fcntl.LOCK_UN)

DEFAULTS = {
    "version": 6,
    "engine_dir": "",  # empty -> auto-detect
    "renderer": "native",  # native (wallforge-render, used where it can) | legacy (linux-wallpaperengine only)
    "assets_dir": "",  # empty -> auto (own download, then Steam)
    "palette_backend": "auto",  # auto|noctalia|matugen|wallust|pywal|custom|none
    "palette_command": "",  # custom: shell command, {image} is replaced
    "show_anime": False,
    "ultrawide_on_16_9": True,  # allow ultrawide wallpapers on 16:9 screens (cropped to fill)
    "safe_content": True,  # Discover hides Mature/Questionable
    "autostart": True,  # start the session daemon at login (systemd user unit, XDG autostart, niri spawn-at-startup)
    "niri_overview_backdrop": True,  # niri only: show the wallpaper behind the overview, not inside each workspace
    "rotate_minutes": 0,  # change the wallpaper every N minutes, 0 = never
    "rotate_shuffle": True,  # pick at random instead of the next wallpaper in the library
    "rotate_favorites": False,  # rotate only through favourites
    "rotate_per_output": True,  # each screen gets its own pick
    "last_rotate": 0,  # unix time of the last automatic change
    "check_updates": True,
    "auto_update": True,
    "last_update_check": 0,
    "window": {"w": 1280, "h": 800},
    "engine": {
        "scaling": "auto",  # auto (best fit per wallpaper and screen) | fill (crop) | fit | stretch | default
        "clamp": "clamp",  # clamp|border|repeat
        "fps": 30,
        "render_scale": 100,  # render resolution in percent, 25..100
        "reduce_on_battery": True,  # lower fps and resolution while on battery
        "pause_on_battery": False,  # stop wallpapers (and do not restart them) while on battery
        "layer": "background",  # background|bottom (background is what niri's blur/xray and backdrop sample)
        "silent": False,
        "volume": 100,
        "pause_when_covered": True,  # pause a wallpaper while a fullscreen window covers its screen (niri)
        "preload_next": True,  # keep the next wallpaper loaded on the layer below, so switching is instant
        "no_audio_processing": False,
        "disable_particles": False,
        "disable_mouse": True,
        "disable_parallax": False,
        "no_fullscreen_pause": False,
        "fullscreen_pause_only_active": True,
    },
    "outputs": {},  # connector -> {"id": item id, "ident": "make|model|serial"}
    "displaced_outputs": [],  # assignments whose connector is occupied by a different monitor
    "values": {},  # item id -> {property: value} user overrides
    "volumes": {},  # item id -> 0..100, the wallpaper's own volume (scaled by the global one)
    "favorites": [],
    "tags_seen": [],
}


def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in ("outputs", "values", "volumes"):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self):
        self.data = copy.deepcopy(DEFAULTS)
        self.load()

    def load(self):
        try:
            with open(CONFIG_FILE, encoding="utf-8") as fh:
                raw = json.load(fh)
            self.data = _merge(DEFAULTS, raw)
            ver = raw.get("version", 1)
            # an unreadable version is treated as current: better than migrating settings on a guess
            self.data["version"] = ver if isinstance(ver, int) and not isinstance(ver, bool) else DEFAULTS["version"]
        except FileNotFoundError:
            self.data = _merge(DEFAULTS, {})
        except Exception:
            self.data = _merge(DEFAULTS, {})
        self._output_snapshot = self._output_state()
        if self.data.get("version", 1) < 2:  # v2: crop ("fill") became the default scaling
            if self.data["engine"].get("scaling") == "default":
                self.data["engine"]["scaling"] = "fill"
            self.data["version"] = 2
            self.save()
        if self.data.get("version", 1) < 3:  # v3: "auto" became the default scaling; move users still on the old default
            if self.data["engine"].get("scaling") == "fill":
                self.data["engine"]["scaling"] = "auto"
            self.data["version"] = 3
            self.save()
        if self.data.get("version", 1) < 4:  # v4: ultrawide wallpapers are allowed on 16:9 screens (cropped)
            self.data["ultrawide_on_16_9"] = True
            self.data["version"] = 4
            self.save()
        if self.data.get("version", 1) < 5:  # v5: render scale and battery saving; the new engine keys come from defaults
            self.data["version"] = 5
            self.save()
        if self.data.get("version", 1) < 6:  # v6: the login daemon; anyone with saved wallpapers gets it on
            if self.data.get("outputs"):
                self.data["autostart"] = True
            self.data["version"] = 6
            self.save()

    def _output_state(self):
        return copy.deepcopy((self.data.get("outputs", {}), self.data.get("displaced_outputs", [])))

    def save(self):
        with output_lock():
            self._save_locked()

    def _save_locked(self):
        # A settings-only save from a long-lived window must not undo daemon
        # re-keying. Explicit changes to either field write the pair as a unit.
        if self._output_state() == self._output_snapshot:
            try:
                with open(CONFIG_FILE, encoding="utf-8") as fh:
                    latest = json.load(fh)
                if isinstance(latest, dict):
                    self.data["outputs"] = latest.get("outputs", {})
                    self.data["displaced_outputs"] = latest.get("displaced_outputs", [])
            except (OSError, ValueError):
                pass
        self._write()

    def _write(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=CONFIG_DIR, prefix="config.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2, sort_keys=True)
            os.replace(tmp, CONFIG_FILE)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        self._output_snapshot = self._output_state()

    def update_outputs(self, assignments: dict, live: list[dict]):
        """Save an apply using fresh output state, without replacing other window settings."""
        from .daemon import resolve_state

        with output_lock():
            fresh = Config()
            _, outputs, displaced = resolve_state(fresh.data.get("outputs", {}),
                                                  fresh.data.get("displaced_outputs", []), live)
            outputs.update(assignments)
            previous = (self.data.get("outputs", {}), self.data.get("displaced_outputs", []))
            self.data["outputs"] = outputs
            self.data["displaced_outputs"] = displaced
            try:
                self._write()
            except BaseException:  # a failed write must not be saved later by an unrelated save()
                self.data["outputs"], self.data["displaced_outputs"] = previous
                raise

    # convenience
    def values_for(self, item_id: str) -> dict:
        return self.data["values"].get(item_id, {})

    def set_value(self, item_id: str, key: str, value):
        self.data["values"].setdefault(item_id, {})[key] = value

    def reset_values(self, item_id: str):
        self.data["values"].pop(item_id, None)
        self.data["volumes"].pop(item_id, None)

    def volume_for(self, item_id: str) -> int:
        """Effective volume 0..100: the global volume scaled by the wallpaper's own; 0 when muted."""
        e = self.data["engine"]
        if e.get("silent"):
            return 0
        try:
            own = max(0, min(100, int(self.data["volumes"].get(item_id, 100))))
            return round(max(0, min(100, int(e.get("volume", 100)))) * own / 100)
        except (TypeError, ValueError):
            return int(e.get("volume", 100))
