"""Scan Wallpaper Engine Workshop items and resolve presets."""
from __future__ import annotations

import json
import os
import re
import stat
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import paths

TYPES = ("scene", "video", "web", "application")
MAX_PROJECT_JSON_BYTES = 8 * 1024 * 1024
MAX_SCENE_JSON_BYTES = 64 * 1024 * 1024
MAX_PKG_ENTRIES = 100_000


@dataclass
class Item:
    id: str
    dir: Path
    title: str
    type: str  # scene | video | web | application | preset | unknown
    preview: Path | None
    tags: list[str] = field(default_factory=list)
    description: str = ""
    dependency: str | None = None
    preset: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)
    broken: str | None = None  # reason it cannot run
    aspect: float | None = None  # wallpaper's own aspect ratio when known (scenes)
    source: str = "Workshop"  # Workshop | Local | Lively | Wikimedia

    @property
    def source_label(self) -> str:
        """Badge text for the UI."""
        return {"Workshop": "Wallpaper Engine"}.get(self.source, self.source)

    @property
    def credit(self) -> str:
        """Attribution line for items that carry one (Wikimedia Commons)."""
        return str(self.raw.get("attribution") or "")

    # ---- resolution --------------------------------------------------------
    @property
    def is_preset(self) -> bool:
        return not self.raw.get("type") and bool(self.dependency)

    @property
    def run_dir(self) -> Path:
        """Directory the engine must be started on (presets run their base)."""
        if self.is_preset:
            return self.dir.parent / str(self.dependency)
        return self.dir

    @property
    def kind(self) -> str:
        """Effective wallpaper kind for UI filtering."""
        if self.is_preset:
            base = _load_json(self.run_dir / "project.json")
            return (_text(base.get("type")) or "unknown").lower() if isinstance(base, dict) else "unknown"
        return self.type

    @property
    def workshop_id(self) -> str | None:
        """Steam Workshop id, or None for a local project that was never published."""
        if self.id.isdigit() and self.dir.parent.name == paths.APPID:
            return self.id
        wid = str(self.raw.get("workshopid") or "")
        return wid if wid.isdigit() else None

    @property
    def ultrawide(self) -> bool:
        if any(t.lower().startswith(("ultrawide", "dual", "triple")) for t in self.tags):
            return True
        return bool(self.aspect and self.aspect >= 2.0)

    @property
    def anime(self) -> bool:
        return any(t.lower() in ("anime", "girls") for t in self.tags)

    def base_project(self) -> dict:
        return _load_json(self.run_dir / "project.json") or self.raw

    def properties(self) -> dict:
        """User-editable property definitions of the wallpaper actually run."""
        base = self.base_project()
        general = base.get("general") if isinstance(base, dict) else None
        props = general.get("properties") if isinstance(general, dict) else None
        return props if isinstance(props, dict) else {}

    def defaults(self) -> dict:
        """Property values as they would be without user changes (base ← preset)."""
        out = {}
        for key, spec in self.properties().items():
            if isinstance(spec, dict) and "value" in spec and spec.get("type") not in ("text", "group", "Text"):
                out[key] = spec["value"]
        for key, val in (self.preset or {}).items():
            if key in out and val is not None:
                out[key] = self._abs_file(key, val)
        return out

    def base_defaults(self) -> dict:
        out = {}
        for key, spec in self.properties().items():
            if isinstance(spec, dict) and "value" in spec and spec.get("type") not in ("text", "group", "Text"):
                out[key] = spec["value"]
        return out

    def _abs_file(self, key: str, val):
        spec = self.properties().get(key)
        if isinstance(spec, dict) and spec.get("type") in ("scenetexture", "file") and isinstance(val, str) and val:
            p = Path(val)
            if not p.is_absolute():
                p = self.dir / val
            return str(p) if p.exists() else ""
        return val


def _metadata_file(path: Path):
    """Open regular metadata, never a symlink or FIFO masquerading as JSON/package data."""
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _load_json(path: Path):
    try:
        stream = _metadata_file(path)
        if stream is None:
            return None
        with stream:
            if os.fstat(stream.fileno()).st_size > MAX_PROJECT_JSON_BYTES:
                return None
            data = stream.read(MAX_PROJECT_JSON_BYTES + 1)
            if len(data) > MAX_PROJECT_JSON_BYTES:
                return None
        return json.loads(data.decode("utf-8", errors="replace"))
    except Exception:
        return None


def _text(value) -> str:
    """A JSON scalar as text; lists, objects and booleans become empty."""
    return str(value) if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""


def _tags(value) -> list[str]:
    if isinstance(value, list):
        return [t for t in map(_text, value) if t]
    return [value] if isinstance(value, str) and value else []


def _inside(d: Path, p: Path) -> bool:
    """A file that, symlinks resolved, lies inside the item folder."""
    try:
        return p.is_file() and p.resolve().is_relative_to(d.resolve())
    except (OSError, ValueError):
        return False


def _preview(d: Path, value) -> Path | None:
    """The declared preview if it is a file inside the item folder, else any preview.* there."""
    p = d / (_text(value) or "preview.jpg")
    if _inside(d, p):
        return p
    return next((c for c in sorted(d.glob("preview.*")) if _inside(d, c)), None)


def _scan_dir(root: Path) -> list[Item]:
    items: list[Item] = []
    if not root.is_dir():
        return items
    for d in sorted(root.iterdir()):
        proj = d / "project.json"
        if not proj.is_file():
            continue
        raw = _load_json(proj)
        if not isinstance(raw, dict):
            continue
        try:
            items.append(_item(d, raw))
        except Exception as e:  # one odd project must not hide the rest of the library
            print(f"wallforge: skipping {d}: {e}", file=sys.stderr)
    return items


def _item(d: Path, raw: dict) -> Item:
    ptype = _text(raw.get("type")).lower()
    dep = _text(raw.get("dependency"))
    if not re.fullmatch(r"[\w-]+", dep):  # a Workshop id; never a path
        dep = ""
    if not ptype and dep:
        ptype = "preset"
    preset = raw.get("preset")
    item = Item(
        id=d.name,
        dir=d,
        title=_text(raw.get("title")) or d.name,
        type=ptype or "unknown",
        preview=_preview(d, raw.get("preview")),
        tags=_tags(raw.get("tags")),
        description=re.sub(r"<[^>]+>", "", _text(raw.get("description"))),
        dependency=dep or None,
        preset=preset if isinstance(preset, dict) else {},
        raw=raw,
        source=(_text(raw.get("source")) or "Local" if d.name.startswith("local-") and d.parent == paths.local_dir() else "Workshop"),
    )
    f = raw.get("file")
    if item.source != "Workshop" and isinstance(f, str) and not (d / f).exists():
        item.broken = f"file {f} is missing (the original may have been moved)"
    if item.is_preset and not item.run_dir.is_dir():
        item.broken = f"base wallpaper {dep} is not downloaded"
    return item


def _scene_json(run_dir: Path):
    """Read only scene.json from an archive's validated index, without reading all of scene.pkg."""
    loose = run_dir / "scene.json"
    if loose.is_file():
        # _load_json rejects symlinks and non-regular files, even when is_file follows them.
        return _load_json(loose)
    try:
        stream = _metadata_file(run_dir / "scene.pkg")
        if stream is None:
            return None
        with stream as f:
            total = os.fstat(f.fileno()).st_size

            def u32():
                data = f.read(4)
                if len(data) != 4:
                    raise ValueError("truncated package index")
                return struct.unpack("<I", data)[0]

            def string():
                n = u32()
                if n > 4096:
                    raise ValueError("implausible package path")
                data = f.read(n)
                if len(data) != n:
                    raise ValueError("truncated package path")
                return data

            if not string().startswith(b"PKGV"):
                return None
            count = u32()
            if count > MAX_PKG_ENTRIES or count > max(0, total - f.tell()) // 12:
                return None
            selected = None
            for _ in range(count):
                name = string()
                offset, size = u32(), u32()
                if name.lower() == b"scene.json":
                    selected = (offset, size)
            if selected is None:
                return None
            base = f.tell()
            offset, size = selected
            if size > MAX_SCENE_JSON_BYTES or base + offset + size > total:
                return None
            f.seek(base + offset)
            data = f.read(size)
            if len(data) != size:
                return None
            return json.loads(data)
    except Exception:
        return None


def _check_scene(item: Item):
    """Flag scenes the engine cannot load and record the scene's own aspect ratio."""
    if item.broken or item.kind != "scene":
        return
    sc = _scene_json(item.run_dir)
    if not isinstance(sc, dict):
        return
    general = sc.get("general")
    if not isinstance(general, dict):
        item.broken = "Invalid scene: general must be an object"
        return
    proj = general.get("orthogonalprojection")
    if not isinstance(proj, dict) or not sc.get("camera"):
        item.broken = "3D scene: not supported by the Linux engine"
        return
    try:
        if proj.get("auto"):
            item.aspect = None
        elif proj.get("width") and proj.get("height"):
            item.aspect = float(proj["width"]) / float(proj["height"])
    except Exception:
        pass


def scan() -> list[Item]:
    items: list[Item] = []
    seen = set()
    roots = paths.workshop_dirs() + [d / "projects/myprojects" for d in paths.we_dirs()] + [paths.local_dir()]
    for root in roots:
        for it in _scan_dir(root):
            if it.id not in seen:
                seen.add(it.id)
                items.append(it)
    for it in items:
        _check_scene(it)
    items.sort(key=lambda i: i.title.lower())
    return items


def find(item_id: str) -> Item | None:
    for it in scan():
        if it.id == item_id:
            return it
    return None
