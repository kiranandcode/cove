#!/usr/bin/env python3
"""Hyperdrive logo candidates: flat fills, squared shapes, one outline weight, the
wordmark as outlined Fira Code Bold (OFL) centred by measured advance widths.

    python3 make_logo.py        -> {a,b,c}-logo.svg, {a,b,c}-logo-dark.svg, {a,b,c}-mark.svg
"""
import os
from fontTools.ttLib import TTFont
from fontTools.pens.svgPathPen import SVGPathPen

INK, PAPER, NIGHT = "#1c1730", "#efeaff", "#0d0c18"
PURPLE, PINK, CYAN, GOLD = "#b07cff", "#ff5c9e", "#59ccff", "#ffd166"
STROKE = 5

F = TTFont(os.environ.get("FIRA_CODE_BOLD", os.path.expanduser("~/Library/Fonts/FiraCode-Bold.ttf")))
GS, CMAP, UPM = F.getGlyphSet(), F.getBestCmap(), F["head"].unitsPerEm


def word(text, cx, baseline, size, cols):
    s = size / UPM
    w = sum(GS[CMAP[ord(c)]].width for c in text) * s
    x, out = cx - w / 2, []
    for ch, col in zip(text, cols):
        g = CMAP[ord(ch)]
        p = SVGPathPen(GS)
        GS[g].draw(p)
        out.append(f'<path transform="translate({x:.2f},{baseline}) scale({s:.5f},{-s:.5f})" d="{p.getCommands()}" fill="{col}"/>')
        x += GS[g].width * s
    return out


def rrect(x, y, w, h, r, fill, face, sw=STROKE):
    return f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{fill}" stroke="{face}" stroke-width="{sw}" stroke-linejoin="round"/>'


def speed(x, y, face, n=3, gap=16, lens=(46, 64, 38)):
    """Speed lines trailing to the left of x."""
    return [f'<line x1="{x - lens[i % len(lens)]}" y1="{y + i * gap}" x2="{x}" y2="{y + i * gap}" '
            f'stroke="{face}" stroke-width="{STROKE}" stroke-linecap="round"/>' for i in range(n)]


def eye(cx, cy, face, w=11, h=15):
    return f'<rect x="{cx - w / 2}" y="{cy - h / 2}" width="{w}" height="{h}" rx="{w / 2}" fill="{face}"/>'


def cheek(cx, cy):
    return f'<rect x="{cx - 9}" y="{cy - 3.5}" width="18" height="7" rx="3.5" fill="{PINK}"/>'


# --- A: a squared shoggoth zooming right
def mark_a(ox, oy, face):
    o = speed(ox + 34, oy + 52, face)
    bx, by, bw, bh = ox + 52, oy + 22, 124, 98
    # three tentacle stubs under the body, drawn first so the body sits on them
    for i, tx in enumerate((bx + 22, bx + 56, bx + 90)):
        o.append(f'<path d="M{tx} {by + bh - 10} v22 q0 10 10 10 h4" fill="none" stroke="{face}" '
                 f'stroke-width="{STROKE + 9}" stroke-linecap="round" stroke-linejoin="round"/>')
        o.append(f'<path d="M{tx} {by + bh - 10} v22 q0 10 10 10 h4" fill="none" stroke="{PURPLE}" '
                 f'stroke-width="{STROKE + 1}" stroke-linecap="round" stroke-linejoin="round"/>')
    o.append(rrect(bx, by, bw, bh, 30, PURPLE, face))
    o += [eye(bx + 46, by + 42, face), eye(bx + 84, by + 42, face), eye(bx + 104, by + 24, face, 8, 11)]
    o += [cheek(bx + 30, by + 62), cheek(bx + 100, by + 62)]
    o.append(f'<path d="M{bx + 57} {by + 60} q8 8 16 0" fill="none" stroke="{face}" stroke-width="4" stroke-linecap="round"/>')
    return o


# --- B: a keycap with a face and a fast-forward
def mark_b(ox, oy, face):
    o = speed(ox + 40, oy + 54, face)
    kx, ky = ox + 58, oy + 18
    o.append(rrect(kx, ky + 10, 128, 112, 18, "#8a5cdb", face))          # the cap's skirt
    o.append(rrect(kx + 12, ky, 104, 92, 14, PURPLE, face))              # its top
    o.append(f'<path d="M{kx + 40} {ky + 26} l16 18 l-16 18 M{kx + 62} {ky + 26} l16 18 l-16 18" fill="none" '
             f'stroke="{face}" stroke-width="{STROKE + 2}" stroke-linecap="round" stroke-linejoin="round"/>')
    o += [eye(kx + 34, ky + 104, face, 9, 9), eye(kx + 94, ky + 104, face, 9, 9)]
    o += [cheek(kx + 22, ky + 112), cheek(kx + 106, ky + 112)]
    return o


# --- C: three warp chevrons; the front one has an eye
def mark_c(ox, oy, face):
    o = []
    oy += 10  # sit nearer the wordmark, like the other two
    for i, col in enumerate((CYAN, PINK, PURPLE)):
        x = ox + 20 + i * 44
        o.append(f'<path d="M{x} {oy + 22} h34 l42 48 l-42 48 h-34 l42 -48 z" fill="{col}" stroke="{face}" '
                 f'stroke-width="{STROKE}" stroke-linejoin="round"/>')
    fx = ox + 20 + 2 * 44  # the front chevron: its eye sits mid-arm, left of the tip
    o.append(eye(fx + 59, oy + 70, face, 12, 17))  # mid-arm: the notch is at +42, the tip at +76
    return o


MARKS = {"a": (mark_a, 200), "b": (mark_b, 200), "c": (mark_c, 196)}


def logo(fn, mw, face, bg=None, W=640, H=330):
    o = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}">']
    if bg:
        o.append(f'<rect width="{W}" height="{H}" fill="{bg}"/>')
    o += fn((W - mw) / 2, 28, face)
    o += word("hyperdrive", W / 2, 292, 72, [PINK] * 5 + [face] * 5)
    o.append("</svg>")
    return "\n".join(o)


def mark(fn, mw, face, bg=None):
    S = 200
    o = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {S} {S}" width="{S}" height="{S}">']
    if bg:
        o.append(f'<rect width="{S}" height="{S}" rx="40" fill="{bg}"/>')
    o += fn((S - mw) / 2, 24, face)
    o.append("</svg>")
    return "\n".join(o)


if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    for k, (fn, mw) in MARKS.items():
        open(f"{k}-logo.svg", "w").write(logo(fn, mw, INK, PAPER))
        open(f"{k}-logo-dark.svg", "w").write(logo(fn, mw, PAPER, NIGHT))
        open(f"{k}-mark.svg", "w").write(mark(fn, mw, INK, PAPER))
        open(f"{k}-mark-ondark.svg", "w").write(mark(fn, mw, PAPER))  # no backing: for Hyperdrive's header
