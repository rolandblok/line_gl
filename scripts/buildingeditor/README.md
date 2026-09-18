# buildingeditor

A visual editor for **generative** city models. What it edits is not a building
but a *rule*: a tree of nodes that splits, repeats and attaches its way into a
family of buildings. Saving one into `scripts/citybuilder/models/` is all it
takes for `gen_city.py` to start using it.

```sh
pip install PySide6
python scripts/buildingeditor/editor.py                                    # a new model
python scripts/buildingeditor/editor.py scripts/citybuilder/models/warehouse.json
```

## Layout

```
scripts/buildingeditor/
    editor.py    the window: tree, properties, file I/O, and the drag handlers
    views.py     the 3D view, the three orthographic views, the variant strip
    preview.py   model -> drawable geometry, and model -> a real line_gl render

scripts/citybuilder/
    grammar.py   the runtime: what a node tree means. Shared with gen_city.
    models/*.json  grammar models, auto-discovered next to the *.py ones
```

`grammar.py` lives with the city, not with the editor, on purpose: `gen_city`
and the editor call the same `grammar.evaluate`, so there is no second
implementation for the editor to drift away from. What you drag is what the
city builds.

## The screen

|  |  |
|---|---|
| **3D** | orbit with the left button, pan with the middle, wheel to zoom. Back faces are painted **red** - see *Winding* below. |
| **front / side / top** | orthographic, and *not* read-only. A split is a plane, and a plane seen edge-on is a line, so this is where splits and insets are dragged. |
| **variant strip** | the same rule on six plot shapes and seeds at once, live. Click one to adopt its plot and seed. |
| **tree / properties** | the node tree, and every field of the selected node. |

Two things are draggable in the orthographic views:

- **orange squares** on the selected node's box edges move its `inset`;
- **blue diamonds** on a split boundary move that slice's size.

They are separate markers because a node that fills a slice has its edge handle
in exactly the same place as the boundary. Dragging snaps to 1/32 of a lot;
hold **shift** for free movement.

Clicking any face selects the node that drew it - including inside a repeat
(every copy lights up) and inside a part reached through a socket.

`render (line_gl)` (**F5**) writes a scene, runs the real renderer and shows the
SVG. That is the only preview that tells the truth about hidden lines and
hatching; the 3D view is shaded solids and cannot.

## The model format

A grammar model is a JSON file. Everything in it is relative: **each node is
handed a box by its parent and expresses itself as a fraction of that box.**
Nothing stores an absolute coordinate, which is what lets one model cover a
1 x 1 plot and a 1.0 x 0.4 strip. Nodes work in a *normalised lot* - x and z run
0..1 across the plot, and y is in the same unit, so `"size": 0.6` is six tenths
of a plot width tall.

```json
{
    "name": "warehouse",
    "density": 0.12,
    "fit": "stretch",
    "min_aspect": 0.3,
    "variation": { "rotate90": true, "mirror": true },
    "vars": { "wall": [0.38, 0.62], "roof": "$wall * 0.55" },
    "root": { "type": "split", "axis": "y", "slices": [ ... ] },
    "parts": { "chimney": { "type": "prism", "tag": "ridge" } }
}
```

### Node types

| type | what it does |
|---|---|
| `group` | passes its box to every child |
| `split` | subdivides its box along one axis into slices |
| `repeat` | tiles one child along an axis, count derived from the space |
| `socket` | an attach point: picks a part by tag and builds it in its box |
| `box` | a solid block filling the box |
| `prism` | an n-sided prism inscribed in the box (reads as a cylinder) |
| `gable` | a pitched roof filling the box, with courses of tiles |
| `panel` | a single quad on one face, lifted clear of it - a door or a sign |
| `none` | nothing; useful as a spacer slice |

Every node also takes `inset` (six fractions `[x0, y0, z0, x1, y1, z1]`, or one
number, or three; **negative grows** the box instead of shrinking it), `when` (a
probability that it exists at all), `disabled`, and `id`.

### Splits: fixed, stretch, repeat

This is the whole of "scales and duplicates in the direction you set". A slice
is one of three things:

```json
{ "size": 0.1 }        // fixed   - never scales
{ "stretch": 1 }       // stretch - takes a share of whatever is left
{ "repeat": 0.4 }      // repeat  - takes a share, then tiles at about that pitch
```

so a plinth stays a plinth while the wall above it grows, and a wider plot gets
*more* bays rather than wider ones. The pitch is a wish, not a law: the count is
rounded to fit and the real pitch follows, so the last bay is never a half bay.
If the fixed slices alone overflow the box, they are scaled back proportionally
rather than overrunning it.

### Sockets: attach points

A socket is a node like any other, so its box is positioned by the ordinary
inset and split machinery. It then picks one of the model's `parts`:

```json
{ "type": "socket", "tag": "ridge", "fill": 0.75, "inset": [0.72, 0, 0.38, 0.16, -1.1, 0.38] }
```

`fill` is the chance it is used at all; the part is chosen from those whose
`tag` matches, weighted by their `weight`, or from an explicit
`"of": ["chimney:3", "vent"]`. A socket inside a repeated slice is instantiated
once per copy, so "a vent on every bay" costs nothing extra and each one rolls
its own dice.

### Values: numbers, ranges, expressions

Any numeric field accepts three forms, and the editor's fields take all three:

```json
0.35                      a number
[0.3, 0.6]                a range, rolled per instance
{"min": 3, "max": 6, "int": true}     a range with a step or rounded to a whole
"$wall * 1.3"             an expression over the model's vars
```

Expressions are how one part relates to another - a chimney 1.5 ridges tall,
rather than 1.5 of nothing. `vars` are resolved once per instance in declaration
order, so a later var may refer to an earlier one. They are also the model's
tunable parameters: `model_params` in `city_config.json` overrides them exactly
as it overrides a python model's `DEFAULTS`.

**Dragging a handle keeps the shape of the value.** If an inset is
`[0.05, 0.15]`, dragging shifts the whole range rather than nailing it to one
number, so the variation the model was given survives being edited.

### Fitting a plot

A plot is a slice of a block and is often a 1.0 x 0.4 strip:

- `"fit": "stretch"` scales x and z independently - fine for a boxy hall;
- `"fit": "uniform"` uses one scale, centred - keeps a round chimney round;
- `"min_aspect"` makes the model *refuse* a plot narrower than that, which is
  what a real city does: a big shed does not go on a narrow strip;
- `"y_scale"` (`mean`/`min`/`max`/`x`/`z`) sets what height is measured
  against - on a stretched strip, x alone would make a tower and z a bungalow.

`variation` turns the model on its plot (`rotate90`, `mirror`) so one authored
shape covers four orientations. The three main views always draw the model
*upright*, with variation off - a handle dragged in a mirrored view would move
the opposite way from the mouse - and the variant strip is where you see it
turned.

## Determinism

Every random choice is drawn from `hash(seed, node path, key)` rather than from
a running stream. Two consequences, both of which matter while editing:

- adding a node perturbs that node and nothing else, so the rest of the city
  does not reshuffle while you are mid-edit;
- every decision is addressable, which is what lets the editor pin one.

A node inside a repeat has one path per copy (`piers#2`), and a part has the
path of whichever socket picked it (`.../stack=vent`), while it is authored
under `parts/vent`. The editor undoes both when it maps a click to a node.

## Winding

`line_gl` reads a triangle normal as `(b - a) x (c - a)` and back-face culls
*before* it hatches, so a quad wound the wrong way still draws its edges but is
never shaded - it comes out blank next to correctly wound faces, which is easy
to miss until it is on paper. The 3D view paints back faces red so that shows up
here instead. Every quad the grammar emits goes through one helper that winds it
away from a point known to be inside the solid, so this should only ever appear
if something is inside out by construction.

## What it deliberately does not do

No general node graph (a tree is enough, and far easier to edit visually), no
booleans, no curves, and no expression language beyond arithmetic over vars.
The grammar aims at most buildings, not all of them: a hand-written `*.py` model
remains the escape hatch, and `factory.py`'s flue - a real recess cut into the
chimney crown - is a fair example of what still belongs there.

## Known limits

- Dragging edits the *first built* instance of a repeated node; the edit applies
  to the rule, so every copy moves. That is the intent, but it means you cannot
  move one bay on its own.
- `undo` is a snapshot stack of the whole model (60 deep) and there is no redo.
- The properties panel writes on `editingFinished`, so a field only takes effect
  when it loses focus or you press enter.
