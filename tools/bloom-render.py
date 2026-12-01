#!/usr/bin/env python3
"""Check a generated bright square's scene-level bloom using surfaceless Mesa."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image


def main():
    renderer = str(Path(sys.argv[1]).resolve())
    env = dict(os.environ, EGL_PLATFORM="surfaceless", LIBGL_ALWAYS_SOFTWARE="1")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "models").mkdir()
        (root / "materials").mkdir()
        (root / "project.json").write_text(json.dumps({
            "type": "scene", "file": "scene.json",
            "general": {"properties": {
                "on": {"value": False}, "strength": {"value": 1}, "threshold": {"value": 0.5},
            }},
        }))
        (root / "scene.json").write_text(json.dumps({
            "general": {"orthogonalprojection": {"width": 64, "height": 64}, "clearcolor": "0 0 0",
                        "bloom": {"user": "on", "value": False},
                        "bloomstrength": {"user": "strength", "value": 1},
                        "bloomthreshold": {"user": "threshold", "value": 0.5}},
            "objects": [{"id": 1, "name": "square", "image": "models/square.json",
                         "origin": "32 20 0", "size": "16 16"}],
        }))
        (root / "models/square.json").write_text('{"material":"materials/square.json"}')
        (root / "materials/square.json").write_text('{"passes":[{"shader":"solid","blending":"translucent"}]}')

        def capture(name, *props):
            out = root / (name + ".png")
            cmd = [renderer, "--bg", str(root), "--assets-dir", str(root / "no-assets"),
                   "--silent", "--screenshot", str(out), "--screenshot-size", "64x64", "--screenshot-time", "0"]
            for prop in props:
                cmd += ["--set-property", prop]
            subprocess.run(cmd, check=True, env=env)
            with Image.open(out) as image:
                return image.convert("RGBA").copy()

        off = capture("off")
        on = capture("on", "on=true", "strength=4", "threshold=0.5")
        weak = capture("weak", "on=true", "strength=1", "threshold=0.5")
        high = capture("high", "on=true", "strength=4", "threshold=1")
        zero = capture("zero", "on=true", "strength=0")
        assert off.tobytes() == zero.tobytes() == high.tobytes(), "disabled/zero/threshold-one changed"
        for image in (off, on, weak, high, zero):
            assert image.getchannel("A").getextrema() == (255, 255), "screenshot alpha must be opaque"
        # The bright object stays in the same place; bloom is intentionally
        # allowed to spill into empty pixels above it.
        for image in (off, high, zero):
            assert image.getpixel((32, 44))[0] > 240 and image.getpixel((32, 20))[0] == 0, "scene flipped vertically"
        assert off.getpixel((22, 44)) == (0, 0, 0, 255), "expected a dark neighbor"
        assert on.getpixel((22, 44))[0] > weak.getpixel((22, 44))[0] > 0, "glow or strength ineffective"
        print("PASS: bloom, orientation and screenshot opacity without assets")


if __name__ == "__main__":
    main()
