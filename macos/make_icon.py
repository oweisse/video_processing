"""Build a macOS-styled squircle AppIcon.icns from a square artwork image."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

# Standard Apple macOS icon grid: 824x824 squircle centered on a 1024x1024 canvas
CANVAS = 1024
ICON_SIZE = 824
MARGIN = (CANVAS - ICON_SIZE) // 2
SQUIRCLE_EXP = 5.0


def squircle_mask(size: int, supersample: int = 4) -> Image.Image:
    n = size * supersample
    coords = np.linspace(-1.0, 1.0, n, dtype=np.float32)
    x, y = np.meshgrid(coords, coords)
    dist = np.abs(x) ** SQUIRCLE_EXP + np.abs(y) ** SQUIRCLE_EXP
    alpha = np.clip((1.0 - dist) * (n * 0.18) + 0.5, 0.0, 1.0)
    mask = Image.fromarray((alpha * 255).astype(np.uint8), mode="L")
    return mask.resize((size, size), Image.Resampling.LANCZOS)


def make_master_png(src: Path, dst: Path) -> None:
    img = Image.open(src).convert("RGBA")
    w, h = img.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    img = img.crop((left, top, left + side, top + side))
    img = img.resize((ICON_SIZE, ICON_SIZE), Image.Resampling.LANCZOS)

    mask = squircle_mask(ICON_SIZE)

    canvas = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    shadow_alpha = mask.point(lambda p: int(p * 0.36))
    shadow_layer = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 255))
    shadow_layer.putalpha(shadow_alpha)
    shadow.paste(shadow_layer, (MARGIN, MARGIN + 14), shadow_layer)
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=22))
    canvas.alpha_composite(shadow)

    framed = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    framed.paste(img, (0, 0), mask)

    rim = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (255, 255, 255, 0))
    draw = ImageDraw.Draw(rim)
    draw.rectangle([0, 0, ICON_SIZE, 2], fill=(255, 255, 255, 42))
    rim_alpha = np.minimum(np.array(rim.getchannel("A")), np.array(mask))
    rim.putalpha(Image.fromarray(rim_alpha, mode="L"))
    framed.alpha_composite(rim)

    canvas.alpha_composite(framed, (MARGIN, MARGIN))
    canvas.save(dst, format="PNG")


def build_icns(master_png: Path, icns_out: Path) -> None:
    iconset = icns_out.with_suffix(".iconset")
    if iconset.exists():
        shutil.rmtree(iconset)
    iconset.mkdir(parents=True)

    master = Image.open(master_png).convert("RGBA")
    specs = [
        (16, "icon_16x16.png"),
        (32, "icon_16x16@2x.png"),
        (32, "icon_32x32.png"),
        (64, "icon_32x32@2x.png"),
        (128, "icon_128x128.png"),
        (256, "icon_128x128@2x.png"),
        (256, "icon_256x256.png"),
        (512, "icon_256x256@2x.png"),
        (512, "icon_512x512.png"),
        (1024, "icon_512x512@2x.png"),
    ]
    for px, name in specs:
        resized = master.resize((px, px), Image.Resampling.LANCZOS)
        resized.save(iconset / name, format="PNG")

    subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(icns_out)], check=True)
    shutil.rmtree(iconset)


def main() -> None:
    here = Path(__file__).resolve().parent
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else (
        here / "icon_source.png" if (here / "icon_source.png").is_file() else here / "icon_source.jpg"
    )
    master = here / "AppIcon_1024.png"
    out = here / "AppIcon.icns"
    make_master_png(src, master)
    build_icns(master, out)
    print(f"Created {out}")


if __name__ == "__main__":
    main()
