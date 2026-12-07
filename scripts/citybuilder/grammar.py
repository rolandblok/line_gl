#!/usr/bin/env python3
"""
grammar.py - the runtime for *generative* models written as JSON.

A hand-written model (`models/factory.py`) is a python function that draws one
building. A **grammar model** is a JSON file describing a whole *family* of
buildings as a tree of nodes, authored visually by
`scripts/buildingeditor/editor.py` and built here.

The one rule underneath everything: **every node is handed a box by its parent
and expresses itself relative to that box.** Nothing stores an absolute
coordinate, so a model reshapes itself when the lot changes instead of being
stretched off its plot. The lot is simply the root box.

Space
-----
Nodes work in a *normalised lot*: x and z run 0..1 across the plot and y is in
the same unit, so `"size": 0.6` is six tenths of a plot width tall. `Frame`
maps that onto the world box the city hands out, so a model never sees world
coordinates at all.

Node types
----------
    group    passes its box to each child
    split    subdivides its box along one axis into fixed/stretch/repeat slices
    repeat   tiles one child along an axis, count derived from the space
    socket   an attach point: picks a part by tag and builds it in its box
    box      a solid block filling the box
    prism    an n-sided prism inscribed in the box (reads as a cylinder)
    gable    a pitched roof filling the box, with courses of tiles
    panel    a single quad on one face of the box (signs, doors, glazing)
    none     nothing; useful as a spacer slice in a split

Every node may carry `inset` (shrink, or grow on a negative value) and `when`
(a probability that it exists at all).

Determinism
-----------
Random choices are drawn from `hash(seed, node path, key)` rather than from a
running stream, so adding a node perturbs that node and nothing else - the rest
of the city does not reshuffle while you are mid-edit. It also makes every
decision addressable, which is what lets the editor *pin* one ("force the
chimney on") without touching the seed.
"""

import ast
import math
import operator
import random
from dataclasses import dataclass

from model_api import BLACK, EDGES_ALL, EDGES_NO_BOTTOM, Geometry, Lot

# Tiles and panels sit *on* a surface, so they are pushed a hair clear of it -
# the same trick, and the same reason, as factory.py's SKIN.
SKIN = 2.0e-3

# The hall's top ring lies in the roof plane; drawing it rules the building
# outline across the tiles. See factory.py for the long version.
EDGES_UNDER_ROOF = [1, 1, 0, 1, 1, 1, 0, 1, 1, 1, 0, 0]
EDGES_UNDER_ROOF_NO_BOTTOM = [0, 1, 0, 1, 0, 1, 0, 1, 0, 0, 0, 0]

EDGE_PRESETS = {
    "all": EDGES_ALL,
    "no_bottom": EDGES_NO_BOTTOM,
    "under_roof": EDGES_UNDER_ROOF,
    "under_roof_no_bottom": EDGES_UNDER_ROOF_NO_BOTTOM,
    "none": [0] * 12,
}

AXES = ("x", "y", "z")
NODE_TYPES = ("group", "split", "repeat", "socket",
              "box", "prism", "gable", "panel", "none")

MAX_DEPTH = 32          # a part that attaches to its own socket would not stop


# ---------------------------------------------------------------------------
# Boxes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Box:
    """An axis-aligned box in normalised lot space."""
    x0: float = 0.0
    y0: float = 0.0
    z0: float = 0.0
    sx: float = 1.0
    sy: float = 1.0
    sz: float = 1.0

    @property
    def x1(self) -> float:
        return self.x0 + self.sx

    @property
    def y1(self) -> float:
        return self.y0 + self.sy

    @property
    def z1(self) -> float:
        return self.z0 + self.sz

    def lo(self, axis: str) -> float:
        return (self.x0, self.y0, self.z0)[AXES.index(axis)]

    def size(self, axis: str) -> float:
        return (self.sx, self.sy, self.sz)[AXES.index(axis)]

    def span(self) -> float:
        """The shorter footprint side - the natural unit for a roof or a pier."""
        return min(self.sx, self.sz)

    def centre(self) -> tuple[float, float, float]:
        return (self.x0 + self.sx / 2.0,
                self.y0 + self.sy / 2.0,
                self.z0 + self.sz / 2.0)

    def inset(self, m) -> "Box":
        """Shrink by six per-side fractions of the box. A negative grows it."""
        ax0, ay0, az0, ax1, ay1, az1 = m
        return Box(self.x0 + ax0 * self.sx,
                   self.y0 + ay0 * self.sy,
                   self.z0 + az0 * self.sz,
                   max(self.sx * (1.0 - ax0 - ax1), 0.0),
                   max(self.sy * (1.0 - ay0 - ay1), 0.0),
                   max(self.sz * (1.0 - az0 - az1), 0.0))

    def slab(self, axis: str, offset: float, length: float) -> "Box":
        """The sub-box `length` long, starting `offset` along `axis`."""
        i = AXES.index(axis)
        lo = [self.x0, self.y0, self.z0]
        sz = [self.sx, self.sy, self.sz]
        lo[i] += offset
        sz[i] = length
        return Box(lo[0], lo[1], lo[2], sz[0], sz[1], sz[2])


@dataclass(frozen=True)
class Frame:
    """Maps normalised lot space onto the world box a lot hands out.

    `swap`/`mirror` are the cheap variation knobs: they turn a model round on
    its plot without the model knowing, so one authored shape covers four
    orientations. Winding is fixed up afterwards by `_face`, which decides
    outwards from a point inside the solid - so a mirrored model still shades.
    """
    ox: float = 0.0
    oy: float = 0.0
    oz: float = 0.0
    fx: float = 1.0
    fy: float = 1.0
    fz: float = 1.0
    swap: bool = False
    mirror_x: bool = False
    mirror_z: bool = False

    def pt(self, x: float, y: float, z: float) -> tuple[float, float, float]:
        if self.swap:
            x, z = z, x
        if self.mirror_x:
            x = 1.0 - x
        if self.mirror_z:
            z = 1.0 - z
        return (self.ox + x * self.fx, self.oy + y * self.fy, self.oz + z * self.fz)

    def corners(self, box: Box):
        """The world min and max corner of a normalised box."""
        a = self.pt(box.x0, box.y0, box.z0)
        b = self.pt(box.x1, box.y1, box.z1)
        return (tuple(min(a[i], b[i]) for i in range(3)),
                tuple(max(a[i], b[i]) for i in range(3)))


# ---------------------------------------------------------------------------
# Values: a number, a random range, or an expression over the model's vars
# ---------------------------------------------------------------------------

_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod}
_FUNCS = {"min": min, "max": max, "abs": abs, "round": round,
          "floor": math.floor, "ceil": math.ceil, "sqrt": math.sqrt}


def eval_expr(text: str, variables: dict) -> float:
    """Arithmetic over the model's vars: `"$wall * 1.3"`, `"max($roof, 0.2)"`.

    This is how one part relates to another - a chimney 1.5 ridges tall, rather
    than 1.5 of nothing. Deliberately not `eval`: only numbers, the operators
    above, that handful of functions, and names that are declared vars.
    """
    src = text.replace("$", "").strip()
    try:
        tree = ast.parse(src, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"bad expression {text!r}: {exc}") from exc

    def walk(n):
        if isinstance(n, ast.Expression):
            return walk(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return float(n.value)
        if isinstance(n, ast.Name):
            if n.id not in variables:
                raise ValueError(f"expression {text!r} uses undeclared var '{n.id}'")
            return float(variables[n.id])
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.UAdd, ast.USub)):
            v = walk(n.operand)
            return v if isinstance(n.op, ast.UAdd) else -v
        if isinstance(n, ast.BinOp) and type(n.op) in _BINOPS:
            return float(_BINOPS[type(n.op)](walk(n.left), walk(n.right)))
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id in _FUNCS and not n.keywords):
            return float(_FUNCS[n.func.id](*[walk(a) for a in n.args]))
        raise ValueError(f"expression {text!r} contains something not allowed")

    return walk(tree)


# ---------------------------------------------------------------------------
# Evaluation context
# ---------------------------------------------------------------------------

class Ctx:
    """Everything an evaluation needs that is not the node or its box."""

    def __init__(self, seed, parts, frame, geo, pins=None, color=BLACK):
        self.seed = str(seed)
        self.parts = parts
        self.frame = frame
        self.geo = geo
        self.pins = dict(pins or {})
        self.color = list(color)
        self.vars: dict = {}
        self.warnings: list = []
        # Everything below is for the editor, and costs a dict write per node.
        # The city never looks at it.
        self.decisions: dict = {}       # "path:key" -> the value that was rolled
        self.boxes: dict = {}           # path -> (in_min, in_max, out_min, out_max)
        self.splits: dict = {}          # path -> (axis, [boundaries], min, max)
        self.spans: list = []           # (path, before_counts, after_counts)

    # -- randomness --------------------------------------------------------
    def rng(self, path: str, key: str) -> random.Random:
        """A generator of its own per decision, so decisions stay independent.

        Seeds are strings on purpose: random.Random hashes a tuple with the
        per-process salt, which would make a seed mean nothing between runs -
        the same reason gen_city builds its lot seeds as strings.
        """
        return random.Random(f"{self.seed}|{path}|{key}")

    def record(self, path: str, key: str, value):
        self.decisions[f"{path}:{key}"] = value
        return value

    def num(self, value, path: str, key: str, default: float = 0.0) -> float:
        """Resolve a number, a `[min, max]` range, or an expression."""
        if value is None:
            return float(default)
        if isinstance(value, bool):
            return float(value)
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            return float(eval_expr(value, self.vars))
        if isinstance(value, dict):
            lo = self.num(value.get("min", 0.0), path, key + ".min")
            hi = self.num(value.get("max", lo), path, key + ".max")
            pin = self.pins.get(f"{path}:{key}")
            v = float(pin) if pin is not None else self.rng(path, key).uniform(lo, hi)
            step = value.get("step")
            if step:
                v = round(v / float(step)) * float(step)
            if value.get("int"):
                v = float(round(v))
            return self.record(path, key, v)
        if isinstance(value, (list, tuple)) and len(value) == 2:
            lo = self.num(value[0], path, key + ".min")
            hi = self.num(value[1], path, key + ".max")
            pin = self.pins.get(f"{path}:{key}")
            v = float(pin) if pin is not None else self.rng(path, key).uniform(lo, hi)
            return self.record(path, key, v)
        raise ValueError(f"{path}: cannot read {key}={value!r} as a number")

    def chance(self, value, path: str, key: str) -> bool:
        """A probability resolved to a yes or no - and pinnable either way."""
        pin = self.pins.get(f"{path}:{key}")
        if pin is not None:
            return self.record(path, key, bool(pin))
        p = self.num(value, path, key + ".p", 1.0)
        if p >= 1.0:
            return True
        if p <= 0.0:
            return False
        return self.record(path, key, self.rng(path, key).random() < p)

    # -- world space -------------------------------------------------------
    def pt(self, x, y, z):
        return self.frame.pt(x, y, z)


def _inset_vector(value, ctx: "Ctx", path: str):
    """`0.1`, `[x, y, z]` or `[x0, y0, z0, x1, y1, z1]` -> six fractions."""
    if value is None:
        return (0.0,) * 6
    if isinstance(value, (int, float, str)):
        m = ctx.num(value, path, "inset")
        return (m,) * 6
    vals = [ctx.num(v, path, f"inset{i}") for i, v in enumerate(value)]
    if len(vals) == 3:
        return (vals[0], vals[1], vals[2], vals[0], vals[1], vals[2])
    if len(vals) == 6:
        return tuple(vals)
    raise ValueError(f"{path}: inset wants 1, 3 or 6 numbers, got {len(vals)}")


# ---------------------------------------------------------------------------
# Geometry emitters
#
# Every quad goes through _face, which winds it away from a point known to be
# inside the solid. The renderer culls back faces before it hatches, so a quad
# wound the wrong way still draws its edges but never shades - and with mirror
# variation on, half the instances would come out blank.
# ---------------------------------------------------------------------------

def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _unit(v):
    n = math.sqrt(_dot(v, v)) or 1.0
    return (v[0] / n, v[1] / n, v[2] / n)


def _lerp(a, b, t):
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


def _lift(p, n, d=SKIN):
    return (p[0] + n[0] * d, p[1] + n[1] * d, p[2] + n[2] * d)


def _face(geo: Geometry, quad, edges, col, inside):
    """Emit a quad facing away from `inside`; returns its outward normal."""
    a, b, c, d = quad
    n = _unit(_cross(_sub(b, a), _sub(c, a)))
    mid = tuple((a[i] + b[i] + c[i] + d[i]) / 4.0 for i in range(3))
    if _dot(n, _sub(mid, inside)) < 0.0:
        # Reversing a,b,c,d -> d,c,b,a renames the edges too: what was a-b is
        # now the third edge, so the flags travel with the corners.
        quad = (d, c, b, a)
        edges = [edges[2], edges[1], edges[0], edges[3]]
        n = tuple(-k for k in n)
    geo.rect(quad[0], quad[1], quad[2], quad[3], col=col, show_edges=list(edges))
    return n


def _edges_of(node, default="no_bottom"):
    e = node.get("edges", default)
    if isinstance(e, str):
        if e not in EDGE_PRESETS:
            raise ValueError(f"unknown edge preset '{e}'; "
                             f"expected one of {sorted(EDGE_PRESETS)}")
        return list(EDGE_PRESETS[e])
    return list(e)


# ---------------------------------------------------------------------------
# Node evaluation
# ---------------------------------------------------------------------------

def child_path(path: str, node: dict, index: int) -> str:
    """The stable address of a node.

    The editor stamps every node with an `id`, so inserting a sibling does not
    renumber - and therefore does not reroll - the ones after it. Files written
    by hand fall back to the index.
    """
    tag = node.get("id") or f"{node.get('type', '?')}{index}"
    return f"{path}/{tag}"


def eval_node(node, box: Box, ctx: Ctx, path: str, depth: int = 0) -> None:
    if node is None:
        return
    if depth > MAX_DEPTH:
        ctx.warnings.append(f"{path}: nesting too deep, stopped")
        return
    kind = node.get("type", "group")
    if kind not in NODE_TYPES:
        raise ValueError(f"{path}: unknown node type '{kind}'")
    if node.get("disabled"):
        return
    if "when" in node and not ctx.chance(node["when"], path, "when"):
        return
    incoming = box
    if "inset" in node:
        box = box.inset(_inset_vector(node["inset"], ctx, path))
    if box.sx <= 0.0 or box.sy <= 0.0 or box.sz <= 0.0:
        return
    # The box before *and* after the inset: the editor drags a handle to a world
    # position and has to turn that back into a fraction of the box the node was
    # handed, which is the "before".
    ctx.boxes[path] = ctx.frame.corners(incoming) + ctx.frame.corners(box)

    before = (len(ctx.geo.blocks), len(ctx.geo.rectangles), len(ctx.geo.lines))
    _EVAL[kind](node, box, ctx, path, depth)
    after = (len(ctx.geo.blocks), len(ctx.geo.rectangles), len(ctx.geo.lines))
    if after != before:
        # Innermost wins when the editor looks up what it clicked, so a parent's
        # wider span never shadows the leaf that actually drew the primitive.
        ctx.spans.append((path, before, after))


def _eval_none(node, box, ctx, path, depth):
    return


def _eval_group(node, box, ctx, path, depth):
    for i, child in enumerate(node.get("children", [])):
        eval_node(child, box, ctx, child_path(path, child, i), depth + 1)


def _eval_split(node, box, ctx, path, depth):
    """Subdivide the box along one axis.

    A slice is one of three things, which is the whole of "scales and
    duplicates in the direction you set":

        {"size": 0.1}        fixed   - never scales
        {"stretch": 1}       stretch - takes a share of whatever is left
        {"repeat": 0.4}      repeat  - takes a share, then tiles at ~that pitch

    When the fixed slices alone overflow the box - a plot too small for the
    building - they are scaled back proportionally rather than overrunning it.
    """
    axis = node.get("axis", "y")
    if axis not in AXES:
        raise ValueError(f"{path}: split axis must be x, y or z")
    slices = node.get("slices", [])
    total = box.size(axis)

    sizes = []
    weights = []
    fixed_sum = weight_sum = 0.0
    for i, sl in enumerate(slices):
        key = f"slice{i}"
        if "size" in sl:
            s = max(ctx.num(sl["size"], path, key), 0.0)
            sizes.append(s)
            weights.append(0.0)
            fixed_sum += s
        else:
            w = max(ctx.num(sl.get("stretch", 1.0), path, key + ".w"), 0.0)
            sizes.append(None)
            weights.append(w)
            weight_sum += w

    if fixed_sum > total and fixed_sum > 0.0:
        squeeze = total / fixed_sum
        sizes = [None if s is None else s * squeeze for s in sizes]
        fixed_sum = total
    left = max(total - fixed_sum, 0.0)

    offset = 0.0
    bounds = []
    for i, sl in enumerate(slices):
        length = sizes[i]
        if length is None:
            length = left * (weights[i] / weight_sum) if weight_sum else 0.0
        sub = box.slab(axis, offset, length)
        offset += length
        bounds.append(box.lo(axis) + offset)
        child = sl.get("node")
        if child is None or length <= 0.0:
            continue
        sub_path = f"{path}/s{i}"
        if "repeat" in sl:
            _tile(child, sub, ctx, sub_path, depth, axis=axis, pitch=sl["repeat"],
                  lo=sl.get("min", 1), hi=sl.get("max", 64), gap=sl.get("gap", 0.0))
        else:
            eval_node(child, sub, ctx, child_path(sub_path, child, i), depth + 1)

    # Where the slice boundaries ended up, so the editor can put a draggable
    # line on each one. A split is a plane, and a plane is a line in an
    # orthographic side view - which is why the side views are where a split is
    # edited rather than merely inspected.
    world_axis = {"y": 1, "x": 2 if ctx.frame.swap else 0,
                  "z": 0 if ctx.frame.swap else 2}[axis]
    cx, cy, cz = box.centre()
    here = {"x": 0, "y": 1, "z": 2}[axis]
    positions = []
    for v in bounds:
        p = [cx, cy, cz]
        p[here] = v
        positions.append(ctx.pt(*p)[world_axis])
    lo, hi = ctx.frame.corners(box)
    ctx.splits[path] = (world_axis, positions, lo, hi)


def _eval_repeat(node, box, ctx, path, depth):
    _tile(node.get("node"), box, ctx, path, depth,
          axis=node.get("axis", "x"), pitch=node.get("pitch", 0.25),
          lo=node.get("min", 1), hi=node.get("max", 64), gap=node.get("gap", 0.0))


def _tile(child, box, ctx, path, depth, axis, pitch, lo, hi, gap):
    """Tile one child along an axis, count derived from the space available.

    The pitch is a wish, not a law: the count is rounded to fit and the real
    pitch follows from it, so the last bay is never a half bay. A wider plot
    gets more bays, not wider ones - which is the point of the whole exercise.
    """
    if child is None:
        return
    if axis not in AXES:
        raise ValueError(f"{path}: repeat axis must be x, y or z")
    span = box.size(axis)
    p = max(ctx.num(pitch, path, "pitch"), 1e-6)
    n = int(round(span / p))
    n = max(int(ctx.num(lo, path, "min", 1)),
            min(n, int(ctx.num(hi, path, "max", 64))))
    n = max(n, 1)
    ctx.record(path, "count", n)
    step = span / n
    g = max(ctx.num(gap, path, "gap"), 0.0) * step
    for i in range(n):
        sub = box.slab(axis, i * step + g / 2.0, max(step - g, 0.0))
        eval_node(child, sub, ctx, f"{path}#{i}", depth + 1)


def _eval_socket(node, box, ctx, path, depth):
    """An attach point: choose a part by tag and build it in this box.

    Because a socket is just a node, one sitting inside a repeated slice is
    instantiated once per copy - so "a vent on every bay" costs nothing extra,
    and each one rolls its own dice.
    """
    if not ctx.chance(node.get("fill", 1.0), path, "fill"):
        return
    choices = node.get("of")
    if choices:
        names, weights = [], []
        for entry in choices:
            name, _, w = str(entry).partition(":")
            names.append(name)
            weights.append(float(w) if w else 1.0)
    else:
        tag = node.get("tag")
        names = [n for n, p in ctx.parts.items()
                 if tag is None or p.get("tag") == tag]
        weights = [float(ctx.parts[n].get("weight", 1.0)) for n in names]

    keep = [(n, w) for n, w in zip(names, weights) if n in ctx.parts]
    if len(keep) != len(names):
        missing = sorted(set(names) - set(ctx.parts))
        ctx.warnings.append(f"{path}: no part named {missing[0]!r}")
    if not keep:
        return
    names = [n for n, _ in keep]
    weights = [w for _, w in keep]

    pin = ctx.pins.get(f"{path}:pick")
    chosen = pin if pin in names else ctx.rng(path, "pick").choices(
        names, weights=weights, k=1)[0]
    ctx.record(path, "pick", chosen)
    eval_node(ctx.parts[chosen], box, ctx, f"{path}={chosen}", depth + 1)


def _eval_box(node, box, ctx, path, depth):
    (x0, y0, z0), (x1, y1, z1) = ctx.frame.corners(box)
    ctx.geo.block([x0, y0, z0], x1 - x0, y1 - y0, z1 - z0,
                  col=node.get("color", ctx.color), show_edges=_edges_of(node))


def _eval_panel(node, box, ctx, path, depth):
    """One quad on a face of the box, lifted clear of it - a door or a sign."""
    side = node.get("side", "z1")
    col = node.get("color", ctx.color)
    if side in ("x0", "x1"):        # a face in the YZ plane
        x = box.x0 if side == "x0" else box.x1
        quad = [(x, box.y0, box.z0), (x, box.y0, box.z1),
                (x, box.y1, box.z1), (x, box.y1, box.z0)]
    elif side in ("y0", "y1"):      # in the XZ plane
        y = box.y0 if side == "y0" else box.y1
        quad = [(box.x0, y, box.z0), (box.x1, y, box.z0),
                (box.x1, y, box.z1), (box.x0, y, box.z1)]
    elif side in ("z0", "z1"):      # in the XY plane
        z = box.z0 if side == "z0" else box.z1
        quad = [(box.x0, box.y0, z), (box.x1, box.y0, z),
                (box.x1, box.y1, z), (box.x0, box.y1, z)]
    else:
        raise ValueError(f"{path}: panel side must be x0/x1/y0/y1/z0/z1")

    world = [ctx.pt(*p) for p in quad]
    inside = ctx.pt(*box.centre())
    n = _unit(_cross(_sub(world[1], world[0]), _sub(world[2], world[0])))
    mid = tuple(sum(p[i] for p in world) / 4.0 for i in range(3))
    if _dot(n, _sub(mid, inside)) < 0.0:
        n = tuple(-k for k in n)
    off = ctx.num(node.get("offset", SKIN), path, "offset", SKIN)
    _face(ctx.geo, [_lift(p, n, off) for p in world],
          _edges_of(node, "all"), col, inside)


def _eval_prism(node, box, ctx, path, depth):
    """An n-sided prism inscribed in the box - a chimney, a silo, a tower.

    Hidden-line removal hides the back edges, so eight facets already read as
    round. The top can be capped, or opened into a recess: a real mouth is a
    genuine silhouette edge and its far wall catches the hatching, which a ring
    drawn on a solid cap never does.
    """
    facets = max(4, int(ctx.num(node.get("facets", 8), path, "facets", 8)))
    facets += facets % 2                      # even, so the cap tiles into quads
    col = node.get("color", ctx.color)
    cx, _, cz = box.centre()
    r = box.span() / 2.0
    crown = node.get("crown")
    base_ring = bool(node.get("base_ring", True))
    cap = bool(node.get("cap", True))
    flue = node.get("flue")

    y0, y1 = box.y0, box.y1
    top_r = r
    if crown:
        band = max(box.sy * 0.05, r * 0.35)
        widen = ctx.num(node.get("crown_widen", 1.18), path, "crown_widen", 1.18)
        # The shaft stops half way up the crown: two caps at the same height are
        # a coplanar tie, and the shaft's rim ghosts through the crown's.
        _prism_shell(ctx, cx, cz, y0, y1 - band * 0.5, r, facets, col,
                     base_ring=base_ring, cap=False)
        _prism_shell(ctx, cx, cz, y1 - band, y1, r * widen, facets, col,
                     base_ring=True, cap=cap and not flue)
        top_r = r * widen
    else:
        _prism_shell(ctx, cx, cz, y0, y1, r, facets, col,
                     base_ring=base_ring, cap=cap and not flue)
    if flue:
        _flue(ctx, cx, cz, y1, top_r, facets,
              ctx.num(node.get("flue_width", 0.6), path, "flue_width", 0.6), col)


def _ring(cx, cz, r, n):
    """n points round a circle, half a facet off so one face meets the camera."""
    return [(cx + r * math.cos(2.0 * math.pi * i / n + math.pi / n),
             cz + r * math.sin(2.0 * math.pi * i / n + math.pi / n))
            for i in range(n)]


def _prism_shell(ctx, cx, cz, y0, y1, r, n, col, base_ring=True, cap=True):
    inside = ctx.pt(cx, (y0 + y1) / 2.0, cz)   # on the axis: every face faces away
    ring = _ring(cx, cz, r, n)
    for i in range(n):
        ax, az = ring[i]
        bx, bz = ring[(i + 1) % n]
        # One vertical per facet - the other belongs to the neighbour - plus the
        # rims. Without the bottom rim the shaft stops in mid-air.
        _face(ctx.geo, [ctx.pt(ax, y0, az), ctx.pt(bx, y0, bz),
                        ctx.pt(bx, y1, bz), ctx.pt(ax, y1, az)],
              [1 if base_ring else 0, 1, 1, 0], col, inside)
    if not cap:
        return
    for i in range(1, n - 2, 2):               # cap as a fan of quads
        # Every edge off: the rim is drawn by the sides already, and the chords
        # across the cap are not edges of anything.
        _face(ctx.geo, [ctx.pt(ring[0][0], y1, ring[0][1]),
                        ctx.pt(ring[i][0], y1, ring[i][1]),
                        ctx.pt(ring[i + 1][0], y1, ring[i + 1][1]),
                        ctx.pt(ring[i + 2][0], y1, ring[i + 2][1])],
              [0, 0, 0, 0], col, inside)


def _flue(ctx, cx, cz, y_top, r_out, n, width, col):
    """The open mouth: a rim of brick, the shaft down, and its floor."""
    r_in = r_out * max(0.05, min(width, 0.9))
    depth = r_in * 1.3
    y_floor = y_top - depth
    outer, inner = _ring(cx, cz, r_out, n), _ring(cx, cz, r_in, n)

    below = ctx.pt(cx, y_top - r_out, cz)      # under the rim: it must face up
    for i in range(n):
        j = (i + 1) % n
        # The outer edge is the shell's top rim already; the inner one is the
        # mouth; the radial joins between bricks are edges of nothing.
        _face(ctx.geo, [ctx.pt(outer[i][0], y_top, outer[i][1]),
                        ctx.pt(outer[j][0], y_top, outer[j][1]),
                        ctx.pt(inner[j][0], y_top, inner[j][1]),
                        ctx.pt(inner[i][0], y_top, inner[i][1])],
              [0, 1, 0, 0], col, below)
    axis = ctx.pt(cx, (y_floor + y_top) / 2.0, cz)
    for i in range(n):                         # the wall down the shaft, facing in
        j = (i + 1) % n
        _face(ctx.geo, [ctx.pt(inner[j][0], y_floor, inner[j][1]),
                        ctx.pt(inner[i][0], y_floor, inner[i][1]),
                        ctx.pt(inner[i][0], y_top, inner[i][1]),
                        ctx.pt(inner[j][0], y_top, inner[j][1])],
              [1, 0, 0, 0], col, axis)
    under = ctx.pt(cx, y_floor - r_in, cz)
    for i in range(1, n - 2, 2):
        _face(ctx.geo, [ctx.pt(inner[0][0], y_floor, inner[0][1]),
                        ctx.pt(inner[i][0], y_floor, inner[i][1]),
                        ctx.pt(inner[i + 1][0], y_floor, inner[i + 1][1]),
                        ctx.pt(inner[i + 2][0], y_floor, inner[i + 2][1])],
              [0, 0, 0, 0], col, under)


def _eval_gable(node, box, ctx, path, depth):
    """A pitched roof filling the box: ridge at the top, eaves at the bottom.

    The ridge runs along the *long* axis by default, so the slopes face the
    short one and the gable ends stay narrow - the way a shed reads. `eaves`
    overhangs the eaves only; the verges stay flush, because an overhanging
    verge puts the rake inside the slope instead of along its edge, and the far
    gable then shows through the roof.
    """
    col = node.get("color", ctx.color)
    ridge_axis = node.get("ridge", "long")
    if ridge_axis == "long":
        ridge_axis = "x" if box.sx >= box.sz else "z"
    if ridge_axis not in ("x", "z"):
        raise ValueError(f"{path}: gable ridge must be x, z or long")
    along_x = ridge_axis == "x"

    span = box.sz if along_x else box.sx
    rise = box.sy
    eaves = ctx.num(node.get("eaves", 0.0), path, "eaves") * span
    rows = int(ctx.num(node.get("tile_rows", 0), path, "tile_rows", 0))
    top, ridge_y = box.y0, box.y1
    # An overhang is the roof plane carried past the wall, so the eaves hang
    # *below* the wall head. Holding them level leaves the roof floating clear
    # of the building on a wedge of nothing.
    eave_y = top - rise * (eaves / (span / 2.0)) if span > 0.0 else top
    # A point under the roof, inside the building it sits on.
    inside = ctx.pt(box.x0 + box.sx / 2.0, top - max(rise, span) * 0.5,
                    box.z0 + box.sz / 2.0)

    x0, x1, z0, z1 = box.x0, box.x1, box.z0, box.z1
    if along_x:
        zc = (z0 + z1) / 2.0
        _slope(ctx, [(x0, eave_y, z0 - eaves), (x1, eave_y, z0 - eaves),
                     (x1, ridge_y, zc), (x0, ridge_y, zc)], inside, rows, col)
        _slope(ctx, [(x1, eave_y, z1 + eaves), (x0, eave_y, z1 + eaves),
                     (x0, ridge_y, zc), (x1, ridge_y, zc)], inside, rows, col)
        _gable_end(ctx, [(x0, top, z0), (x0, top, z1)], (x0, ridge_y, zc),
                   span, col, inside)
        _gable_end(ctx, [(x1, top, z1), (x1, top, z0)], (x1, ridge_y, zc),
                   span, col, inside)
    else:
        xc = (x0 + x1) / 2.0
        _slope(ctx, [(x0 - eaves, eave_y, z1), (x0 - eaves, eave_y, z0),
                     (xc, ridge_y, z0), (xc, ridge_y, z1)], inside, rows, col)
        _slope(ctx, [(x1 + eaves, eave_y, z0), (x1 + eaves, eave_y, z1),
                     (xc, ridge_y, z1), (xc, ridge_y, z0)], inside, rows, col)
        _gable_end(ctx, [(x1, top, z0), (x0, top, z0)], (xc, ridge_y, z0),
                   span, col, inside)
        _gable_end(ctx, [(x0, top, z1), (x1, top, z1)], (xc, ridge_y, z1),
                   span, col, inside)


def _slope(ctx, quad, inside, rows, col):
    """One roof plane, eaves edge first, plus its courses of tiles."""
    world = [ctx.pt(*p) for p in quad]
    normal = _face(ctx.geo, world, [1, 1, 1, 1], col, inside)
    if rows <= 0:
        return
    a, b, c, d = world
    # Courses run parallel to the ridge, lifted off the plane so the renderer
    # never has to choose between two coplanar things.
    for i in range(1, rows + 1):
        t = i / (rows + 1.0)
        ctx.geo.line(_lift(_lerp(a, d, t), normal),
                     _lift(_lerp(b, c, t), normal), col=col)


def _gable_end(ctx, eave, apex, span, col, inside):
    """The triangular wall closing one end, as a very shallow trapezoid.

    A quad with two coincident corners collapses to a zero-area second triangle
    whose shading normal is undefined, so the apex is split by a hair along
    the eave - far under a plotted pen width.

    The split must stay *in the gable's plane*. Splitting it across the ridge
    (out of the plane) left a non-planar quad: one triangle tilted off the wall
    and a sliver standing ~90 degrees to it, each hatched on its own grid - a
    visible seam in the hatching, worse the further the building is from the
    world origin.
    """
    a = ctx.pt(*eave[0])
    b = ctx.pt(*eave[1])
    apex_w = ctx.pt(*apex)
    ex, ez = b[0] - a[0], b[2] - a[2]
    length = math.hypot(ex, ez) or 1.0
    ux, uz = ex / length, ez / length          # along the eave, a -> b
    nudge = span * 2.0e-3
    # No edges of its own: with a flush verge the slope's side edge already is
    # this triangle's rake, and drawing both doubles the line.
    # Corners go a, b, then the apex corner on b's side, then the one on a's.
    _face(ctx.geo,
          [a, b,
           (apex_w[0] + ux * nudge, apex_w[1], apex_w[2] + uz * nudge),
           (apex_w[0] - ux * nudge, apex_w[1], apex_w[2] - uz * nudge)],
          [0, 0, 0, 0], col, inside)


_EVAL = {
    "none": _eval_none,
    "group": _eval_group,
    "split": _eval_split,
    "repeat": _eval_repeat,
    "socket": _eval_socket,
    "box": _eval_box,
    "prism": _eval_prism,
    "gable": _eval_gable,
    "panel": _eval_panel,
}


# ---------------------------------------------------------------------------
# Top level
# ---------------------------------------------------------------------------

def frame_for(model: dict, lot: Lot, rng: random.Random):
    """Map the unit lot onto this plot, or None if the model declines it.

    A plot is a slice of a block and is often a 1.0 x 0.4 strip. `fit` says
    what to do about it:

        "stretch"  scale x and z independently - fine for a boxy hall
        "uniform"  one scale, centred - keeps a round chimney round

    plus `min_aspect`, below which the model refuses the plot outright, which
    is what a real city does: a big shed does not go on a narrow strip.
    """
    sx, sz = float(lot.sx), float(lot.sz)
    if sx <= 0.0 or sz <= 0.0:
        return None
    if min(sx, sz) / max(sx, sz) < float(model.get("min_aspect", 0.0)):
        return None

    fit = model.get("fit", "uniform")
    if fit == "stretch":
        fx, fz = sx, sz
        ox, oz = lot.x0, lot.z0
    elif fit == "uniform":
        s = min(sx, sz)
        fx = fz = s
        ox = lot.x0 + (sx - s) / 2.0
        oz = lot.z0 + (sz - s) / 2.0
    else:
        raise ValueError(f"unknown fit '{fit}'; expected 'uniform' or 'stretch'")

    # Height needs a scale of its own: on a stretched 1.0 x 0.4 strip, x would
    # make a tower of the model and z a bungalow. The mean of the two sides is
    # the honest compromise; `y_scale` overrides it.
    y_mode = model.get("y_scale", "mean" if fit == "stretch" else "min")
    fy = {"min": min(sx, sz), "max": max(sx, sz), "mean": (sx + sz) / 2.0,
          "x": sx, "z": sz}.get(y_mode)
    if fy is None:
        raise ValueError(f"unknown y_scale '{y_mode}'")

    var = model.get("variation", {}) or {}
    swap = bool(var.get("rotate90")) and rng.random() < 0.5
    mirror = bool(var.get("mirror"))
    return Frame(ox, float(lot.y), oz, fx, fy, fz, swap,
                 mirror and rng.random() < 0.5,
                 mirror and rng.random() < 0.5)


def evaluate(model: dict, lot: Lot, pins=None, seed=None) -> Geometry:
    """Build one instance of a grammar model on a lot. The city's entry point."""
    geo = Geometry()
    rng = lot.rng if seed is None else random.Random(seed)
    frame = frame_for(model, lot, rng)
    if frame is None:
        return geo                    # the model declined this plot

    if seed is None:
        # A stable address for the whole instance, so a plot always yields the
        # same building however far the grid grows around it.
        seed = f"{lot.ix}:{lot.iz}:{lot.plot}:{rng.random()}"
    ctx = Ctx(seed, model.get("parts", {}) or {}, frame, geo, pins,
              color=model.get("color", BLACK))

    # Vars first, in declaration order, so a later one may refer to an earlier:
    # `{"wall": [0.35, 0.6], "roof": "$wall * 0.55"}`. This is how one part
    # relates to another without the tree needing cross-references.
    overrides = lot.params or {}
    for name, value in (model.get("vars", {}) or {}).items():
        ctx.vars[name] = ctx.num(overrides.get(name, value), "", name)

    eval_node(model.get("root"), Box(), ctx, "", 0)
    # Ride-along attributes, for the editor only; the city reads none of them.
    geo.warnings = ctx.warnings          # type: ignore[attr-defined]
    geo.decisions = ctx.decisions        # type: ignore[attr-defined]
    geo.boxes = ctx.boxes                # type: ignore[attr-defined]
    geo.splits = ctx.splits              # type: ignore[attr-defined]
    geo.spans = ctx.spans                # type: ignore[attr-defined]
    geo.frame = frame                    # type: ignore[attr-defined]
    return geo


def validate(model) -> list:
    """Cheap structural check, for the editor's status bar."""
    problems = []
    if not isinstance(model, dict):
        return ["model must be a JSON object"]
    if not model.get("name"):
        problems.append("model has no 'name'")
    parts = model.get("parts", {}) or {}

    def walk(node, where):
        if node is None:
            return
        if not isinstance(node, dict):
            problems.append(f"{where}: node must be an object")
            return
        kind = node.get("type", "group")
        if kind not in NODE_TYPES:
            problems.append(f"{where}: unknown type '{kind}'")
            return
        if kind == "split":
            if node.get("axis", "y") not in AXES:
                problems.append(f"{where}: bad split axis")
            for i, sl in enumerate(node.get("slices", [])):
                walk(sl.get("node"), f"{where}/slice{i}")
        elif kind == "repeat":
            walk(node.get("node"), f"{where}/repeat")
        elif kind == "group":
            for i, c in enumerate(node.get("children", [])):
                walk(c, f"{where}/{i}")
        elif kind == "socket":
            for entry in node.get("of", []) or []:
                name = str(entry).partition(":")[0]
                if name not in parts:
                    problems.append(f"{where}: no part named '{name}'")
            if not node.get("of") and not any(
                    p.get("tag") == node.get("tag") for p in parts.values()):
                problems.append(f"{where}: nothing tagged '{node.get('tag')}'")

    walk(model.get("root"), "root")
    for name, part in parts.items():
        walk(part, f"parts/{name}")
    return problems
