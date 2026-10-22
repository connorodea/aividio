"""Draw the 1024px Video Studio app icon (a white play mark on a rounded gradient tile) as a PNG.

Uses only the standard library (zlib PNG encoding) so the build needs no third-party packages."""

import struct
import sys
import zlib

SIZE = 1024
RADIUS = 220
TOP = (14, 116, 144)
BOTTOM = (8, 47, 73)


def _inside_rounded(x: int, y: int) -> bool:
    margin = 64
    lo, hi = margin, SIZE - margin
    if not (lo <= x < hi and lo <= y < hi):
        return False
    cx = min(max(x, lo + RADIUS), hi - RADIUS)
    cy = min(max(y, lo + RADIUS), hi - RADIUS)
    return (x - cx) ** 2 + (y - cy) ** 2 <= RADIUS**2


def _inside_play(x: int, y: int) -> bool:
    # Triangle pointing right, centred slightly right of middle for optical balance.
    left, right, top, bottom = 400, 700, 330, 694
    if not (left <= x <= right and top <= y <= bottom):
        return False
    half = (bottom - top) / 2
    mid = top + half
    return abs(y - mid) <= half * (right - x) / (right - left)


def render() -> bytes:
    rows = []
    for y in range(SIZE):
        t = y / (SIZE - 1)
        bg = tuple(round(TOP[i] + (BOTTOM[i] - TOP[i]) * t) for i in range(3))
        row = bytearray(b"\x00")
        for x in range(SIZE):
            if not _inside_rounded(x, y):
                row += b"\x00\x00\x00\x00"
            elif _inside_play(x, y):
                row += bytes((255, 255, 255, 255))
            else:
                row += bytes((*bg, 255))
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


if __name__ == "__main__":
    with open(sys.argv[1], "wb") as f:
        f.write(render())
