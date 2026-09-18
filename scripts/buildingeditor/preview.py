#!/usr/bin/env python3
"""
Turns a grammar model into things the editor can draw.

Everything visual in the editor comes through here, and everything here comes
through `grammar.evaluate` - the *same* call `gen_city` makes. There is no
second implementation of the grammar for the editor to drift away from: what
you drag is what the city builds.

Three products:

    build_display()   faces and edges for the four views, each tagged with the
                      node that emitted it, so a click selects a node
    iso_points()      a flat wireframe for the variant strip's thumbnails
    render_svg()      the real thing: a line_gl scene, rendered to SVG with
                      hidden-line removal and hatching, which is the only
                      honest preview of what will plot
"""

import json
import math
import random
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
CITY = REPO / "scripts" / "citybuilder"
if str(CITY) not in sys.path:
    sys.path.insert(0, str(CITY))

import gen_city                       # noqa: E402
import grammar                        # noqa: E402
from model_api import Lot             # noqa: E402

LINE_GL = REPO / "bin" / ("line_gl.exe" if sys.platform == "win32" else "line_gl")

# The block's eight corners and the order scene.h walks them. Getting this
# wrong would draw the right box with the wrong edges switched off, which is
# precisely the mistake the editor exists to prevent.
BLOCK_CORNERS = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
                 (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]
BLOCK_FACES = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4),
               (2, 3, 7, 6), (0, 4, 7, 3), (1, 2, 6, 5)]
BLOCK_EDGES = [(0, 1), (1, 2), (2, 3), (3, 0),        # the z = 0 face, 0-3
               (4, 5), (5, 6), (6, 7), (7, 4),        # the z = dz face, 4-7
               (0, 4), (1, 5), (2, 6), (3, 7)]        # joining the two, 8-11

LIGHT = (-0.58, -0.8, -0.05)          # the city's default sun, for flat shading


@dataclass
class Face:
    pts: list
    normal: tuple
    path: str
    shade: float


@dataclass
class Seg:
    a: tuple
    b: tuple
    on: bool                          # does line_gl actually draw this edge?
    path: str


@dataclass
class Display:
    """One evaluated instance, ready to draw."""
    faces: list = field(default_factory=list)
    segs: list = field(default_factory=list)
    lo: tuple = (0.0, 0.0, 0.0)
    hi: tuple = (1.0, 1.0, 1.0)
    geo: object = None
    boxes: dict = field(default_factory=dict)
    splits: dict = field(default_factory=dict)
    decisions: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    error: str = ""

    def centre(self):
        return tuple((self.lo[i] + self.hi[i]) / 2.0 for i in range(3))

    def radius(self):
        return max(max(self.hi[i] - self.lo[i] for i in range(3)), 1e-3) / 2.0


def _unit(v):
    n = math.sqrt(sum(c * c for c in v)) or 1.0
    return tuple(c / n for c in v)


_LIGHT_N = _unit(LIGHT)


def _shade(normal):
    """Flat shading, matching the sun the city renders with."""
    d = -sum(normal[i] * _LIGHT_N[i] for i in range(3))
    return 0.35 + 0.6 * max(d, 0.0)


def _normal(pts):
    a, b, c = pts[0], pts[1], pts[2]
    u = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
    v = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
    return _unit((u[1] * v[2] - u[2] * v[1],
                  u[2] * v[0] - u[0] * v[2],
                  u[0] * v[1] - u[1] * v[0]))


def lot_for(sx: float, sz: float, seed, params=None) -> Lot:
    """A single plot centred on the origin, the way gen_model.py frames one."""
    return Lot(ix=0, iz=0, plot=0, x0=-sx / 2.0, z0=-sz / 2.0, sx=sx, sz=sz,
               y=0.0, rng=random.Random(f"{seed}:editor"), params=params or {})


def evaluate(model: dict, sx: float, sz: float, seed, pins=None, upright=True):
    """Evaluate a model on one plot.

    `upright` drops the `variation` block, which is what the three side views
    need: rotate90 and mirror turn the model on its plot, and a handle dragged
    in a mirrored view would move the opposite way from the mouse. The main
    views therefore always show the model in the orientation it was authored
    in; the variant strip is where you see it turned.
    """
    if upright and model.get("variation"):
        model = dict(model)
        model.pop("variation")
    return grammar.evaluate(model, lot_for(sx, sz, seed), pins=pins, seed=str(seed))


def _attribute(geo):
    """Map each primitive back to the node that emitted it.

    `spans` are appended in post-order, so a child's span is recorded before the
    parent's and the first claim on a primitive is always the innermost node -
    which is the one a click should select.
    """
    owners = {"blocks": [""] * len(geo.blocks),
              "rectangles": [""] * len(geo.rectangles),
              "lines": [""] * len(geo.lines)}
    for path, before, after in getattr(geo, "spans", []):
        for k, kind in enumerate(("blocks", "rectangles", "lines")):
            for i in range(before[k], after[k]):
                if not owners[kind][i]:
                    owners[kind][i] = path
    return owners


def build_display(model: dict, sx: float, sz: float, seed, pins=None) -> Display:
    """Evaluate a model and unpack it into faces and edges for the views."""
    d = Display()
    try:
        geo = evaluate(model, sx, sz, seed, pins=pins)
    except Exception as exc:                       # a half-edited model is normal
        d.error = f"{type(exc).__name__}: {exc}"
        return d

    d.geo = geo
    d.boxes = getattr(geo, "boxes", {})
    d.splits = getattr(geo, "splits", {})
    d.decisions = getattr(geo, "decisions", {})
    d.warnings = list(getattr(geo, "warnings", []))
    owners = _attribute(geo)

    for i, b in enumerate(geo.blocks):
        path = owners["blocks"][i]
        ox, oy, oz = b["origin"]
        dx, dy, dz = b["dx"], b["dy"], b["dz"]
        v = [(ox + cx * dx, oy + cy * dy, oz + cz * dz) for cx, cy, cz in BLOCK_CORNERS]
        for f in BLOCK_FACES:
            pts = [v[k] for k in f]
            n = _normal(pts)
            d.faces.append(Face(pts, n, path, _shade(n)))
        flags = b.get("show_edges") or [1] * 12
        for k, (a, bb) in enumerate(BLOCK_EDGES):
            d.segs.append(Seg(v[a], v[bb], bool(flags[k]), path))

    for i, r in enumerate(geo.rectangles):
        path = owners["rectangles"][i]
        pts = [tuple(r[k]) for k in "abcd"]
        n = _normal(pts)
        d.faces.append(Face(pts, n, path, _shade(n)))
        flags = r.get("show_edges") or [1] * 4
        for k in range(4):
            d.segs.append(Seg(pts[k], pts[(k + 1) % 4], bool(flags[k]), path))

    for i, ln in enumerate(geo.lines):
        d.segs.append(Seg(tuple(ln["a"]), tuple(ln["b"]), True, owners["lines"][i]))

    pts = list(geo.vertices())
    if pts:
        d.lo = tuple(min(p[i] for p in pts) for i in range(3))
        d.hi = tuple(max(p[i] for p in pts) for i in range(3))
    return d


# ---------------------------------------------------------------------------
# The variant strip: many small instances, drawn flat and fast
# ---------------------------------------------------------------------------

ISO_A = math.radians(45.0)
ISO_E = math.radians(35.264)


def iso_points(model: dict, sx: float, sz: float, seed, upright=False):
    """Isometric wireframe of one instance: segments in 2D, plus its bounds.

    The strip exists to answer one question - does this rule still work on a
    plot that shape? - so it draws every edge without hidden-line removal and
    keeps the variation on. It is deliberately cheap: a dozen of these redraw
    on every keystroke.
    """
    try:
        geo = evaluate(model, sx, sz, seed, upright=upright)
    except Exception:
        return [], (0.0, 0.0, 1.0, 1.0)

    ca, sa = math.cos(ISO_A), math.sin(ISO_A)
    ce, se = math.cos(ISO_E), math.sin(ISO_E)

    def proj(p):
        x, y, z = p
        u = x * ca - z * sa
        w = x * sa + z * ca
        return (u, -(y * ce - w * se))

    segs = []
    for b in geo.blocks:
        ox, oy, oz = b["origin"]
        dx, dy, dz = b["dx"], b["dy"], b["dz"]
        v = [proj((ox + cx * dx, oy + cy * dy, oz + cz * dz))
             for cx, cy, cz in BLOCK_CORNERS]
        flags = b.get("show_edges") or [1] * 12
        segs += [(v[a], v[c]) for k, (a, c) in enumerate(BLOCK_EDGES) if flags[k]]
    for r in geo.rectangles:
        pts = [proj(r[k]) for k in "abcd"]
        flags = r.get("show_edges") or [1] * 4
        segs += [(pts[k], pts[(k + 1) % 4]) for k in range(4) if flags[k]]
    for ln in geo.lines:
        segs.append((proj(ln["a"]), proj(ln["b"])))

    if not segs:
        return [], (0.0, 0.0, 1.0, 1.0)
    xs = [p[0] for s in segs for p in s]
    ys = [p[1] for s in segs for p in s]
    return segs, (min(xs), min(ys), max(xs), max(ys))


# ---------------------------------------------------------------------------
# The honest preview: a real line_gl render
# ---------------------------------------------------------------------------

RENDER_DEFAULTS = dict(azimuth=gen_city.ISO_AZIMUTH, elevation=gen_city.ISO_ELEVATION,
                       margin=1.12, zoom=1.0, canvas=(600.0, 600.0), light=LIGHT,
                       hatch=True, hatch_spacing=(12.0, 2.5), shade_cutoff=0.79)


def render_svg(model: dict, sx: float, sz: float, seed, out_dir: Path,
               stem="_editor", **overrides):
    """Write a scene, run line_gl on it, and return the SVG path.

    Hatch spacing is in px on the page, exactly as in the city - so one
    building blown up to fill the sheet gets far more hatch lines across it
    than it ever gets in a city. Raise the spacing to judge shading as it will
    really plot.
    """
    opts = dict(RENDER_DEFAULTS)
    opts.update(overrides)
    args = SimpleNamespace(**opts)

    geo = evaluate(model, sx, sz, seed, upright=True)
    if geo.is_empty():
        raise RuntimeError("the model built nothing on this plot")
    geo.stamp_group(0)                       # no seam lines inside one building

    cam, _ = gen_city.fit_camera(geo, args)
    scene = gen_city.build_scene(geo, cam, args)

    scene_path = out_dir / f"{stem}.json"
    scene_path.parent.mkdir(parents=True, exist_ok=True)
    scene_path.write_text(json.dumps(scene, indent=4), encoding="utf-8")

    if not LINE_GL.exists():
        raise RuntimeError(f"{LINE_GL} not built - run `make` in the repo root")
    proc = subprocess.run([str(LINE_GL), str(scene_path)], cwd=str(REPO),
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "line_gl failed")
    svg = REPO / "svg" / f"{stem}.svg"
    if not svg.exists():
        raise RuntimeError(f"line_gl wrote no {svg}")
    return svg, proc.stdout.strip()
