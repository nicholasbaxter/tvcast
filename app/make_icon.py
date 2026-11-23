#!/usr/bin/env python3
"""Draws the tvcast app icon (1024x1024 PNG) with no dependencies.

A dark TV with a glowing screen and a play button, on a sunset-gradient tile
sized to the macOS Big Sur icon grid (824px tile, 100px margin).
"""
import math
import struct
import sys
import zlib

N = 1024


def clamp(x, lo=0.0, hi=1.0):
    return lo if x < lo else hi if x > hi else x


def smooth(e0, e1, x):
    t = clamp((x - e0) / (e1 - e0))
    return t * t * (3 - 2 * t)


def lerp(a, b, t):
    return tuple(x + (y - x) * t for x, y in zip(a, b))


def ramp(stops, t):
    """Colour along a list of (position, rgb) stops."""
    t = clamp(t)
    for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
        if t <= p1:
            return lerp(c0, c1, (t - p0) / (p1 - p0))
    return stops[-1][1]


def hexrgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def sd_rrect(px, py, cx, cy, hw, hh, r):
    qx, qy = abs(px - cx) - hw + r, abs(py - cy) - hh + r
    return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - r


def make_sd_tri(a, b, c):
    """Exact signed distance to a triangle (negative inside)."""
    def sd(px, py):
        best, sgn = 1e18, 1.0
        inside = True
        for (x1, y1), (x2, y2) in ((a, b), (b, c), (c, a)):
            ex, ey = x2 - x1, y2 - y1
            vx, vy = px - x1, py - y1
            h = clamp((vx * ex + vy * ey) / (ex * ex + ey * ey))
            dx, dy = vx - ex * h, vy - ey * h
            best = min(best, dx * dx + dy * dy)
            if ex * vy - ey * vx < 0:
                inside = False
        d = math.sqrt(best)
        return -d if inside else d
    return sd


def over(dst, rgb, a):
    if a <= 0:
        return dst
    r, g, b, da = dst
    oa = a + da * (1 - a)
    if oa <= 0:
        return (0, 0, 0, 0)
    mix = lambda s, d: (s * a + d * da * (1 - a)) / oa
    return (mix(rgb[0], r), mix(rgb[1], g), mix(rgb[2], b), oa)


# ---- layout -------------------------------------------------------------
TILE = (512, 512, 412, 412, 185)          # cx, cy, half-w, half-h, radius
TV = (512, 468, 318, 214, 58)             # TV body
SCREEN = (512, 468, 288, 184, 34)         # screen inside the bezel
NECK = (512, 706, 46, 30, 6)
BASE = (512, 744, 168, 18, 18)

TILE_STOPS = [(0.0, hexrgb("#FFB347")), (0.45, hexrgb("#FF5E7E")), (1.0, hexrgb("#7A3CFF"))]
SCREEN_STOPS = [(0.0, hexrgb("#7FF0FF")), (0.55, hexrgb("#3A8DFF")), (1.0, hexrgb("#2A2FC9"))]
BODY_TOP, BODY_BOTTOM = hexrgb("#3B3B4A"), hexrgb("#14141B")
WHITE = (255, 255, 255)

# Play triangle, centred optically (nudged right), with rounded corners.
PLAY_R = 26                                 # corner rounding
_cx, _cy, _s = 524, 468, 96 - PLAY_R
PLAY = make_sd_tri((_cx - 0.5 * _s, _cy - 0.866 * _s), (_cx + _s, _cy), (_cx - 0.5 * _s, _cy + 0.866 * _s))
PLAY_BOX = (_cx - 80, _cy - 120, _cx + 130, _cy + 120)


def pixel(px, py):
    c = (0.0, 0.0, 0.0, 0.0)

    # Drop shadow beneath the tile.
    sh = sd_rrect(px, py, TILE[0], TILE[1] + 14, *TILE[2:])
    if sh < 40:
        c = over(c, (20, 10, 40), 0.32 * clamp((40 - sh) / 60) ** 2)

    tile = sd_rrect(px, py, *TILE)
    cov = clamp(0.5 - tile)
    if cov <= 0:
        return c

    # Tile: diagonal sunset gradient plus a soft light from the top-left.
    t = clamp(((px - 100) * 0.55 + (py - 100)) / (824 * 1.55))
    rgb = ramp(TILE_STOPS, t)
    glow = 0.22 * clamp(1 - math.hypot(px - 260, py - 170) / 620) ** 1.5
    rgb = lerp(rgb, WHITE, glow)

    # Soft shadow the TV casts onto the tile.
    tsh = sd_rrect(px, py, TV[0], TV[1] + 40, TV[2] - 10, TV[3] + 30, TV[4])
    if tsh < 36:
        rgb = lerp(rgb, (60, 0, 70), 0.28 * smooth(36, -24, tsh))
    tile_rgb = rgb
    c = over(c, tile_rgb, cov)

    # Stand: neck and base.
    for part in (NECK, BASE):
        d = sd_rrect(px, py, *part)
        a = clamp(0.5 - d)
        if a > 0:
            v = clamp((py - part[1] + part[3]) / (2 * part[3]))
            col = lerp(hexrgb("#2E2E3A"), hexrgb("#121218"), v)
            if part is BASE:   # thin highlight along the top edge of the base
                col = lerp(col, hexrgb("#6A6A7E"), 0.6 * smooth(4, 0, py - (part[1] - part[3])))
            c = over(c, col, a * cov)

    # TV body with a bevel highlight on its upper rim.
    body = sd_rrect(px, py, *TV)
    a = clamp(0.5 - body)
    if a > 0:
        v = clamp((py - (TV[1] - TV[3])) / (2 * TV[3]))
        col = lerp(BODY_TOP, BODY_BOTTOM, v)
        rim = smooth(6, 0, -body) * clamp(1 - v * 1.6)
        col = lerp(col, hexrgb("#8C8CA6"), 0.55 * rim)
        c = over(c, col, a * cov)

    # Screen.
    scr = sd_rrect(px, py, *SCREEN)
    a = clamp(0.5 - scr)
    if a > 0:
        dx = (px - SCREEN[0]) / SCREEN[2]
        dy = (py - (SCREEN[1] - 30)) / SCREEN[3]
        col = ramp(SCREEN_STOPS, math.hypot(dx * 0.9, dy) / 1.35)
        # Inner shadow where the bezel meets the glass.
        col = lerp(col, (10, 10, 40), 0.45 * smooth(18, 0, -scr))
        # Diagonal glare across the upper-left of the glass.
        g = (px - SCREEN[0]) * 0.55 + (py - SCREEN[1])
        col = lerp(col, WHITE, 0.22 * smooth(-40, -110, g) * smooth(-330, -200, g))
        c = over(c, col, a * cov)

        # Play button with a faint glow around it.
        x0, y0, x1, y1 = PLAY_BOX
        if x0 <= px <= x1 and y0 <= py <= y1:
            d = PLAY(px, py) - PLAY_R
            halo = 0.35 * smooth(50, 0, d)
            if halo > 0:
                c = over(c, (200, 245, 255), halo * a * cov)
            pa = clamp(0.5 - d)
            if pa > 0:
                c = over(c, WHITE, pa * a * cov)
    return c


def main(out):
    rows = []
    for y in range(N):
        row = bytearray([0])
        py = y + 0.5
        for x in range(N):
            r, g, b, al = pixel(x + 0.5, py)
            row += bytes((int(r + .5), int(g + .5), int(b + .5), int(al * 255 + .5)))
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", N, N, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", raw) + chunk(b"IEND", b""))
    with open(out, "wb") as f:
        f.write(png)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "icon.png")
