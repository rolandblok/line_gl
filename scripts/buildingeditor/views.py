#!/usr/bin/env python3
"""
The four views, and the variant strip.

GLView is the 3D one: hardware-accelerated, orbit with the mouse, and it paints
back faces red so a quad wound the wrong way is obvious here instead of coming
out blank in the plot.

OrthoView is the other three. They are deliberately *not* read-only inspectors:
a split is a plane, and a plane is a line in an orthographic view, so this is
where splits and insets are dragged. Precision lives here; the 3D view is for
judging the shape.

VariantStrip is the reason the whole thing works: the same model drawn at half
a dozen plot shapes and seeds at once, all live. Editing one instance while
authoring a rule is only safe when you can see the rule's other outcomes.
"""

import math

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (QBrush, QColor, QFont, QPainter, QPainterPath, QPen,
                           QPolygonF, QSurfaceFormat)
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QWidget

# PySide6 exposes the GL entry points but not the enum values, so the handful
# we need are spelled out. They are fixed by the OpenGL spec.
GL_DEPTH_TEST = 0x0B71
GL_CULL_FACE = 0x0B44
GL_FRONT = 0x0404
GL_BACK = 0x0405
GL_COLOR_BUFFER_BIT = 0x4000
GL_DEPTH_BUFFER_BIT = 0x0100
GL_PROJECTION = 0x1701
GL_MODELVIEW = 0x1700
GL_QUADS = 0x0007
GL_LINES = 0x0001
GL_POLYGON_OFFSET_FILL = 0x8037
GL_MULTISAMPLE = 0x809D
GL_LEQUAL = 0x0203

SELECT = QColor(226, 122, 25)
BACKFACE = (0.78, 0.32, 0.30)


def configure_surface():
    """Ask for a compatibility profile before the application is created.

    Immediate mode is plenty for a few hundred primitives and saves the whole
    shader/VBO apparatus; a prototype does not need a renderer of its own.
    """
    fmt = QSurfaceFormat()
    fmt.setVersion(2, 1)
    fmt.setProfile(QSurfaceFormat.CompatibilityProfile)
    fmt.setDepthBufferSize(24)
    fmt.setSamples(4)
    QSurfaceFormat.setDefaultFormat(fmt)


# ---------------------------------------------------------------------------
# Small matrix helpers - orbit camera and picking share one convention
# ---------------------------------------------------------------------------

def _basis(azimuth_deg, elevation_deg):
    """World-space right / up / forward of the orbit camera."""
    a, e = math.radians(azimuth_deg), math.radians(elevation_deg)
    ca, sa, ce, se = math.cos(a), math.sin(a), math.cos(e), math.sin(e)
    # Camera-to-world, the transpose of Rx(e) * Ry(-a).
    right = (ca, 0.0, -sa)
    up = (sa * se, ce, ca * se)
    back = (sa * ce, -se, ca * ce)      # from the target towards the eye
    return right, up, back


class GLView(QOpenGLWidget):
    """Orbiting 3D view. Left drag turns, middle drag pans, wheel zooms."""

    picked = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.gl = None
        self.display = None
        self.selected = ""
        self.members = set()
        self.azimuth = 45.0
        self.elevation = 25.0
        self.distance = 3.0
        self.centre = (0.0, 0.5, 0.0)
        self.fov = 35.0
        self._last = None
        self._button = None
        self.setMinimumSize(200, 160)
        self.setFocusPolicy(Qt.StrongFocus)

    # -- data --------------------------------------------------------------
    def set_display(self, display, refit=False):
        self.display = display
        if refit and display is not None and display.geo is not None:
            self.frame_on(display)
        self.update()

    def frame_on(self, display):
        self.centre = display.centre()
        self.distance = max(display.radius() * 4.2, 0.4)
        self.update()

    def set_selected(self, path, members=None):
        # `members` is every runtime instance of the selected node: a node
        # inside a repeat exists many times over, and selecting it should light
        # up all of them, not just the first bay.
        self.selected = path or ""
        self.members = set(members) if members else ({path} if path else set())
        self.update()

    # -- GL ----------------------------------------------------------------
    def initializeGL(self):
        from PySide6.QtGui import QOpenGLContext
        from PySide6.QtOpenGL import (QOpenGLVersionFunctionsFactory,
                                      QOpenGLVersionProfile)
        profile = QOpenGLVersionProfile()
        profile.setVersion(2, 1)
        profile.setProfile(QSurfaceFormat.CompatibilityProfile)
        self.gl = QOpenGLVersionFunctionsFactory.get(
            profile, QOpenGLContext.currentContext())
        if self.gl is None:
            return
        self.gl.initializeOpenGLFunctions()
        self.gl.glEnable(GL_DEPTH_TEST)
        self.gl.glDepthFunc(GL_LEQUAL)
        self.gl.glEnable(GL_MULTISAMPLE)
        self.gl.glClearColor(0.97, 0.97, 0.96, 1.0)

    def paintGL(self):
        gl = self.gl
        if gl is None:
            return
        w = max(self.width(), 1)
        h = max(self.height(), 1)
        gl.glViewport(0, 0, int(w * self.devicePixelRatio()),
                      int(h * self.devicePixelRatio()))
        gl.glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT)

        near = max(self.distance * 0.01, 1e-3)
        far = self.distance * 10.0 + 10.0
        t = near * math.tan(math.radians(self.fov) / 2.0)
        gl.glMatrixMode(GL_PROJECTION)
        gl.glLoadIdentity()
        gl.glFrustum(-t * w / h, t * w / h, -t, t, near, far)

        gl.glMatrixMode(GL_MODELVIEW)
        gl.glLoadIdentity()
        gl.glTranslatef(0.0, 0.0, -self.distance)
        gl.glRotatef(self.elevation, 1.0, 0.0, 0.0)
        gl.glRotatef(-self.azimuth, 0.0, 1.0, 0.0)
        gl.glTranslatef(-self.centre[0], -self.centre[1], -self.centre[2])

        self._draw_ground(gl)
        if self.display is None:
            return

        gl.glEnable(GL_POLYGON_OFFSET_FILL)
        gl.glPolygonOffset(1.0, 1.0)
        gl.glEnable(GL_CULL_FACE)

        # Front faces, flat-shaded by the city's own light direction.
        gl.glCullFace(GL_BACK)
        gl.glBegin(GL_QUADS)
        for f in self.display.faces:
            s = f.shade
            if f.path and f.path in self.members:
                gl.glColor3f(1.0, 0.72, 0.42)
            else:
                gl.glColor3f(s, s, s * 0.97)
            for p in f.pts:
                gl.glVertex3f(p[0], p[1], p[2])
            if len(f.pts) == 3:                 # keep GL_QUADS happy
                gl.glVertex3f(*f.pts[2])
        gl.glEnd()

        # Back faces in red. line_gl culls before it hatches, so anything red
        # here draws its edges in the plot but never takes a hatch - it comes
        # out blank next to its neighbours, which is easy to miss on paper.
        gl.glCullFace(GL_FRONT)
        gl.glBegin(GL_QUADS)
        gl.glColor3f(*BACKFACE)
        for f in self.display.faces:
            for p in f.pts:
                gl.glVertex3f(p[0], p[1], p[2])
            if len(f.pts) == 3:
                gl.glVertex3f(*f.pts[2])
        gl.glEnd()
        gl.glDisable(GL_CULL_FACE)
        gl.glDisable(GL_POLYGON_OFFSET_FILL)

        gl.glBegin(GL_LINES)
        for s in self.display.segs:
            if s.path and s.path in self.members:
                gl.glColor3f(0.89, 0.48, 0.10)
            elif s.on:
                gl.glColor3f(0.08, 0.08, 0.10)
            else:
                gl.glColor3f(0.72, 0.74, 0.78)   # switched off: not in the plot
            gl.glVertex3f(*s.a)
            gl.glVertex3f(*s.b)
        gl.glEnd()

    def _draw_ground(self, gl):
        gl.glBegin(GL_LINES)
        gl.glColor3f(0.85, 0.85, 0.84)
        n, step = 10, 0.25
        for i in range(-n, n + 1):
            gl.glVertex3f(i * step, 0.0, -n * step)
            gl.glVertex3f(i * step, 0.0, n * step)
            gl.glVertex3f(-n * step, 0.0, i * step)
            gl.glVertex3f(n * step, 0.0, i * step)
        gl.glEnd()

    # -- interaction -------------------------------------------------------
    def mousePressEvent(self, ev):
        self._last = ev.position()
        self._button = ev.button()
        if ev.button() == Qt.LeftButton:
            self._press = ev.position()

    def mouseMoveEvent(self, ev):
        if self._last is None:
            return
        p = ev.position()
        dx = p.x() - self._last.x()
        dy = p.y() - self._last.y()
        self._last = p
        if self._button == Qt.LeftButton:
            self.azimuth = (self.azimuth - dx * 0.4) % 360.0
            self.elevation = max(-89.0, min(89.0, self.elevation + dy * 0.4))
        elif self._button in (Qt.MiddleButton, Qt.RightButton):
            right, up, _ = _basis(self.azimuth, self.elevation)
            k = self.distance * 0.0018
            self.centre = tuple(self.centre[i] - right[i] * dx * k + up[i] * dy * k
                                for i in range(3))
        self.update()

    def mouseReleaseEvent(self, ev):
        if (ev.button() == Qt.LeftButton and self._last is not None
                and (ev.position() - self._press).manhattanLength() < 4):
            hit = self._pick(ev.position())
            self.picked.emit(hit or "")
        self._last = None
        self._button = None

    def wheelEvent(self, ev):
        self.distance *= 0.88 if ev.angleDelta().y() > 0 else 1.0 / 0.88
        self.distance = max(self.distance, 0.05)
        self.update()

    def _pick(self, pos):
        """Ray-cast on the CPU: a few hundred quads, once per click."""
        if self.display is None:
            return None
        right, up, back = _basis(self.azimuth, self.elevation)
        eye = tuple(self.centre[i] + back[i] * self.distance for i in range(3))
        w, h = max(self.width(), 1), max(self.height(), 1)
        t = math.tan(math.radians(self.fov) / 2.0)
        nx = (2.0 * pos.x() / w - 1.0) * t * (w / h)
        ny = (1.0 - 2.0 * pos.y() / h) * t
        d = tuple(right[i] * nx + up[i] * ny - back[i] for i in range(3))

        best, best_t = None, float("inf")
        for f in self.display.faces:
            pts = f.pts
            for tri in ((0, 1, 2), (0, 2, 3))[:1 if len(pts) == 3 else 2]:
                hit = _ray_triangle(eye, d, pts[tri[0]], pts[tri[1]], pts[tri[2]])
                if hit is not None and hit < best_t:
                    best, best_t = f.path, hit
        return best


def _ray_triangle(orig, dir, a, b, c):
    """Moller-Trumbore, both sides - a back-facing quad must still be clickable."""
    e1 = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
    e2 = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
    p = (dir[1] * e2[2] - dir[2] * e2[1],
         dir[2] * e2[0] - dir[0] * e2[2],
         dir[0] * e2[1] - dir[1] * e2[0])
    det = e1[0] * p[0] + e1[1] * p[1] + e1[2] * p[2]
    if abs(det) < 1e-12:
        return None
    inv = 1.0 / det
    s = (orig[0] - a[0], orig[1] - a[1], orig[2] - a[2])
    u = (s[0] * p[0] + s[1] * p[1] + s[2] * p[2]) * inv
    if u < -1e-6 or u > 1.0 + 1e-6:
        return None
    q = (s[1] * e1[2] - s[2] * e1[1],
         s[2] * e1[0] - s[0] * e1[2],
         s[0] * e1[1] - s[1] * e1[0])
    v = (dir[0] * q[0] + dir[1] * q[1] + dir[2] * q[2]) * inv
    if v < -1e-6 or u + v > 1.0 + 1e-6:
        return None
    t = (e2[0] * q[0] + e2[1] * q[1] + e2[2] * q[2]) * inv
    return t if t > 1e-6 else None


# ---------------------------------------------------------------------------
# The orthographic side views - where rules get edited
# ---------------------------------------------------------------------------

# name -> (u world axis, v world axis, v flipped, depth axis, nearer is bigger)
PLANES = {
    "top":   (0, 2, False, 1, True),      # looking down  -Y : x right, z down
    "front": (0, 1, True, 2, True),       # looking along -Z : x right, y up
    "side":  (2, 1, True, 0, True),       # looking along -X : z right, y up
}
HANDLE = 4.5        # px, the square on a box edge
MARK = 5.0          # px, the diamond on a split boundary


class OrthoView(QWidget):
    """One orthographic view, with handles and split lines you can drag."""

    picked = Signal(str)
    inset_dragged = Signal(str, int, float)     # node path, inset index, delta
    split_dragged = Signal(str, int, float)     # split path, boundary, delta
    drag_finished = Signal()

    def __init__(self, plane="front", parent=None):
        super().__init__(parent)
        self.plane = plane
        self.display = None
        self.selected = ""
        self.members = set()
        self.scale = 220.0
        self.pan = [0.0, 0.0]
        self.snap = 1.0 / 32.0
        self._want_fit = True
        self._drag = None
        self._last = None
        self.setMinimumSize(160, 140)
        self.setMouseTracking(True)
        self.setAutoFillBackground(True)

    # -- data --------------------------------------------------------------
    def set_display(self, display, refit=False):
        self.display = display
        if refit:
            self._want_fit = True
        self.update()

    def set_selected(self, path, members=None):
        self.selected = path or ""
        self.members = set(members) if members else ({path} if path else set())
        self.update()

    def fit(self):
        # Laying out happens after construction, so a fit asked for early would
        # frame the model on the placeholder size. It is deferred to the first
        # paint that has a real widget to fit into.
        if self.display is None or self.display.geo is None or self.width() < 60:
            return
        self._want_fit = False
        ua, va, _, _, _ = PLANES[self.plane]
        lo, hi = self.display.lo, self.display.hi
        du = max(hi[ua] - lo[ua], 1e-3)
        dv = max(hi[va] - lo[va], 1e-3)
        self.scale = 0.8 * min(self.width() / du, self.height() / dv)
        cu = (lo[ua] + hi[ua]) / 2.0
        cv = (lo[va] + hi[va]) / 2.0
        self.pan = [cu, -cv if PLANES[self.plane][2] else cv]
        self.update()

    # -- projection --------------------------------------------------------
    def to_screen(self, p):
        ua, va, flip, _, _ = PLANES[self.plane]
        u = p[ua]
        v = -p[va] if flip else p[va]
        return QPointF((u - self.pan[0]) * self.scale + self.width() / 2.0,
                       (v - self.pan[1]) * self.scale + self.height() / 2.0)

    def to_world_uv(self, pt):
        return ((pt.x() - self.width() / 2.0) / self.scale + self.pan[0],
                (pt.y() - self.height() / 2.0) / self.scale + self.pan[1])

    # -- painting ----------------------------------------------------------
    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.fillRect(self.rect(), QColor(250, 250, 248))
        if self._want_fit:
            self.fit()
        self._draw_axes(p)
        if self.display is None:
            return
        if self.display.error:
            p.setPen(QColor(170, 40, 40))
            p.drawText(self.rect().adjusted(8, 8, -8, -8),
                       Qt.AlignTop | Qt.TextWordWrap, self.display.error)
            return

        _, _, _, da, nearer_big = PLANES[self.plane]
        faces = sorted(self.display.faces,
                       key=lambda f: sum(q[da] for q in f.pts) / len(f.pts),
                       reverse=not nearer_big)
        p.setPen(Qt.NoPen)
        for f in faces:
            g = int(255 - (1.0 - f.shade) * 150)
            if f.path and f.path in self.members:
                p.setBrush(QBrush(QColor(255, 226, 190)))
            else:
                p.setBrush(QBrush(QColor(g, g, min(255, g + 2))))
            p.drawPolygon(QPolygonF([self.to_screen(q) for q in f.pts]))

        off = QPen(QColor(196, 200, 208), 1.0, Qt.DotLine)
        on = QPen(QColor(30, 30, 34), 1.0)
        sel = QPen(SELECT, 1.8)
        for s in self.display.segs:
            p.setPen(sel if (s.path and s.path in self.members)
                     else (on if s.on else off))
            p.drawLine(self.to_screen(s.a), self.to_screen(s.b))

        self._draw_overlay(p)

    def _draw_axes(self, p):
        p.setPen(QPen(QColor(226, 228, 232), 1.0))
        origin = self.to_screen((0.0, 0.0, 0.0))
        p.drawLine(QPointF(0, origin.y()), QPointF(self.width(), origin.y()))
        p.drawLine(QPointF(origin.x(), 0), QPointF(origin.x(), self.height()))

    def _draw_overlay(self, p):
        """The selected node's box, its handles, and any split lines on it."""
        box = self._selected_box()
        if box is not None:
            _, _, out_lo, out_hi = box
            r = self._rect(out_lo, out_hi)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(SELECT, 1.2, Qt.DashLine))
            p.drawRect(r)
            p.setBrush(QBrush(QColor(255, 255, 255)))
            p.setPen(QPen(SELECT, 1.4))
            for _, centre in self._handles(r):
                p.drawRect(QRectF(centre.x() - HANDLE, centre.y() - HANDLE,
                                  HANDLE * 2, HANDLE * 2))

        for _, _, wa, pos, lo, hi in self._split_lines():
            a, b = self._split_endpoints(wa, pos, lo, hi)
            p.setPen(QPen(QColor(46, 128, 196), 1.6, Qt.DashDotLine))
            p.setBrush(Qt.NoBrush)
            p.drawLine(a, b)
            # A node that fills a slice has its edge handle exactly on that
            # slice's boundary, so the two controls would sit on top of each
            # other. The boundary is grabbed by its own marker, set off along
            # the line, and the handles keep the edge midpoints.
            m = _split_marker(a, b)
            p.setBrush(QBrush(QColor(46, 128, 196)))
            p.setPen(QPen(QColor(255, 255, 255), 1.0))
            p.drawPolygon(QPolygonF([QPointF(m.x(), m.y() - MARK),
                                     QPointF(m.x() + MARK, m.y()),
                                     QPointF(m.x(), m.y() + MARK),
                                     QPointF(m.x() - MARK, m.y())]))

    def _rect(self, lo, hi):
        a = self.to_screen(lo)
        b = self.to_screen(hi)
        return QRectF(min(a.x(), b.x()), min(a.y(), b.y()),
                      abs(b.x() - a.x()), abs(b.y() - a.y())).normalized()

    def _handles(self, r):
        """Mid-edge handles, tagged with the world axis and side they move."""
        ua, va, flip, _, _ = PLANES[self.plane]
        return [
            ((ua, 0), QPointF(r.left(), r.center().y())),
            ((ua, 1), QPointF(r.right(), r.center().y())),
            ((va, 1 if flip else 0), QPointF(r.center().x(), r.top())),
            ((va, 0 if flip else 1), QPointF(r.center().x(), r.bottom())),
        ]

    def _selected_box(self):
        if self.display is None or not self.selected:
            return None
        b = self.display.boxes.get(self.selected)
        if b is None:
            return None
        return (b[0], b[1], b[2], b[3])

    def _split_lines(self):
        """Boundaries of any split on, or above, the selected node.

        Selecting a slice's contents shows the split that placed it, so the
        line you want to drag is on screen without having to hunt up the tree
        for the split node first.
        """
        if self.display is None or not self.selected:
            return []
        ua, va, _, _, _ = PLANES[self.plane]
        out = []
        for path, (wa, positions, lo, hi) in self.display.splits.items():
            if not (path == self.selected or self.selected.startswith(path + "/")):
                continue
            if wa not in (ua, va):          # edge-on in this view: nothing to grab
                continue
            for i, pos in enumerate(positions[:-1]):
                out.append((path, i, wa, pos, lo, hi))
        return out

    def _split_endpoints(self, wa, pos, lo, hi):
        """The boundary plane, seen edge-on: pin its own axis, span the box."""
        a, b = list(lo), list(hi)
        a[wa] = b[wa] = pos
        return self.to_screen(a), self.to_screen(b)

    # -- interaction -------------------------------------------------------
    def mousePressEvent(self, ev):
        self._last = ev.position()
        if ev.button() != Qt.LeftButton:
            return
        box = self._selected_box()
        if box is not None:
            r = self._rect(box[2], box[3])
            for tag, centre in self._handles(r):
                if (abs(centre.x() - ev.position().x()) <= HANDLE + 2
                        and abs(centre.y() - ev.position().y()) <= HANDLE + 2):
                    self._drag = ("inset", tag)
                    return
        for path, index, wa, pos, lo, hi in self._split_lines():
            m = _split_marker(*self._split_endpoints(wa, pos, lo, hi))
            if (abs(m.x() - ev.position().x()) <= MARK + 3
                    and abs(m.y() - ev.position().y()) <= MARK + 3):
                self._drag = ("split", (path, index, wa))
                return
        hit = self._pick(ev.position())
        self.picked.emit(hit or "")

    def mouseMoveEvent(self, ev):
        p = ev.position()
        if self._last is None:
            return
        dx = (p.x() - self._last.x()) / self.scale
        dy = (p.y() - self._last.y()) / self.scale
        if self._drag is None:
            if ev.buttons() & (Qt.MiddleButton | Qt.RightButton):
                self.pan[0] -= dx
                self.pan[1] -= dy
                self.update()
            self._last = p
            return

        ua, va, flip, _, _ = PLANES[self.plane]
        kind, tag = self._drag
        if kind == "inset":
            axis, side = tag
            d = dx if axis == ua else (-dy if flip else dy)
            d = self._snapped(d, ev)
            if d:
                self.inset_dragged.emit(self.selected, side * 3 + axis, d)
                self._last = p
        else:
            path, index, wa = tag
            d = dx if wa == ua else (-dy if flip else dy)
            d = self._snapped(d, ev)
            if d:
                self.split_dragged.emit(path, index, d)
                self._last = p

    def _snapped(self, d, ev):
        """Snap to a fraction of a lot unless shift is held."""
        if ev.modifiers() & Qt.ShiftModifier or self.snap <= 0.0:
            return d
        return round(d / self.snap) * self.snap

    def mouseReleaseEvent(self, ev):
        if self._drag is not None:
            self.drag_finished.emit()
        self._drag = None
        self._last = None

    def wheelEvent(self, ev):
        before = self.to_world_uv(ev.position())
        self.scale *= 1.12 if ev.angleDelta().y() > 0 else 1.0 / 1.12
        self.scale = max(8.0, min(self.scale, 20000.0))
        after = self.to_world_uv(ev.position())
        self.pan[0] += before[0] - after[0]
        self.pan[1] += before[1] - after[1]
        self.update()

    def _pick(self, pos):
        if self.display is None:
            return None
        _, _, _, da, nearer_big = PLANES[self.plane]
        best, best_d = None, None
        for f in self.display.faces:
            poly = QPolygonF([self.to_screen(q) for q in f.pts])
            if not poly.containsPoint(pos, Qt.OddEvenFill):
                continue
            depth = sum(q[da] for q in f.pts) / len(f.pts)
            if best_d is None or (depth > best_d if nearer_big else depth < best_d):
                best, best_d = f.path, depth
        return best


def _split_marker(a, b):
    """Where a split boundary is grabbed: a quarter along, clear of the
    midpoint where a box handle would be."""
    return QPointF(a.x() + (b.x() - a.x()) * 0.25,
                   a.y() + (b.y() - a.y()) * 0.25)


def _near_segment(p, a, b, tol):
    vx, vy = b.x() - a.x(), b.y() - a.y()
    L2 = vx * vx + vy * vy
    if L2 < 1e-9:
        return (abs(p.x() - a.x()) < tol and abs(p.y() - a.y()) < tol)
    t = max(0.0, min(1.0, ((p.x() - a.x()) * vx + (p.y() - a.y()) * vy) / L2))
    return math.hypot(p.x() - (a.x() + t * vx), p.y() - (a.y() + t * vy)) < tol


# ---------------------------------------------------------------------------
# The variant strip
# ---------------------------------------------------------------------------

class VariantStrip(QWidget):
    """The same rule on several plot shapes and seeds, all at once.

    A model that is only ever seen on a 1 x 1 plot at one seed will look wrong
    the moment the city hands it a 1.0 x 0.4 strip. This is the cheapest
    possible insurance against that, so it stays visible at all times.
    """

    chosen = Signal(float, float, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cells = []               # (sx, sz, seed, segs, bounds)
        self.setMinimumHeight(104)
        self.setMaximumHeight(140)
        self.setAutoFillBackground(True)

    def set_cells(self, cells):
        self.cells = cells
        self.update()

    def _rects(self):
        n = max(len(self.cells), 1)
        w = self.width() / n
        return [QRectF(i * w + 3, 3, w - 6, self.height() - 6) for i in range(n)]

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.fillRect(self.rect(), QColor(244, 244, 242))
        p.setFont(QFont("Segoe UI", 7))
        for r, (sx, sz, seed, segs, bounds) in zip(self._rects(), self.cells):
            p.setPen(QPen(QColor(222, 224, 228), 1.0))
            p.setBrush(QBrush(QColor(252, 252, 251)))
            p.drawRect(r)
            label = f"{sx:g}x{sz:g}  #{seed}"
            p.setPen(QColor(128, 132, 140))
            p.drawText(QRectF(r.left(), r.bottom() - 14, r.width(), 13),
                       Qt.AlignCenter, label)
            if not segs:
                p.setPen(QColor(180, 90, 90))
                p.drawText(r, Qt.AlignCenter, "nothing")
                continue
            x0, y0, x1, y1 = bounds
            k = 0.82 * min(r.width() / max(x1 - x0, 1e-3),
                           (r.height() - 16) / max(y1 - y0, 1e-3))
            cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
            ox = r.center().x() - cx * k
            oy = r.center().y() - 7 - cy * k
            path = QPainterPath()
            for a, b in segs:
                path.moveTo(a[0] * k + ox, a[1] * k + oy)
                path.lineTo(b[0] * k + ox, b[1] * k + oy)
            p.setPen(QPen(QColor(40, 40, 46), 0.8))
            p.drawPath(path)

    def mousePressEvent(self, ev):
        for r, cell in zip(self._rects(), self.cells):
            if r.contains(ev.position()):
                self.chosen.emit(cell[0], cell[1], cell[2])
                return
