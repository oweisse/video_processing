"""Render crisp, RTL/BiDi-accurate transparent subtitle PNG overlays for FFmpeg burn-in.

Uses macOS native AppKit/CoreText (NSAttributedString + NSBitmapImageRep) when available
so Hebrew, English, and mixed Hebrew+English lines shape with native Apple BiDi and zero
extra system installs (works even when Homebrew ffmpeg is built without libass/drawtext).
"""
from __future__ import annotations

import math
import re
from pathlib import Path

from . import subs

_HEB_RE = re.compile(r"[\u0590-\u05FF]")


def has_native_renderer() -> bool:
    try:
        import AppKit  # noqa: F401
        return True
    except ImportError:
        return False


def _line_is_rtl(line: str) -> bool:
    """True if line has Hebrew letters and starts with or is predominantly Hebrew."""
    stripped = line.lstrip(" \t\"'()[]-–—0123456789.,!?:;")
    if stripped and _HEB_RE.match(stripped[0]):
        return True
    heb = len(_HEB_RE.findall(line))
    lat = len(re.findall(r"[A-Za-z]", line))
    return heb > 0 and heb >= lat


def _render_blank_png(width: int, height: int, out_path: Path) -> None:
    import AppKit

    rep = AppKit.NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, width, height, 8, 4, True, False, AppKit.NSCalibratedRGBColorSpace, 0, 0
    )
    ctx = AppKit.NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
    AppKit.NSGraphicsContext.saveGraphicsState()
    AppKit.NSGraphicsContext.setCurrentContext_(ctx)
    AppKit.NSColor.clearColor().set()
    AppKit.NSRectFill(((0, 0), (width, height)))
    AppKit.NSGraphicsContext.restoreGraphicsState()
    data = rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {})
    out_path.write_bytes(bytes(data))


def render_cue_png(
    text: str,
    width: int,
    height: int,
    out_path: Path,
    *,
    font_scale: float = 1.0,
) -> None:
    """Render one subtitle cue (1-3 lines) onto a transparent width x height PNG at bottom-center."""
    import AppKit
    import Foundation

    lines = [ln.strip() for ln in subs.wrap(text.strip()).split("\n") if ln.strip()]
    if not lines:
        _render_blank_png(width, height, out_path)
        return

    rep = AppKit.NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, width, height, 8, 4, True, False, AppKit.NSCalibratedRGBColorSpace, 0, 0
    )
    ctx = AppKit.NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
    AppKit.NSGraphicsContext.saveGraphicsState()
    AppKit.NSGraphicsContext.setCurrentContext_(ctx)

    AppKit.NSColor.clearColor().set()
    AppKit.NSRectFill(((0, 0), (width, height)))

    # Font size proportional to frame height (~4.6% of height, clamped sensibly)
    font_px = max(20.0, min(68.0, height * 0.046 * font_scale))
    font = (
        AppKit.NSFont.fontWithName_size_("HelveticaNeue-Medium", font_px)
        or AppKit.NSFont.systemFontOfSize_weight_(font_px, AppKit.NSFontWeightSemibold)
    )
    shadow = AppKit.NSShadow.alloc().init()
    shadow.setShadowOffset_((0.0, -max(1.5, font_px * 0.05)))
    shadow.setShadowBlurRadius_(max(2.0, font_px * 0.10))
    shadow.setShadowColor_(AppKit.NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.85))

    max_text_w = width * 0.86
    rendered = []
    for ln in lines:
        pstyle = AppKit.NSMutableParagraphStyle.alloc().init()
        pstyle.setAlignment_(AppKit.NSTextAlignmentCenter)
        pstyle.setLineBreakMode_(AppKit.NSLineBreakByWordWrapping)
        pstyle.setBaseWritingDirection_(
            AppKit.NSWritingDirectionRightToLeft if _line_is_rtl(ln) else AppKit.NSWritingDirectionLeftToRight
        )
        attrs = {
            AppKit.NSFontAttributeName: font,
            AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithCalibratedWhite_alpha_(0.98, 1.0),
            AppKit.NSParagraphStyleAttributeName: pstyle,
            AppKit.NSShadowAttributeName: shadow,
        }
        astr = Foundation.NSAttributedString.alloc().initWithString_attributes_(ln, attrs)
        # Measure unconstrained first, then wrap to max_text_w if needed
        rect = astr.boundingRectWithSize_options_(
            (max_text_w, height * 0.45),
            AppKit.NSStringDrawingUsesLineFragmentOrigin | AppKit.NSStringDrawingUsesFontLeading,
        )
        rendered.append((astr, math.ceil(rect.size.width), math.ceil(rect.size.height)))

    line_gap = max(4.0, font_px * 0.16)
    pad_x = max(14.0, font_px * 0.55)
    pad_y = max(8.0, font_px * 0.30)
    block_w = min(max_text_w, max(r[1] for r in rendered))
    block_h = sum(r[2] for r in rendered) + line_gap * (len(rendered) - 1)

    pill_w = block_w + pad_x * 2
    pill_h = block_h + pad_y * 2
    bottom_margin = max(24.0, height * 0.055)
    pill_x = (width - pill_w) / 2.0
    pill_y = bottom_margin  # AppKit origin is bottom-left!

    # Translucent dark rounded pill backdrop for readability over bright wedding dresses / backgrounds
    radius = max(8.0, font_px * 0.28)
    pill_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        ((pill_x, pill_y), (pill_w, pill_h)), radius, radius
    )
    AppKit.NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.66).set()
    pill_path.fill()

    # Draw lines from top of pill downward (remember AppKit Y increases upward)
    cur_top = pill_y + pill_h - pad_y
    for astr, lw, lh in rendered:
        cur_top -= lh
        draw_rect = ((pill_x + pad_x, cur_top), (block_w, lh + 2))
        astr.drawWithRect_options_(
            draw_rect,
            AppKit.NSStringDrawingUsesLineFragmentOrigin | AppKit.NSStringDrawingUsesFontLeading,
        )
        cur_top -= line_gap

    AppKit.NSGraphicsContext.restoreGraphicsState()
    data = rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {})
    out_path.write_bytes(bytes(data))


def build_burnin_concat(
    cues: list[dict],
    total_duration: float,
    width: int,
    height: int,
    work_dir: Path,
    *,
    font_scale: float = 1.0,
) -> Path | None:
    """Render subtitle cue PNGs and write an FFmpeg concat playlist covering [0, total_duration].

    Returns the path to the `.ffconcat` file, or None if there are no visible cues.
    """
    visible = [
        c for c in cues
        if (c.get("text") or "").strip()
        and float(c["end"]) > 0.0
        and float(c["start"]) < total_duration
    ]
    if not visible:
        return None
    if not has_native_renderer():
        raise RuntimeError("Native macOS AppKit renderer is unavailable for subtitle burn-in.")

    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    blank = work_dir / "blank.png"
    _render_blank_png(width, height, blank)

    entries: list[tuple[Path, float]] = []
    cursor = 0.0
    for idx, c in enumerate(sorted(visible, key=lambda x: float(x["start"]))):
        s = max(cursor, max(0.0, float(c["start"])))
        e = min(total_duration, float(c["end"]))
        if e - s < 0.04:
            continue
        if s - cursor >= 0.01:
            entries.append((blank, s - cursor))
        cue_png = work_dir / f"cue_{idx:04d}.png"
        render_cue_png(c["text"], width, height, cue_png, font_scale=font_scale)
        entries.append((cue_png, e - s))
        cursor = e

    if not entries:
        return None
    if total_duration - cursor >= 0.01:
        entries.append((blank, total_duration - cursor))
    # FFmpeg concat demuxer requires the final file to be repeated (with no duration) so its duration is respected.
    last_file = entries[-1][0]

    lines = ["ffconcat version 1.0"]
    for path, dur in entries:
        esc = str(path.resolve()).replace("'", "'\\''")
        lines.append(f"file '{esc}'")
        lines.append(f"duration {dur:.4f}")
    esc_last = str(last_file.resolve()).replace("'", "'\\''")
    lines.append(f"file '{esc_last}'")

    concat_path = work_dir / "sub_overlay.ffconcat"
    concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return concat_path
