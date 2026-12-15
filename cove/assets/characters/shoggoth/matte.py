#!/usr/bin/env python3
"""Cut the shoggoth chibi animations out of their white background.

The gifs (~/dm-push/chibi/gifs/shog_*.gif, 540x756, 25 fps) are drawn on a
flat white page with no alpha, so on the board they showed a white box and a
fringe round the outline. The drawing always has a dark ink outline, so:

  1. the outside is the near-white region connected to the frame's border
     (flood fill; white inside her, eyes and highlights, stays opaque);
  2. the 2px band where the outline meets the outside gets a soft alpha from
     how dark it is ("colour to alpha" against white), and its colour is
     un-mixed from the white, so it antialiases onto any background;
  3. frames are halved with premultiplied resampling (no halo) and packed into
     one horizontal sheet per animation: <name>.png, plus sheets.json with the
     frame size, count and fps for Shoggoth.gd.

    python3 matte.py [gif dir]
"""
import json
import os
import sys

import numpy as np
from PIL import Image
from scipy import ndimage

SRC = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser("~/dm-push/chibi/gifs")
OUT = os.path.dirname(os.path.abspath(__file__))
ANIMS = {"walk": "shog_walk", "flap": "shog_flap", "tentacles": "shog_tentacles", "think": "shog_think"}
SCALE = 0.5
WHITE = 232      # min channel above this, touching the outside, is paper
GAP_PX = 380     # walled-in paper bigger than this is a gap, smaller is an eye
COLS = 12        # frames per row: Godot textures stop at 16384 px wide


def matte(rgb):
    """RGB uint8 (H, W, 3) on white -> straight-alpha float RGBA in 0..1."""
    c = rgb.astype(np.float32)
    lo = c.min(2)
    paper = lo > WHITE
    lab, _ = ndimage.label(paper)
    edge = np.unique(np.concatenate([lab[0], lab[-1], lab[:, 0], lab[:, -1]]))
    outside = np.isin(lab, edge[edge > 0])
    # Paper walled in by tentacles is background too. Eye whites are walled-in
    # white as well, but small: at 540x756 every eye is under ~260 px and the
    # gaps between tentacles are 480+ (measured on shog_walk frame 0).
    for i, s in enumerate(ndimage.find_objects(lab), 1):
        if s is not None and i not in edge:
            m = lab[s] == i
            if int(m.sum()) > GAP_PX:
                outside[s] |= m
    # Specks of paper the dithering cut off from the outside are still paper.
    outside = ndimage.binary_closing(outside, iterations=1) | outside
    band = ndimage.binary_dilation(outside, iterations=2) & ~outside
    a = np.where(outside, 0.0, 1.0).astype(np.float32)
    ab = (255.0 - lo) / 255.0                              # how far from white
    a[band] = np.clip(ab[band] * 1.15, 0, 1)
    col = c / 255.0
    safe = np.maximum(a, 1e-3)[..., None]
    unmixed = np.clip((col - (1 - a[..., None])) / safe, 0, 1)   # c = a*x + (1-a)*1
    col = np.where(band[..., None], unmixed, col)
    return np.dstack([col, a])


def shrink(rgba, s):
    h, w = rgba.shape[:2]
    pm = rgba.copy()
    pm[..., :3] *= pm[..., 3:4]
    size = (round(w * s), round(h * s))
    ch = [np.asarray(Image.fromarray(pm[..., i]).resize(size, Image.LANCZOS)) for i in range(4)]
    out = np.clip(np.dstack(ch), 0, 1)
    out[..., :3] /= np.maximum(out[..., 3:4], 1e-4)
    out[..., :3] = np.clip(out[..., :3], 0, 1)
    out[out[..., 3] < 0.02] = 0
    return out


def frames(path):
    im = Image.open(path)
    out, ms = [], []
    for i in range(im.n_frames):
        im.seek(i)
        out.append(np.asarray(im.convert("RGB")))
        ms.append(im.info.get("duration", 40) or 40)
    return out, ms


def main():
    meta = {}
    for name, gif in ANIMS.items():
        fs, ms = frames(os.path.join(SRC, gif + ".gif"))
        cut = [shrink(matte(f), SCALE) for f in fs]
        h, w = cut[0].shape[:2]
        cols = min(COLS, len(cut))
        rows = -(-len(cut) // cols)
        sheet = np.zeros((rows * h, cols * w, 4), np.float32)
        for k, f in enumerate(cut):
            sheet[(k // cols) * h:(k // cols + 1) * h, (k % cols) * w:(k % cols + 1) * w] = f
        Image.fromarray((sheet * 255 + 0.5).astype(np.uint8), "RGBA").save(os.path.join(OUT, name + ".png"), optimize=True)
        meta[name] = {"w": w, "h": h, "cols": cols, "frames": len(cut), "fps": round(1000.0 / (sum(ms) / len(ms)), 2)}
        print(name, meta[name])
    with open(os.path.join(OUT, "sheets.json"), "w") as f:
        json.dump(meta, f, indent=1)


if __name__ == "__main__":
    main()
