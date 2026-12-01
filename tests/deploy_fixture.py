"""Small executable source tree and fake compiler for isolated deployment tests."""
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

RENDERER = '''#!/usr/bin/env python3
import json, os, pathlib, sys
# Native fixture version: {version}
if os.environ.get("FAKE_PROBE_FAIL") == "1":
    sys.exit(7)
if "--make-test-scene" in sys.argv:
    pathlib.Path(sys.argv[sys.argv.index("--make-test-scene") + 1]).mkdir()
elif "--check" in sys.argv:
    print(json.dumps({{"ok": True, "type": "scene"}}))
else:
    sys.exit(2)
'''


def make_source(root):
    root.mkdir(parents=True, exist_ok=True)
    for name in ("wallforge", "assets", "data", "render/src"):
        (root / name).mkdir(parents=True, exist_ok=True)
    for name in ("__init__", "config", "paths", "updater", "engine", "daemon"):
        (root / "wallforge" / (name + ".py")).write_text("")
    (root / "wallforge/release.txt").write_text("v1\n")
    (root / "render/src/main.rs").write_text("fn main() {}\n")
    (root / "render/Cargo.toml").write_text('[package]\nname="fixture"\nversion="0.1.0"\n')
    (root / "render/Cargo.lock").write_text("version = 4\n")
    (root / "wallforge.sh").write_text('#!/bin/sh\nexit 0\n')
    (root / "wallforge.sh").chmod(0o755)
    (root / "data/dev.wallforge.Wallforge.desktop.in").write_text('[Desktop Entry]\nType=Application\nName=WallForge\nExec=@EXEC@\n')
    for name in ("wallforge.svg", "wallforge-symbolic.svg"):
        (root / "assets" / name).write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    for name in ("install.sh", "update.sh", "wallforge/deploy.py"):
        shutil.copy2(ROOT / name, root / name)
    return root


def compiler(tools):
    tools.mkdir(parents=True, exist_ok=True)
    code = '''#!/usr/bin/env python3
import os, pathlib, sys
if os.environ.get("FAKE_BUILD_FAIL") == "1":
    print("deliberate compiler failure")
    sys.exit(41)
args = sys.argv
assert "--locked" in args and "--release" in args
path = pathlib.Path(args[args.index("--target-dir") + 1]) / "release/wallforge-render"
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(RENDERER.format(version=os.environ.get("FAKE_RENDER_VERSION", "1")))
path.chmod(0o755)
'''.replace("RENDERER", repr(RENDERER))
    path = tools / "cargo"
    path.write_text(code)
    path.chmod(0o755)
    return str(tools) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin")
