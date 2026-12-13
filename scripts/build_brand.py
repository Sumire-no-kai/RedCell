"""Write the RedCell mark files in assets/brand from one geometry.

The mark is a three-by-three matrix of outlined cells with one solid red cell: the case that blocks
a release. Two optical sizes share the layout. The 16-unit grid has heavier outlines and is drawn
for 16 and 32 px. The 24-unit grid is the master for 24 px, 48 px and larger. The PNG is rendered
from the 24-unit geometry at a whole-number scale, so every pixel is either inside or outside a
shape and needs no smoothing. Only the standard library is used.

    python scripts/build_brand.py            # rewrite the files
    python scripts/build_brand.py --check    # exit 1 if a committed file differs
"""

import argparse
import struct
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRAND = ROOT / "assets" / "brand"
NEUTRAL = (0x8A, 0x8F, 0x98)
RED = (0xE5, 0x38, 0x3B)
RED_CELL = (2, 1)  # column, row: the middle of the right column
# name: (grid units, offset of the first cell, cell, gutter, outline)
GRIDS = {"redcell-16": (16, 1, 4, 1, 1), "redcell": (24, 1, 6, 2, 1)}
PNG_SCALE = 40  # 24 units x 40 = 960 px


def _cells(grid: str):
    _, start, cell, gutter, outline = GRIDS[grid]
    for row in range(3):
        for col in range(3):
            step = cell + gutter
            yield (col, row) == RED_CELL, start + col * step, start + row * step, cell, outline


def _hex(color: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*color)


def svg(grid: str) -> str:
    outlines, solid = [], ""
    for red, x, y, cell, outline in _cells(grid):
        square = f"M{x} {y}h{cell}v{cell}h-{cell}Z"
        if red:
            solid = square
        else:
            inner = cell - 2 * outline
            outlines.append(f"{square}M{x + outline} {y + outline}v{inner}h{inner}v-{inner}Z")
    units = GRIDS[grid][0]
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {units} {units}" role="img" '
        'aria-labelledby="title"><title id="title">RedCell</title>'
        f'<path fill="{_hex(NEUTRAL)}" fill-rule="evenodd" d="{"".join(outlines)}"/>'
        f'<path fill="{_hex(RED)}" d="{solid}"/></svg>\n'
    )


def png(grid: str, scale: int) -> bytes:
    size = GRIDS[grid][0] * scale
    pixels = [[(0, 0, 0, 0)] * size for _ in range(size)]
    for red, x, y, cell, outline in _cells(grid):
        hole_x = range((x + outline) * scale, (x + cell - outline) * scale)
        hole_y = range((y + outline) * scale, (y + cell - outline) * scale)
        for py in range(y * scale, (y + cell) * scale):
            for px in range(x * scale, (x + cell) * scale):
                if red or px not in hole_x or py not in hole_y:
                    pixels[py][px] = (*(RED if red else NEUTRAL), 255)
    raw = b"".join(b"\0" + bytes(v for p in row for v in p) for row in pixels)

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def files() -> dict[str, bytes]:
    return {
        "redcell.svg": svg("redcell").encode(),
        "redcell-16.svg": svg("redcell-16").encode(),
        "redcell.png": png("redcell", PNG_SCALE),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="Compare instead of writing.")
    args = parser.parse_args()
    stale = []
    for name, data in files().items():
        path = BRAND / name
        if args.check:
            if not path.is_file() or path.read_bytes() != data:
                stale.append(name)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    if stale:
        print("Out of date, run scripts/build_brand.py: " + ", ".join(stale), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
