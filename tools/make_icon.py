"""Generate the Kellex Minecraft icon set from one pixel-art source.

    python tools/make_icon.py

Writes assets/kellex_minecraft.ico plus matching PNGs and an SVG for the
in-app header logo. Everything derives from the 16x16 grid below, so the
icon stays pixel-crisp at every size — nearest-neighbour upscaling is what
gives it the blocky Minecraft look rather than a blurry enlargement.

Pure stdlib: PNG is written by hand (zlib + CRC32) and the .ico is a
PNG-embedded container. No Pillow dependency, so this runs on a fresh
Windows box with nothing but Python.
"""

import binascii
import os
import struct
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "assets")

# The letter K, 16x16. '#' is block, '.' is empty.
# Two-pixel margin all round leaves room for the outline.
GRID = [
    "................",
    "................",
    "..###.....###...",
    "..###....###....",
    "..###...###.....",
    "..###..###......",
    "..###.###.......",
    "..######........",
    "..######........",
    "..###.###.......",
    "..###..###......",
    "..###...###.....",
    "..###....###....",
    "..###.....###...",
    "................",
    "................",
]

# Minecraft grass-block palette. Grass on top, dirt below, dark outline so
# the shape survives at 16px against a light or dark taskbar.
GRASS       = (124, 179,  66, 255)   # #7CB342
GRASS_DARK  = (104, 159,  56, 255)   # #689F38
DIRT        = (139,  98,  57, 255)   # #8B6239
DIRT_LIGHT  = (156, 114,  72, 255)   # #9C7248
DIRT_DARK   = (107,  74,  42, 255)   # #6B4A2A
OUTLINE     = ( 30,  20,  12, 255)   # near-black brown
EMPTY       = (  0,   0,   0,   0)

# Deterministic "texture" speckles, so every build produces the same icon.
# (row, col) pairs that get the lighter or darker dirt shade.
SPECKLE_LIGHT = {(6, 3), (8, 5), (10, 2), (12, 4), (9, 7), (11, 8)}
SPECKLE_DARK  = {(7, 4), (9, 2), (11, 3), (13, 4), (10, 9), (12, 10)}


def _filled(row, col):
    if 0 <= row < 16 and 0 <= col < 16:
        return GRID[row][col] == "#"
    return False


def build_pixels():
    """16x16 RGBA grid: the K in grass/dirt, wrapped in a dark outline."""
    out = [[EMPTY for _ in range(16)] for _ in range(16)]

    for row in range(16):
        for col in range(16):
            if not _filled(row, col):
                continue
            # Grass sits on the top few rows; dirt below, with speckles.
            if row <= 3:
                colour = GRASS
            elif row == 4:
                colour = GRASS_DARK
            elif (row, col) in SPECKLE_LIGHT:
                colour = DIRT_LIGHT
            elif (row, col) in SPECKLE_DARK:
                colour = DIRT_DARK
            else:
                colour = DIRT
            out[row][col] = colour

    # Outline every empty pixel that touches the letter (8-connected), so
    # the K reads cleanly on any background.
    for row in range(16):
        for col in range(16):
            if _filled(row, col):
                continue
            touching = any(
                _filled(row + dr, col + dc)
                for dr in (-1, 0, 1) for dc in (-1, 0, 1)
                if not (dr == 0 and dc == 0)
            )
            if touching:
                out[row][col] = OUTLINE
    return out


def scale(pixels, factor):
    """Nearest-neighbour upscale — keeps hard pixel edges."""
    size = len(pixels) * factor
    out = [[EMPTY for _ in range(size)] for _ in range(size)]
    for row in range(size):
        for col in range(size):
            out[row][col] = pixels[row // factor][col // factor]
    return out


def _chunk(tag, data):
    body = tag + data
    return (struct.pack(">I", len(data)) + body
            + struct.pack(">I", binascii.crc32(body) & 0xFFFFFFFF))


def png_bytes(pixels):
    """Encode an RGBA pixel grid as a PNG."""
    size = len(pixels)
    raw = bytearray()
    for row in pixels:
        raw.append(0)  # filter type 0 (None)
        for r, g, b, a in row:
            raw += bytes((r, g, b, a))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + _chunk(b"IEND", b""))


def ico_bytes(images):
    """Pack PNGs into a .ico. images: [(size, png_bytes), ...]"""
    count = len(images)
    header = struct.pack("<HHH", 0, 1, count)
    entries = b""
    offset = 6 + 16 * count
    for size, blob in images:
        # 0 means 256 in the ICO directory.
        dim = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32,
                               len(blob), offset)
        offset += len(blob)
    return header + entries + b"".join(blob for _size, blob in images)


def svg_text(pixels, cell=6):
    """SVG of the same art, for the in-app header logo."""
    size = len(pixels) * cell
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
             f'width="32" height="32" shape-rendering="crispEdges">']
    for row, line in enumerate(pixels):
        for col, (r, g, b, a) in enumerate(line):
            if a == 0:
                continue
            parts.append(
                f'<rect x="{col * cell}" y="{row * cell}" '
                f'width="{cell}" height="{cell}" fill="#{r:02x}{g:02x}{b:02x}"/>')
    parts.append("</svg>")
    return "".join(parts)


def main():
    os.makedirs(ASSETS, exist_ok=True)
    base = build_pixels()

    # 16 is the source; the rest are integer multiples so every pixel stays
    # a clean square.
    sizes = [(16, 1), (32, 2), (48, 3), (64, 4), (128, 8), (256, 16)]
    images = []
    for size, factor in sizes:
        blob = png_bytes(scale(base, factor))
        images.append((size, blob))
        png_path = os.path.join(ASSETS, f"kellex_mc_{size}.png")
        with open(png_path, "wb") as f:
            f.write(blob)

    ico_path = os.path.join(ASSETS, "kellex_minecraft.ico")
    with open(ico_path, "wb") as f:
        f.write(ico_bytes(images))

    svg_path = os.path.join(ASSETS, "kellex_mc.svg")
    with open(svg_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(svg_text(base) + "\n")

    print(f"Wrote {ico_path}")
    print(f"  {os.path.getsize(ico_path):,} bytes, "
          f"{len(images)} sizes: {', '.join(str(s) for s, _ in sizes)}")
    print(f"Wrote {svg_path}")
    print(f"Wrote {len(sizes)} PNGs to {ASSETS}")


if __name__ == "__main__":
    main()
