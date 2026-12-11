#!/usr/bin/env python3
"""Render the OmniPull SVG logo for desktop and browser-extension use."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

SIZES = (16, 32, 48, 64, 128, 256, 512)
EXTENSION_SIZES = (16, 48, 128)


def render_with_cairosvg(source: Path, destination: Path, size: int) -> bool:
    if importlib.util.find_spec("cairosvg") is None:
        return False
    import cairosvg

    cairosvg.svg2png(
        url=str(source),
        write_to=str(destination),
        output_width=size,
        output_height=size,
    )
    return True


def render_with_rsvg(source: Path, destination: Path, size: int) -> bool:
    executable = shutil.which("rsvg-convert")
    if executable is None:
        return False
    subprocess.run(
        [executable, "--width", str(size), "--height", str(size), "--output", str(destination), str(source)],
        check=True,
    )
    return True


def render_with_pillow(preview: Path, destination: Path, size: int) -> bool:
    if importlib.util.find_spec("PIL") is None:
        return False
    from PIL import Image

    with Image.open(preview) as image:
        image.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS).save(destination, format="PNG")
    return True


def build_icons(root: Path) -> list[Path]:
    source = root / "assets" / "icon.svg"
    preview = root / "assets" / "icon-preview.png"
    if not source.is_file():
        raise FileNotFoundError(f"OmniPull SVG logo not found: {source}")

    package_logo = root / "omnipull" / "assets" / "icon.svg"
    package_logo.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, package_logo)

    assets_directory = root / "assets" / "icons"
    extension_directories = (
        root / "extensions" / "chromium" / "icons",
        root / "extensions" / "firefox" / "icons",
    )
    assets_directory.mkdir(parents=True, exist_ok=True)
    for directory in extension_directories:
        directory.mkdir(parents=True, exist_ok=True)

    output_files: list[Path] = [package_logo]
    for size in SIZES:
        destination = assets_directory / f"icon-{size}.png"
        rendered = (
            render_with_cairosvg(source, destination, size)
            or render_with_rsvg(source, destination, size)
            or (preview.is_file() and render_with_pillow(preview, destination, size))
        )
        if not rendered:
            raise RuntimeError(
                "Could not render the SVG logo. Install cairosvg, rsvg-convert, or Pillow "
                "and provide assets/icon-preview.png for Pillow rendering."
            )
        output_files.append(destination)

    for size in EXTENSION_SIZES:
        source_png = assets_directory / f"icon-{size}.png"
        for directory in extension_directories:
            destination = directory / f"icon-{size}.png"
            shutil.copyfile(source_png, destination)
            output_files.append(destination)
    return output_files


def main() -> int:
    project_root = Path(__file__).resolve().parents[1]
    try:
        for path in build_icons(project_root):
            print(path.relative_to(project_root))
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"OmniPull icon generation failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
