#!/usr/bin/env python3
"""Capture and compare the generated scene using Mesa's surfaceless renderer."""
import argparse
import os
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageChops

ROOT = Path(__file__).resolve().parent.parent
REFERENCE = ROOT / "tests/golden/scene.png"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("renderer", type=Path)
    parser.add_argument("--update", action="store_true", help="replace the reference deliberately")
    parser.add_argument("--output", type=Path, default=Path("golden-output"))
    args = parser.parse_args()
    renderer = str(args.renderer.resolve())
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    actual = output / "scene.png"
    if actual == REFERENCE.resolve() and not args.update:
        raise SystemExit(f"FAIL: --output would overwrite the reference {REFERENCE}; use --update to replace it")
    env = dict(os.environ, EGL_PLATFORM="surfaceless", LIBGL_ALWAYS_SOFTWARE="1")
    with tempfile.TemporaryDirectory() as tmp:
        scene = Path(tmp) / "scene"
        subprocess.run([renderer, "--make-test-scene", str(scene)], check=True, env=env)
        subprocess.run([
            renderer, "--bg", str(scene), "--assets-dir", str(Path(tmp) / "no-assets"),
            "--silent", "--screenshot", str(actual), "--screenshot-size", "320x180",
            "--screenshot-time", "2",
        ], check=True, env=env)
    if args.update:
        REFERENCE.write_bytes(actual.read_bytes())
        print(f"Updated {REFERENCE}")
        return
    with Image.open(REFERENCE) as reference, Image.open(actual) as captured:
        reference = reference.convert("RGB")
        captured = captured.convert("RGB")
        if reference.size != captured.size:
            raise SystemExit(f"FAIL: dimensions differ: {reference.size} vs {captured.size}")
        diff = ImageChops.difference(reference, captured)
        values = diff.tobytes()
        pixels = len(values) // 3
        maximum = max(values)
        mean = sum(values) / len(values)
        bad = sum(max(values[i:i + 3]) > 3 for i in range(0, len(values), 3))
        print(f"max channel delta={maximum}, mean channel delta={mean:.4f}, "
              f"pixels above 3={bad}/{pixels}")
        if mean > 0.1 or bad > pixels * 0.001:
            diff_path = output / "scene-diff.png"
            diff.point(lambda v: min(255, v * 4)).save(diff_path)  # 4x the per-channel difference
            raise SystemExit(f"FAIL: visual regression; 4x diff: {diff_path}")
        print("PASS: visual regression check")


if __name__ == "__main__":
    main()
