"""Generate a crisp multi-resolution Jarvis cyan arc icon (launcher/jarvis.ico)."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw


def draw_jarvis_icon(size: int = 256) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = int(size * 0.06)
    # Dark circular badge background
    draw.ellipse(
        [pad, pad, size - pad, size - pad],
        fill=(13, 18, 30, 255),
        outline=(56, 189, 248, 255),
        width=max(2, size // 28),
    )

    # Outer tech arc ring
    r1 = int(size * 0.16)
    ring_w = max(2, size // 20)
    draw.arc(
        [r1, r1, size - r1, size - r1],
        start=210,
        end=500,
        fill=(14, 165, 233, 255),
        width=ring_w,
    )

    # Inner bright cyan ring
    r2 = int(size * 0.27)
    draw.arc(
        [r2, r2, size - r2, size - r2],
        start=30,
        end=310,
        fill=(125, 211, 252, 255),
        width=max(2, size // 30),
    )

    # Central glowing core
    r3 = int(size * 0.37)
    draw.ellipse(
        [r3, r3, size - r3, size - r3],
        fill=(56, 189, 248, 255),
    )
    r4 = int(size * 0.43)
    draw.ellipse(
        [r4, r4, size - r4, size - r4],
        fill=(224, 242, 254, 255),
    )
    return img


def main() -> None:
    out_path = Path(__file__).resolve().parent / "jarvis.ico"
    base = draw_jarvis_icon(256)
    base.save(
        out_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"Generated icon: {out_path}")


if __name__ == "__main__":
    main()
