#!/usr/bin/env python3
"""
Building editor - a visual editor for *generative* city models.

    python scripts/buildingeditor/editor.py                       # a new model
    python scripts/buildingeditor/editor.py scripts/citybuilder/models/warehouse.json

What is being edited is not a building but a **rule**: a tree of nodes that
splits, repeats and attaches its way into a family of buildings. The screen is
laid out around the one difficulty that creates - you drag an instance, but you
author a rule:

  * the three orthographic views are where splits and insets are dragged,
    because a split is a plane and a plane is a line seen edge-on;
  * the 3D view is for judging shape, and paints back faces red so a quad wound
    the wrong way shows up here rather than as a blank face in the plot;
  * the variant strip along the bottom draws the same rule on half a dozen plot
    shapes and seeds at once, live, so a rule that only works on a square plot
    cannot hide;
  * `Render` runs the real line_gl on the current instance, which is the only
    preview that tells the truth about hidden lines and hatching.

Saving into `scripts/citybuilder/models/` is all it takes for `gen_city.py` to
pick the model up: `--density-NAME`, `--models` and `gen_model.py NAME` work on
it immediately.
"""

import copy
import json
import re
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QFont, QKeySequence
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog,
                               QDockWidget, QDoubleSpinBox, QFileDialog,
                               QFormLayout, QGridLayout, QHBoxLayout, QLabel,
                               QLineEdit, QMainWindow, QMessageBox, QPushButton,
                               QScrollArea, QSpinBox, QSplitter, QToolBar,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                               QWidget)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import preview                                       # noqa: E402
import views                                         # noqa: E402
from preview import CITY, REPO                       # noqa: E402

sys.path.insert(0, str(CITY))
import grammar                                       # noqa: E402

MODELS_DIR = CITY / "models"

# A repeated node has one path per copy; normalising the index lets the tree
# talk about "that node" while the views highlight every instance of it.
_INSTANCE = re.compile(r"#\d+")

NEW_MODEL = {
    "name": "untitled",
    "doc": "",
    "density": 0.1,
    "fit": "stretch",
    "y_scale": "mean",
    "min_aspect": 0.3,
    "variation": {"rotate90": True, "mirror": True},
    "vars": {"wall": [0.4, 0.7]},
    "root": {
        "id": "root",
        "type": "split",
        "axis": "y",
        "slices": [
            {"size": "$wall", "node": {"id": "walls", "type": "box",
                                       "edges": "under_roof"}},
            {"size": 0.25, "node": {"id": "roof", "type": "gable",
                                    "ridge": "long", "eaves": 0.05,
                                    "tile_rows": 4}},
        ],
    },
    "parts": {},
}

NODE_TEMPLATES = {
    "group": {"type": "group", "children": []},
    "split": {"type": "split", "axis": "y",
              "slices": [{"stretch": 1, "node": {"type": "box"}}]},
    "repeat": {"type": "repeat", "axis": "x", "pitch": 0.25,
               "node": {"type": "box"}},
    "socket": {"type": "socket", "tag": "top", "fill": 1.0},
    "box": {"type": "box", "edges": "no_bottom"},
    "prism": {"type": "prism", "facets": 8},
    "gable": {"type": "gable", "ridge": "long", "eaves": 0.05, "tile_rows": 4},
    "panel": {"type": "panel", "side": "z1"},
    "none": {"type": "none"},
}


def normalise(path: str) -> str:
    return _INSTANCE.sub("#", path or "")


def value_text(v) -> str:
    """A node value as editable text. Ranges and expressions survive intact."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    return json.dumps(v)


def parse_value(text: str):
    """Text back to a value: a number, a `[min, max]` range, or an expression."""
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text                     # an expression such as "$wall * 1.3"


def shift(value, delta: float, resolved=None):
    """Move a value by `delta`, keeping its shape.

    Dragging a handle on a node whose inset is `[0.05, 0.15]` must not throw
    the randomness away and nail it to one number - it shifts the whole range,
    so the variation the model was given survives being edited.
    """
    if isinstance(value, bool) or value is None:
        return round(delta, 6)
    if isinstance(value, (int, float)):
        return round(float(value) + delta, 6)
    if isinstance(value, list) and len(value) == 2:
        return [round(float(value[0]) + delta, 6), round(float(value[1]) + delta, 6)]
    if isinstance(value, dict):
        out = dict(value)
        out["min"] = round(float(value.get("min", 0.0)) + delta, 6)
        out["max"] = round(float(value.get("max", 0.0)) + delta, 6)
        return out
    # An expression cannot be shifted, so it collapses to the number it
    # resolved to. The status bar says so when it happens.
    return round(float(resolved or 0.0) + delta, 6)


class Editor(QMainWindow):
    def __init__(self, path=None):
        super().__init__()
        self.setWindowTitle("building editor")
        self.resize(1500, 950)

        self.model = copy.deepcopy(NEW_MODEL)
        self.path = None
        self.display = None
        self.selected = ""               # a runtime path
        self.nodes = {}                  # normalised path -> (node, parent, key)
        self.undo = []
        self.dirty = False

        self.plot_x = 1.0
        self.plot_z = 1.0
        self.seed = 42

        self._build_ui()
        if path:
            self.load(Path(path))
        else:
            self.refresh(refit=True)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        self.gl = views.GLView()
        self.ortho = {n: views.OrthoView(n) for n in ("top", "front", "side")}
        self.strip = views.VariantStrip()

        grid = QGridLayout()
        grid.setSpacing(3)
        grid.setContentsMargins(3, 3, 3, 3)
        grid.addWidget(self._titled("3D", self.gl), 0, 0)
        grid.addWidget(self._titled("front  (X / Y)", self.ortho["front"]), 0, 1)
        grid.addWidget(self._titled("side  (Z / Y)", self.ortho["side"]), 1, 0)
        grid.addWidget(self._titled("top  (X / Z)", self.ortho["top"]), 1, 1)
        viewport = QWidget()
        viewport.setLayout(grid)

        centre = QSplitter(Qt.Vertical)
        centre.addWidget(viewport)
        centre.addWidget(self.strip)
        centre.setStretchFactor(0, 1)
        self.setCentralWidget(centre)

        self.gl.picked.connect(self.on_picked)
        for v in self.ortho.values():
            v.picked.connect(self.on_picked)
            v.inset_dragged.connect(self.on_inset_drag)
            v.split_dragged.connect(self.on_split_drag)
            v.drag_finished.connect(lambda: self.refresh_variants())
        self.strip.chosen.connect(self.on_variant_chosen)

        self._build_tree_dock()
        self._build_props_dock()
        self._build_toolbar()
        self.statusBar().showMessage("ready")

        self._variant_timer = QTimer(self)
        self._variant_timer.setSingleShot(True)
        self._variant_timer.setInterval(180)
        self._variant_timer.timeout.connect(self._rebuild_variants)

    def _titled(self, title, widget):
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(1)
        label = QLabel(title)
        label.setFont(QFont("Segoe UI", 7))
        label.setStyleSheet("color:#7a7e86; padding:1px 4px;")
        lay.addWidget(label)
        lay.addWidget(widget, 1)
        return box

    def _build_tree_dock(self):
        dock = QDockWidget("model", self)
        dock.setAllowedAreas(Qt.LeftDockWidgetArea)
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(4, 4, 4, 4)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["node", "type"])
        self.tree.setColumnWidth(0, 210)
        self.tree.setIndentation(13)
        self.tree.currentItemChanged.connect(self.on_tree_selection)
        lay.addWidget(self.tree, 1)

        self.add_type = QComboBox()
        self.add_type.addItems(sorted(NODE_TEMPLATES))
        self.add_type.setCurrentText("box")
        row = QHBoxLayout()
        row.addWidget(self.add_type, 1)
        add = QPushButton("add")
        add.clicked.connect(self.on_add_node)
        row.addWidget(add)
        lay.addLayout(row)

        row2 = QHBoxLayout()
        for text, slot in (("slice", self.on_add_slice), ("dup", self.on_duplicate),
                           ("up", lambda: self.on_move(-1)),
                           ("down", lambda: self.on_move(1)),
                           ("del", self.on_delete)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            row2.addWidget(b)
        lay.addLayout(row2)

        dock.setWidget(panel)
        self.addDockWidget(Qt.LeftDockWidgetArea, dock)

    def _build_props_dock(self):
        dock = QDockWidget("properties", self)
        dock.setAllowedAreas(Qt.RightDockWidgetArea)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.props = QWidget()
        self.props_form = QFormLayout(self.props)
        self.props_form.setLabelAlignment(Qt.AlignRight)
        scroll.setWidget(self.props)
        dock.setWidget(scroll)
        dock.setMinimumWidth(310)
        self.addDockWidget(Qt.RightDockWidgetArea, dock)

    def _build_toolbar(self):
        bar = QToolBar("main")
        bar.setMovable(False)
        self.addToolBar(bar)

        for text, slot, shortcut in (
                ("new", self.on_new, QKeySequence.New),
                ("open", self.on_open, QKeySequence.Open),
                ("save", self.on_save, QKeySequence.Save),
                ("save as", self.on_save_as, None)):
            act = QAction(text, self)
            act.triggered.connect(slot)
            if shortcut:
                act.setShortcut(shortcut)
            bar.addAction(act)

        undo = QAction("undo", self)
        undo.setShortcut(QKeySequence.Undo)
        undo.triggered.connect(self.on_undo)
        bar.addAction(undo)
        bar.addSeparator()

        bar.addWidget(QLabel(" plot "))
        self.sx_box = QDoubleSpinBox()
        self.sz_box = QDoubleSpinBox()
        for b, v in ((self.sx_box, self.plot_x), (self.sz_box, self.plot_z)):
            b.setRange(0.05, 8.0)
            b.setSingleStep(0.05)
            b.setDecimals(2)
            b.setValue(v)
            b.valueChanged.connect(self.on_plot_changed)
            bar.addWidget(b)

        bar.addWidget(QLabel("  seed "))
        self.seed_box = QSpinBox()
        self.seed_box.setRange(0, 999999)
        self.seed_box.setValue(self.seed)
        self.seed_box.valueChanged.connect(self.on_seed_changed)
        bar.addWidget(self.seed_box)

        roll = QAction("re-roll", self)
        roll.triggered.connect(lambda: self.seed_box.setValue(
            (self.seed_box.value() + 1) % 1000000))
        bar.addAction(roll)
        bar.addSeparator()

        fit = QAction("fit views", self)
        fit.triggered.connect(lambda: self.refresh(refit=True))
        bar.addAction(fit)

        render = QAction("render (line_gl)", self)
        render.setShortcut("F5")
        render.triggered.connect(self.on_render)
        bar.addAction(render)

    # -------------------------------------------------------------- model
    def snapshot(self):
        self.undo.append(copy.deepcopy(self.model))
        del self.undo[:-60]
        self.dirty = True

    def on_undo(self):
        if not self.undo:
            return
        self.model = self.undo.pop()
        self.refresh()

    def on_new(self):
        self.snapshot()
        self.model = copy.deepcopy(NEW_MODEL)
        self.path = None
        self.refresh(refit=True)

    def on_open(self):
        name, _ = QFileDialog.getOpenFileName(
            self, "open model", str(MODELS_DIR), "grammar models (*.json)")
        if name:
            self.load(Path(name))

    def load(self, path: Path):
        try:
            model = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            QMessageBox.warning(self, "open", f"{path.name}: {exc}")
            return
        self.model = model
        self.path = path
        self.undo.clear()
        self.dirty = False
        self.setWindowTitle(f"building editor - {path.name}")
        self.refresh(refit=True)

    def on_save(self):
        if self.path is None:
            return self.on_save_as()
        self._write(self.path)

    def on_save_as(self):
        suggested = MODELS_DIR / f"{self.model.get('name', 'untitled')}.json"
        name, _ = QFileDialog.getSaveFileName(
            self, "save model", str(suggested), "grammar models (*.json)")
        if name:
            self._write(Path(name))

    def _write(self, path: Path):
        problems = grammar.validate(self.model)
        if problems:
            answer = QMessageBox.question(
                self, "save anyway?",
                "The model does not validate:\n\n  " + "\n  ".join(problems[:6])
                + "\n\ngen_city refuses to load a model that does not validate."
                  "\nSave it anyway?")
            if answer != QMessageBox.Yes:
                return
        path.write_text(json.dumps(self.model, indent=4) + "\n", encoding="utf-8")
        self.path = path
        self.dirty = False
        self.setWindowTitle(f"building editor - {path.name}")
        where = "" if path.parent == MODELS_DIR else "  (outside models/, gen_city will not see it)"
        self.statusBar().showMessage(f"saved {path.name}{where}", 6000)

    # ------------------------------------------------------------ rebuild
    def refresh(self, refit=False):
        """Re-evaluate the model and push it to everything on screen."""
        self.display = preview.build_display(
            self.model, self.plot_x, self.plot_z, self.seed)
        members = self._members(self.selected)
        for v in (self.gl, *self.ortho.values()):
            v.set_display(self.display, refit=refit)
            v.set_selected(self.selected, members)
        self._index_nodes()
        self._rebuild_tree()
        self._rebuild_props()
        self._status()
        self.refresh_variants()

    def refresh_variants(self):
        self._variant_timer.start()

    def _rebuild_variants(self):
        shapes = [(self.plot_x, self.plot_z), (1.0, 1.0), (1.0, 0.4),
                  (0.4, 1.0), (0.6, 0.6), (1.4, 0.9)]
        cells = []
        for i, (sx, sz) in enumerate(shapes):
            seed = self.seed + i * 17
            segs, bounds = preview.iso_points(self.model, sx, sz, seed)
            cells.append((sx, sz, seed, segs, bounds))
        self.strip.set_cells(cells)

    def _status(self):
        bits = []
        if self.display.error:
            bits.append(self.display.error)
        problems = grammar.validate(self.model)
        if problems:
            bits.append(problems[0])
        for w in self.display.warnings[:2]:
            bits.append(w)
        if self.display.geo is not None and not bits:
            bits.append(f"{len(self.display.geo)} primitives"
                        f" - {len(self.display.geo.blocks)} blocks,"
                        f" {len(self.display.geo.rectangles)} quads,"
                        f" {len(self.display.geo.lines)} lines")
        if self.selected:
            bits.append(f"selected: {self.selected}")
            if self.display.boxes and self.selected not in self.display.boxes:
                # A socket picked the other part, or a `when` came up false.
                bits.append("not built at this seed - re-roll to see it")
        self.statusBar().showMessage("   |   ".join(bits))

    # ------------------------------------------------- paths <-> the tree
    def _index_nodes(self):
        """Walk the tree the same way grammar does, recording each node's path.

        The two walks must agree exactly, or clicking a face would select the
        wrong node - so this mirrors `grammar.child_path` and the path each
        node type hands its children.
        """
        self.nodes = {}

        def visit(node, path, parent, key):
            if not isinstance(node, dict):
                return
            self.nodes[normalise(path)] = (node, parent, key)
            kind = node.get("type", "group")
            if kind == "group":
                for i, c in enumerate(node.get("children", [])):
                    visit(c, grammar.child_path(path, c, i), node, i)
            elif kind == "split":
                for i, sl in enumerate(node.get("slices", [])):
                    child = sl.get("node")
                    if child is None:
                        continue
                    sub = f"{path}/s{i}"
                    if "repeat" in sl:
                        visit(child, f"{sub}#0", sl, "node")
                    else:
                        visit(child, grammar.child_path(sub, child, i), sl, "node")
            elif kind == "repeat":
                child = node.get("node")
                if child is not None:
                    visit(child, f"{path}#0", node, "node")

        visit(self.model.get("root"), "", self.model, "root")
        for name, part in (self.model.get("parts") or {}).items():
            # A part is reached through whichever socket picked it, so its own
            # address is that socket's path plus "=name". Index it under a
            # wildcard so the tree can still find it by name.
            visit(part, f"parts/{name}", self.model.get("parts"), name)

    def node_key(self, path):
        """A runtime path reduced to the address of the node that produced it.

        Two things separate the two: a repeated node exists once per copy
        (`piers#2`), and a part is reached through whichever socket picked it
        (`.../stack=vent`) while it is *authored* under `parts/vent`. Both are
        undone here, so a click anywhere lands on the one node you can edit.
        """
        key = normalise(path)
        while "=" in key:
            _, _, tail = key.partition("=")
            name, slash, rest = tail.partition("/")
            key = f"parts/{name}" + (("/" + rest) if slash else "")
        return key

    def _members(self, runtime_path):
        """Every runtime path that is the same node as `runtime_path`."""
        if not runtime_path or self.display is None:
            return set()
        key = self.node_key(runtime_path)
        return {p for p in self.display.boxes if self.node_key(p) == key}

    def _node_for(self, runtime_path):
        return self.nodes.get(self.node_key(runtime_path))

    def _rebuild_tree(self):
        self.tree.blockSignals(True)
        self.tree.clear()

        def add(parent_item, node, path, label):
            if not isinstance(node, dict):
                return
            kind = node.get("type", "group")
            name = node.get("id") or label
            item = QTreeWidgetItem([name, kind])
            item.setData(0, Qt.UserRole, path)
            if node.get("disabled"):
                item.setForeground(0, Qt.gray)
            (parent_item.addChild(item) if parent_item
             else self.tree.addTopLevelItem(item))
            if kind == "group":
                for i, c in enumerate(node.get("children", [])):
                    add(item, c, grammar.child_path(path, c, i), f"child {i}")
            elif kind == "split":
                for i, sl in enumerate(node.get("slices", [])):
                    mode = ("repeat" if "repeat" in sl
                            else "fixed" if "size" in sl else "stretch")
                    value = sl.get("repeat", sl.get("size", sl.get("stretch", 1)))
                    slot = QTreeWidgetItem([f"slice {i}  {mode} {value_text(value)}", ""])
                    slot.setData(0, Qt.UserRole, f"@slice:{path}:{i}")
                    item.addChild(slot)
                    child = sl.get("node")
                    if child is not None:
                        sub = f"{path}/s{i}"
                        cpath = (f"{sub}#0" if "repeat" in sl
                                 else grammar.child_path(sub, child, i))
                        add(slot, child, cpath, f"slice {i}")
            elif kind == "repeat":
                child = node.get("node")
                if child is not None:
                    add(item, child, f"{path}#0", "each")
            item.setExpanded(True)

        add(None, self.model.get("root"), "", "root")

        if self.model.get("parts"):
            parts_item = QTreeWidgetItem(["parts", ""])
            parts_item.setData(0, Qt.UserRole, "@parts")
            self.tree.addTopLevelItem(parts_item)
            for name, part in self.model["parts"].items():
                add(parts_item, part, f"parts/{name}", name)
            parts_item.setExpanded(True)

        self._select_in_tree(self.selected)
        self.tree.blockSignals(False)

    def _select_in_tree(self, path):
        key = self.node_key(path)
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item is None:
                continue
            data = item.data(0, Qt.UserRole)
            if (isinstance(data, str) and not data.startswith("@")
                    and self.node_key(data) == key):
                self.tree.setCurrentItem(item)
                return
            stack += [item.child(i) for i in range(item.childCount())]

    # --------------------------------------------------------- selection
    def on_picked(self, path):
        # The tree hands over an authored address ("parts/vent"); the views hand
        # over a runtime one. Handles and split lines need a runtime path, so
        # settle on one of the instances that actually got built.
        members = self._members(path)
        built = self.display.boxes if self.display else {}
        path = path if path in built else (min(members) if members else path)
        self.selected = path
        for v in (self.gl, *self.ortho.values()):
            v.set_selected(path, members)
        self.tree.blockSignals(True)
        self._select_in_tree(path)
        self.tree.blockSignals(False)
        self._rebuild_props()
        self._status()

    def on_tree_selection(self, item, _prev):
        if item is None:
            return
        data = item.data(0, Qt.UserRole) or ""
        if data.startswith("@"):
            self.selected = ""
            self._rebuild_props(slot=data)
            return
        self.on_picked(data)

    # --------------------------------------------------------- properties
    def _clear_props(self):
        while self.props_form.rowCount():
            self.props_form.removeRow(0)

    def _rebuild_props(self, slot=None):
        self._clear_props()
        if slot and slot.startswith("@slice:"):
            self._slice_props(slot)
            return
        if slot == "@parts":
            self._model_props()
            return
        entry = self._node_for(self.selected)
        if entry is None:
            self._model_props()
            return
        node, _parent, _key = entry
        self._model_props(compact=True)
        self.props_form.addRow(self._rule("node"))
        self._node_props(node)

    def _rule(self, text):
        label = QLabel(text.upper())
        label.setStyleSheet("color:#8a8e96; font-size:9px; padding-top:8px;")
        return label

    def _model_props(self, compact=False):
        m = self.model
        if not compact:
            self.props_form.addRow(self._rule("model"))
            self.props_form.addRow("name", self._line(m, "name"))
            self.props_form.addRow("doc", self._line(m, "doc"))
            self.props_form.addRow("density", self._value(m, "density"))
        self.props_form.addRow("fit", self._combo(m, "fit", ["uniform", "stretch"]))
        self.props_form.addRow("y scale", self._combo(
            m, "y_scale", ["mean", "min", "max", "x", "z"]))
        self.props_form.addRow("min aspect", self._value(m, "min_aspect"))
        var = m.setdefault("variation", {})
        self.props_form.addRow("rotate 90", self._bool(var, "rotate90"))
        self.props_form.addRow("mirror", self._bool(var, "mirror"))
        if not compact:
            self.props_form.addRow(self._rule("vars"))
            for name in list(m.get("vars", {})):
                self.props_form.addRow(name, self._value(m["vars"], name))

    def _node_props(self, node):
        kind = node.get("type", "group")
        self.props_form.addRow("id", self._line(node, "id"))
        self.props_form.addRow("type", self._combo(
            node, "type", sorted(NODE_TEMPLATES), on_change=self._retype))
        self.props_form.addRow("when", self._value(node, "when"))
        self.props_form.addRow("disabled", self._bool(node, "disabled"))
        self.props_form.addRow(self._rule("inset  (fraction of the parent box)"))
        cur = node.get("inset")
        six = self._six(cur)
        names = ("x0", "y0", "z0", "x1", "y1", "z1")
        for i, nm in enumerate(names):
            self.props_form.addRow(nm, self._inset_field(node, i, six[i]))

        self.props_form.addRow(self._rule(kind))
        if kind == "split":
            self.props_form.addRow("axis", self._combo(node, "axis", ["x", "y", "z"]))
            for i, sl in enumerate(node.get("slices", [])):
                self.props_form.addRow(f"slice {i}", self._slice_row(sl))
        elif kind == "repeat":
            self.props_form.addRow("axis", self._combo(node, "axis", ["x", "y", "z"]))
            for k in ("pitch", "min", "max", "gap"):
                self.props_form.addRow(k, self._value(node, k))
        elif kind == "socket":
            self.props_form.addRow("tag", self._line(node, "tag"))
            self.props_form.addRow("fill", self._value(node, "fill"))
            self.props_form.addRow("of", self._list_line(node, "of"))
            parts = ", ".join(self.model.get("parts", {})) or "(none defined)"
            hint = QLabel(f"parts: {parts}")
            hint.setStyleSheet("color:#8a8e96; font-size:9px;")
            self.props_form.addRow("", hint)
        elif kind == "box":
            self.props_form.addRow("edges", self._edges(node, 12))
        elif kind == "panel":
            self.props_form.addRow("side", self._combo(
                node, "side", ["x0", "x1", "y0", "y1", "z0", "z1"]))
            self.props_form.addRow("offset", self._value(node, "offset"))
            self.props_form.addRow("edges", self._edges(node, 4))
        elif kind == "prism":
            for k in ("facets", "flue_width", "crown_widen"):
                self.props_form.addRow(k, self._value(node, k))
            for k in ("crown", "flue", "cap", "base_ring"):
                self.props_form.addRow(k, self._bool(node, k))
        elif kind == "gable":
            self.props_form.addRow("ridge", self._combo(
                node, "ridge", ["long", "x", "z"]))
            for k in ("eaves", "tile_rows"):
                self.props_form.addRow(k, self._value(node, k))
        if kind != "socket":
            # A node only needs a tag and a weight when it is a *part*: that is
            # what a socket matches on, and what it picks between.
            self.props_form.addRow(self._rule("as a part"))
            self.props_form.addRow("tag", self._line(node, "tag"))
            self.props_form.addRow("weight", self._value(node, "weight"))

    def _slice_props(self, slot):
        _, path, index = slot.split(":")
        entry = self._node_for(path)
        if entry is None:
            return
        node = entry[0]
        sl = node["slices"][int(index)]
        self.props_form.addRow(self._rule(f"slice {index} of {node.get('id', 'split')}"))
        self.props_form.addRow("", self._slice_row(sl))
        hint = QLabel("fixed never scales; stretch takes a share of what is left;\n"
                      "repeat takes a share and then tiles at about that pitch.")
        hint.setStyleSheet("color:#8a8e96; font-size:9px;")
        self.props_form.addRow("", hint)
        if "repeat" in sl:
            for k in ("min", "max", "gap"):
                self.props_form.addRow(k, self._value(sl, k))

    # -- small field builders ---------------------------------------------
    def _commit(self):
        self.snapshot()
        self.refresh()

    def _line(self, obj, key):
        w = QLineEdit(str(obj.get(key, "") or ""))

        def done():
            text = w.text().strip()
            if text:
                obj[key] = text
            else:
                obj.pop(key, None)
            self._commit()
        w.editingFinished.connect(done)
        return w

    def _list_line(self, obj, key):
        w = QLineEdit(", ".join(str(x) for x in (obj.get(key) or [])))
        w.setPlaceholderText("chimney:3, vent")

        def done():
            items = [s.strip() for s in w.text().split(",") if s.strip()]
            if items:
                obj[key] = items
            else:
                obj.pop(key, None)
            self._commit()
        w.editingFinished.connect(done)
        return w

    def _value(self, obj, key):
        w = QLineEdit(value_text(obj.get(key)))
        w.setPlaceholderText('0.3   or   [0.2, 0.5]   or   "$wall * 1.3"')

        def done():
            v = parse_value(w.text())
            if v is None:
                obj.pop(key, None)
            else:
                obj[key] = v
            self._commit()
        w.editingFinished.connect(done)
        return w

    def _bool(self, obj, key):
        w = QCheckBox()
        w.setChecked(bool(obj.get(key)))
        w.toggled.connect(lambda on: (obj.__setitem__(key, on), self._commit()))
        return w

    def _combo(self, obj, key, options, on_change=None):
        w = QComboBox()
        w.addItems(options)
        cur = str(obj.get(key, options[0]))
        if cur in options:
            w.setCurrentText(cur)

        def done(text):
            old = obj.get(key)
            obj[key] = text
            if on_change:
                on_change(obj, old, text)
            self._commit()
        w.currentTextChanged.connect(done)
        return w

    def _retype(self, node, old, new):
        """Changing a node's type keeps what still applies and drops the rest."""
        keep = {"id", "type", "inset", "when", "disabled", "color", "tag", "weight"}
        for k in list(node):
            if k not in keep:
                node.pop(k)
        node.update({k: v for k, v in NODE_TEMPLATES[new].items() if k not in node})

    def _six(self, value):
        if value is None:
            return [0.0] * 6
        if isinstance(value, (int, float, str)):
            return [value] * 6
        if len(value) == 3:
            return list(value) + list(value)
        return list(value)

    def _inset_field(self, node, index, current):
        w = QLineEdit(value_text(current))

        def done():
            six = self._six(node.get("inset"))
            v = parse_value(w.text())
            six[index] = 0.0 if v is None else v
            node["inset"] = six
            self._commit()
        w.editingFinished.connect(done)
        return w

    def _slice_row(self, sl):
        box = QWidget()
        lay = QHBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        mode = QComboBox()
        mode.addItems(["fixed", "stretch", "repeat"])
        mode.setCurrentText("repeat" if "repeat" in sl
                            else "fixed" if "size" in sl else "stretch")
        field = QLineEdit(value_text(sl.get("repeat", sl.get("size", sl.get("stretch", 1)))))

        def apply():
            value = parse_value(field.text())
            for k in ("size", "stretch", "repeat"):
                sl.pop(k, None)
            key = {"fixed": "size", "stretch": "stretch", "repeat": "repeat"}[
                mode.currentText()]
            sl[key] = 1 if value is None else value
            self._commit()
        mode.currentTextChanged.connect(lambda _: apply())
        field.editingFinished.connect(apply)
        lay.addWidget(mode)
        lay.addWidget(field, 1)
        return box

    def _edges(self, node, count):
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        combo = QComboBox()
        presets = sorted(grammar.EDGE_PRESETS)
        combo.addItems(presets + ["custom"])
        cur = node.get("edges", "no_bottom" if count == 12 else "all")
        combo.setCurrentText(cur if isinstance(cur, str) else "custom")
        lay.addWidget(combo)

        checks = QWidget()
        clay = QGridLayout(checks)
        clay.setContentsMargins(0, 0, 0, 0)
        clay.setSpacing(1)
        flags = (list(grammar.EDGE_PRESETS.get(cur, [1] * count))
                 if isinstance(cur, str) else list(cur))
        flags = (flags + [1] * count)[:count]
        boxes = []
        for i in range(count):
            cb = QCheckBox(str(i))
            cb.setChecked(bool(flags[i]))
            clay.addWidget(cb, i // 4, i % 4)
            boxes.append(cb)
        lay.addWidget(checks)
        checks.setVisible(combo.currentText() == "custom")

        def on_combo(text):
            checks.setVisible(text == "custom")
            if text != "custom":
                node["edges"] = text
                self._commit()

        def on_check():
            node["edges"] = [1 if b.isChecked() else 0 for b in boxes]
            self._commit()
        combo.currentTextChanged.connect(on_combo)
        for cb in boxes:
            cb.toggled.connect(lambda _: on_check())
        return box

    # ----------------------------------------------------- tree editing
    def _current_entry(self):
        return self._node_for(self.selected)

    def on_add_node(self):
        entry = self._current_entry()
        template = copy.deepcopy(NODE_TEMPLATES[self.add_type.currentText()])
        template["id"] = self._fresh_id(template["type"])
        if entry is None:
            return
        node, _, _ = entry
        kind = node.get("type", "group")
        self.snapshot()
        if kind == "group":
            node.setdefault("children", []).append(template)
        elif kind == "repeat":
            node["node"] = template
        elif kind == "split":
            node.setdefault("slices", []).append({"stretch": 1, "node": template})
        else:
            # Anything else is a leaf, so wrap it: the new node becomes its
            # sibling under a group that takes the leaf's place.
            parent, key = entry[1], entry[2]
            clone = copy.deepcopy(node)
            group = {"id": self._fresh_id("group"), "type": "group",
                     "children": [clone, template]}
            if isinstance(key, int):
                parent["children"][key] = group
            else:
                parent[key] = group
        self.refresh()

    def on_add_slice(self):
        entry = self._current_entry()
        if entry is None or entry[0].get("type") != "split":
            self.statusBar().showMessage("select a split node first", 4000)
            return
        self.snapshot()
        entry[0].setdefault("slices", []).append(
            {"stretch": 1, "node": {"id": self._fresh_id("box"), "type": "box"}})
        self.refresh()

    def on_duplicate(self):
        entry = self._current_entry()
        if entry is None:
            return
        node, parent, key = entry
        if not isinstance(key, int):
            self.statusBar().showMessage("only a group's children can be duplicated",
                                         4000)
            return
        self.snapshot()
        clone = copy.deepcopy(node)
        clone["id"] = self._fresh_id(clone.get("type", "node"))
        parent["children"].insert(key + 1, clone)
        self.refresh()

    def on_move(self, step):
        entry = self._current_entry()
        if entry is None:
            return
        _node, parent, key = entry
        if not isinstance(key, int):
            return
        kids = parent["children"]
        j = key + step
        if 0 <= j < len(kids):
            self.snapshot()
            kids[key], kids[j] = kids[j], kids[key]
            self.refresh()

    def on_delete(self):
        entry = self._current_entry()
        if entry is None or self.selected == "":
            self.statusBar().showMessage("the root cannot be deleted", 4000)
            return
        _node, parent, key = entry
        self.snapshot()
        if isinstance(key, int):
            del parent["children"][key]
        elif key == "node":
            parent.pop("node", None)
        else:
            parent.pop(key, None)
        self.selected = ""
        self.refresh()

    def _fresh_id(self, kind):
        used = set(self.nodes)
        n = 1
        while f"{kind}{n}" in used or any(
                e[0].get("id") == f"{kind}{n}" for e in self.nodes.values()):
            n += 1
        return f"{kind}{n}"

    # --------------------------------------------------------- dragging
    def on_inset_drag(self, path, index, delta_world):
        """A handle moved: turn a world distance into a fraction of the box."""
        entry = self._node_for(path)
        box = (self.display.boxes or {}).get(path)
        if entry is None or box is None:
            return
        node = entry[0]
        axis = index % 3
        in_lo, in_hi = box[0], box[1]
        size = in_hi[axis] - in_lo[axis]
        if size <= 1e-9:
            return
        # A handle on the high side moves outwards as its inset *shrinks*.
        d = delta_world / size * (-1.0 if index >= 3 else 1.0)
        six = self._six(node.get("inset"))
        resolved = self.display.decisions.get(f"{path}:inset{index}")
        was_expr = isinstance(six[index], str)
        six[index] = shift(six[index], d, resolved)
        node["inset"] = six
        self.dirty = True
        self._refresh_geometry()
        if was_expr:
            self.statusBar().showMessage(
                "that inset was an expression; dragging replaced it with a number",
                5000)

    def on_split_drag(self, path, index, delta_world):
        """A split boundary moved: adjust whichever neighbouring slice is fixed."""
        entry = self._node_for(path)
        if entry is None or self.display.geo is None:
            return
        node = entry[0]
        world_axis = self.display.splits[path][0]
        frame = self.display.geo.frame
        scale = (frame.fx, frame.fy, frame.fz)[world_axis]
        if abs(scale) < 1e-9:
            return
        delta = delta_world / scale        # world units back to normalised ones

        slices = node.get("slices", [])
        if index < len(slices) and "size" in slices[index]:
            target, sign = slices[index], 1.0
        elif index + 1 < len(slices) and "size" in slices[index + 1]:
            target, sign = slices[index + 1], -1.0
        else:
            self.statusBar().showMessage(
                "both slices here stretch - nothing fixed to drag; "
                "set one to 'fixed' first", 5000)
            return
        key = f"{path}:slice{slices.index(target)}"
        target["size"] = shift(target["size"], sign * delta,
                               self.display.decisions.get(key))
        self.dirty = True
        self._refresh_geometry()

    def _refresh_geometry(self):
        """The fast path used while dragging: geometry only, no tree rebuild."""
        self.display = preview.build_display(
            self.model, self.plot_x, self.plot_z, self.seed)
        members = self._members(self.selected)
        for v in (self.gl, *self.ortho.values()):
            v.set_display(self.display)
            v.set_selected(self.selected, members)
        self._status()

    # ----------------------------------------------------------- toolbar
    def on_plot_changed(self, _=None):
        self.plot_x = self.sx_box.value()
        self.plot_z = self.sz_box.value()
        self.refresh()

    def on_seed_changed(self, value):
        self.seed = value
        self.refresh()

    def on_variant_chosen(self, sx, sz, seed):
        self.sx_box.setValue(sx)
        self.sz_box.setValue(sz)
        self.seed_box.setValue(seed)

    def on_render(self):
        try:
            svg, note = preview.render_svg(
                self.model, self.plot_x, self.plot_z, self.seed,
                REPO / "scenes")
        except Exception as exc:
            QMessageBox.warning(self, "render", str(exc))
            return
        self.statusBar().showMessage(f"{note}   ->   {svg}", 8000)
        self._show_svg(svg)

    def _show_svg(self, svg_path):
        from PySide6.QtSvgWidgets import QSvgWidget
        if getattr(self, "_svg_dialog", None) is None:
            self._svg_dialog = QDialog(self)
            self._svg_dialog.setWindowTitle("line_gl render")
            self._svg_dialog.resize(660, 700)
            lay = QVBoxLayout(self._svg_dialog)
            self._svg_widget = QSvgWidget()
            lay.addWidget(self._svg_widget)
            note = QLabel("Hidden lines removed and hatched, exactly as it will "
                          "plot.\nHatch spacing is in px on the page, so one "
                          "building filling the sheet\ngets far more lines "
                          "than it would in a city.")
            note.setStyleSheet("color:#7a7e86; font-size:10px;")
            lay.addWidget(note)
        self._svg_widget.load(str(svg_path))
        self._svg_dialog.show()
        self._svg_dialog.raise_()

    def closeEvent(self, ev):
        if self.dirty:
            answer = QMessageBox.question(
                self, "unsaved changes", "Save before closing?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel)
            if answer == QMessageBox.Cancel:
                ev.ignore()
                return
            if answer == QMessageBox.Yes:
                self.on_save()
        ev.accept()


def main():
    views.configure_surface()
    app = QApplication(sys.argv)
    app.setApplicationName("building editor")
    path = sys.argv[1] if len(sys.argv) > 1 else None
    win = Editor(path)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
