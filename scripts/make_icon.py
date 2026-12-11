"""Render the NEURONYX logo (hexagon + node "N") into a multi-size Windows .ico for shortcuts.

    uv run python scripts/make_icon.py   ->  neuronyx/static/img/neuronyx.ico
"""

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "neuronyx" / "static" / "img" / "neuronyx.ico"
BLUE, CYAN, BRIGHT, BG = (23, 147, 209), (52, 214, 232), (63, 178, 239), (6, 8, 12)


def render(size: int = 256) -> Image.Image:
    scale = 4  # supersample for smooth edges
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    u = s / 64  # the SVG logo is drawn on a 64x64 grid
    draw.rounded_rectangle([0, 0, s - 1, s - 1], radius=int(10 * u), fill=BG)
    hexagon = [(32 * u, 6 * u), (56 * u, 19 * u), (56 * u, 45 * u), (32 * u, 58 * u), (8 * u, 45 * u), (8 * u, 19 * u)]
    draw.line(hexagon + [hexagon[0]], fill=BRIGHT, width=int(2.8 * u), joint="curve")
    draw.line([(20 * u, 44 * u), (20 * u, 20 * u), (44 * u, 44 * u), (44 * u, 20 * u)], fill=BLUE, width=int(3.8 * u), joint="curve")
    for (x, y, r, color) in ((20, 20, 3.6, CYAN), (44, 44, 3.6, CYAN), (20, 44, 2.8, BRIGHT), (44, 20, 2.8, BRIGHT), (32, 32, 2.2, (212, 219, 228))):
        draw.ellipse([(x - r) * u, (y - r) * u, (x + r) * u, (y + r) * u], fill=color)
    return img.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    render(256).save(OUT, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print(f"wrote {OUT.relative_to(ROOT)}")
