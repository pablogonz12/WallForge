#!/usr/bin/env python3
"""Validate half-float HDR output and bloom/tonemap with an isolated test scene."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: python tools/hdr-render.py /path/to/wallforge-render")
    binary = str(Path(sys.argv[1]).resolve())
    env = dict(os.environ, EGL_PLATFORM="surfaceless", LIBGL_ALWAYS_SOFTWARE="1")
    with tempfile.TemporaryDirectory(prefix="wallforge-hdr-") as temp:
        scene = Path(temp) / "scene"
        scene.mkdir()
        (scene / "project.json").write_text(json.dumps({"type": "scene", "file": "scene.json"}))

        def capture(name, *, hdr, bloom=False, strength=0.0, threshold=0.8, disable_bloom=False):
            payload = {"general": {
                "orthogonalprojection": {"width": 64, "height": 64},
                "clearcolor": "2 0.4 0.1", "hdr": hdr, "bloom": bloom,
                "bloomstrength": 0, "bloomhdrstrength": strength,
                "bloomhdrthreshold": threshold,
            }, "objects": []}
            (scene / "scene.json").write_text(json.dumps(payload))
            path = Path(temp) / (name + ".png")
            args = [
                binary, "--bg", str(scene), "--assets-dir", str(scene / "no-assets"),
                "--silent", "--screenshot", str(path), "--screenshot-size", "64x64",
                "--screenshot-time", "0",
            ]
            if disable_bloom:
                args.append("--disable-bloom")
            run = subprocess.run(args, env=env, capture_output=True, text=True, timeout=35)
            if run.returncode != 0:
                raise AssertionError(f"{name} failed: {run.stderr[-2000:]}")
            with Image.open(path) as img:
                assert img.getchannel("A").getextrema() == (255, 255)
                return img.convert("RGB").getpixel((32, 32)), run.stderr

        ldr, _ = capture("ldr", hdr=False)
        hdr, report = capture("hdr", hdr=True)
        bloom, _ = capture("hdr-bloom", hdr=True, bloom=True, strength=2.0)
        reduced, _ = capture("hdr-disabled-bloom", hdr=True, bloom=True, strength=2.0, disable_bloom=True)
        assert reduced == hdr, "power saving should skip bloom, not HDR tone mapping"
        print("LDR_RGB", ldr, "HDR_RGB", hdr, "HDR_BLOOM_RGB", bloom, flush=True)
        if "HDR framebuffer unavailable" in report:
            print("HDR framebuffer unsupported: LDR fallback active", flush=True)
            assert hdr == ldr, "downgrade must not produce unknown colors"
        else:
            assert ldr[0] == 255, ldr
            assert 145 < hdr[0] < 255 and hdr[0] > hdr[1] > hdr[2] > 0, hdr
            assert all(x >= y for x, y in zip(bloom, hdr)), (bloom, hdr)
            assert any(x > y + 3 for x, y in zip(bloom, hdr)), (bloom, hdr)
        print("PASS: half-float HDR, SDR tone-map and bright bloom", flush=True)


if __name__ == "__main__":
    main()
