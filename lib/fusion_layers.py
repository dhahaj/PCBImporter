"""
Builds thin copper, solder-mask and silkscreen bodies in Fusion.

Sketch profiles get very slow once thousands of traces overlap, so every
primitive is made directly as a temporary B-Rep solid (box / cylinder) with
TemporaryBRepManager and the solids are merged with a spatially ordered,
balanced tree of Boolean unions. Shapes that are not boxes or cylinders
(arc traces, copper regions and pours, text) are extruded once in a hidden
scratch design and copied in.
"""

import copy
import math

import adsk.core
import adsk.fusion

import layer_geometry as lg
import font_metrics
import font_outline
import text_layout

CM = 0.1
P3 = adsk.core.Point3D.create
V3 = adsk.core.Vector3D.create
UNION = adsk.fusion.BooleanTypes.UnionBooleanType
DIFF = adsk.fusion.BooleanTypes.DifferenceBooleanType
INTERSECT = adsk.fusion.BooleanTypes.IntersectionBooleanType


_RETRY = object()      # text_solid: font choice changed, build again


def _msg(e):
    """First line of an exception message, short."""
    return str(e).splitlines()[0][:120] if str(e) else type(e).__name__


def _degenerate(q):
    """Zero-size primitives legitimately produce nothing."""
    k = q[0]
    if k == "circle":
        return q[3] <= 1e-5
    if k == "stadium":
        return q[5] <= 1e-5
    if k in ("rect", "roundrect", "octagon"):
        return q[3] <= 1e-5 or q[4] <= 1e-5
    return False


def _morton(x, y):
    """Interleave bits so that nearby primitives get merged first."""
    def spread(v):
        v &= 0xFFFF
        v = (v | (v << 8)) & 0x00FF00FF
        v = (v | (v << 4)) & 0x0F0F0F0F
        v = (v | (v << 2)) & 0x33333333
        v = (v | (v << 1)) & 0x55555555
        return v
    return spread(int(x * 4)) | (spread(int(y * 4)) << 1)


class LayerBuilder:
    def __init__(self, builder):
        self.b = builder                    # fusion_builder.Builder
        self.tb = adsk.fusion.TemporaryBRepManager.get()
        self._scratch_doc = None
        self._scratch = None
        self._text_cache = {}
        self._bad_fonts = set()
        self.fallback_fonts = {}        # font Fusion could not use -> substitute used
        self.outline_fonts = set()      # fonts Fusion types but can't extrude: drawn
                                        # from the font file's own glyph outlines
        self.outline_errors = {}        # font -> why its outlines couldn't be read
        self.failed = 0
        self.fail_info = {}     # kind -> [count, first error]

    # -- coordinates ---------------------------------------------------------
    def xy(self, x, y):
        return (x - self.b.ox) * CM, (y - self.b.oy) * CM

    # -- scratch design for feature-based extrusions -------------------------
    def scratch(self):
        """Component for throw-away extrusions.

        Direct-modelling target: a temporary component inside it, deleted on
        close(). Parametric target: a separate direct-modelling document
        (Fusion cannot create hidden documents), closed on close().
        """
        if self._scratch is None:
            design = self.b.design
            if design.designType == adsk.fusion.DesignTypes.DirectDesignType:
                occ = design.rootComponent.occurrences.addNewComponent(adsk.core.Matrix3D.create())
                occ.component.name = "_altium_scratch"
                self._scratch_occ = occ
                self._scratch = occ.component
            else:
                app = adsk.core.Application.get()
                target = app.activeDocument
                doc = app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)
                d2 = adsk.fusion.Design.cast(doc.products.itemByProductType("DesignProductType"))
                d2.designType = adsk.fusion.DesignTypes.DirectDesignType
                self._scratch_doc = doc
                self._scratch = d2.rootComponent
                try:
                    target.activate()
                except Exception:
                    pass
        return self._scratch

    def close(self):
        if getattr(self, "_scratch_occ", None):
            try:
                self._scratch_occ.deleteMe()
            except Exception:
                pass
            self._scratch_occ = None
        if self._scratch_doc:
            try:
                self._scratch_doc.close(False)
            except Exception:
                pass
        self._scratch_doc = self._scratch = None

    # -- primitive solids ----------------------------------------------------
    def _cyl(self, x, y, r, z0, z1):
        cx, cy = self.xy(x, y)
        return self.tb.createCylinderOrCone(P3(cx, cy, z0 * CM), r * CM, P3(cx, cy, z1 * CM), r * CM)

    def _box(self, cx, cy, w, h, deg, z0, z1):
        x, y = self.xy(cx, cy)
        a = math.radians(deg)
        obb = adsk.core.OrientedBoundingBox3D.create(
            P3(x, y, (z0 + z1) / 2 * CM), V3(math.cos(a), math.sin(a), 0),
            V3(-math.sin(a), math.cos(a), 0), w * CM, h * CM, (z1 - z0) * CM)
        return self.tb.createBox(obb)

    def solid(self, q, z0, z1):
        """Temporary solid for one primitive between heights z0 < z1 (mm)."""
        kind = q[0]
        tb = self.tb
        if kind == "circle":
            return self._cyl(q[1], q[2], q[3], z0, z1) if q[3] > 1e-5 else None
        if kind == "stadium":
            _, x1, y1, x2, y2, w = q
            if w <= 1e-5:
                return None
            L = math.dist((x1, y1), (x2, y2))
            c1 = self._cyl(x1, y1, w / 2, z0, z1)
            if L < 1e-5:
                return c1
            deg = math.degrees(math.atan2(y2 - y1, x2 - x1))
            body = self._box((x1 + x2) / 2, (y1 + y2) / 2, L, w, deg, z0, z1)
            tb.booleanOperation(body, c1, UNION)
            tb.booleanOperation(body, self._cyl(x2, y2, w / 2, z0, z1), UNION)
            return body
        if kind == "rect":
            _, cx, cy, w, h, deg = q
            return self._box(cx, cy, w, h, deg, z0, z1)
        if kind == "roundrect":
            _, cx, cy, w, h, deg, r = q
            r = min(r, w / 2, h / 2)
            if r < 1e-4:
                return self._box(cx, cy, w, h, deg, z0, z1)
            if abs(min(w, h) / 2 - r) < 1e-4:
                return self.solid(lg.oval_prim(cx, cy, w, h, deg), z0, z1)
            body = self._box(cx, cy, w, h - 2 * r, deg, z0, z1)
            tb.booleanOperation(body, self._box(cx, cy, w - 2 * r, h, deg, z0, z1), UNION)
            a = math.radians(deg)
            ca, sa = math.cos(a), math.sin(a)
            for dx, dy in ((1, 1), (1, -1), (-1, 1), (-1, -1)):
                ox, oy = dx * (w / 2 - r), dy * (h / 2 - r)
                tb.booleanOperation(body, self._cyl(cx + ox * ca - oy * sa,
                                                    cy + ox * sa + oy * ca, r, z0, z1), UNION)
            return body
        if kind == "octagon":
            _, cx, cy, w, h, deg = q
            c = min(w, h) / 4.0
            k = w / 2 + h / 2 - c
            body = self._box(cx, cy, w, h, deg, z0, z1)
            diamond = self._box(cx, cy, k * math.sqrt(2), k * math.sqrt(2), deg + 45, z0, z1)
            tb.booleanOperation(body, diamond, INTERSECT)
            return body
        if kind == "poly":
            return self.poly_solid(q[1], q[2], z0, z1)
        return None

    def _box_bounds(self, z0, z1):
        """A slab covering the whole board between z0 and z1."""
        b = self.b.doc.bounds()
        cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        return self._box(cx, cy, (b[2] - b[0]) + 10, (b[3] - b[1]) + 10, 0, z0, z1)

    # -- general outlines via a face extrusion -------------------------------
    def _curves(self, loop):
        curves = []
        if len(loop) == 1 and loop[0].center is not None:
            s = loop[0]
            cx, cy = self.xy(*s.center)
            curves.append(adsk.core.Circle3D.createByCenter(
                P3(cx, cy, 0), V3(0, 0, 1), math.dist(s.start, s.center) * CM))
            return curves
        for s in loop:
            sx, sy = self.xy(*s.start)
            ex, ey = self.xy(*s.end)
            if s.center is None:
                if math.dist((sx, sy), (ex, ey)) > 1e-7:
                    curves.append(adsk.core.Line3D.create(P3(sx, sy, 0), P3(ex, ey, 0)))
                continue
            cx, cy = self.xy(*s.center)
            r = math.dist((sx, sy), (cx, cy))
            a0 = math.atan2(sy - cy, sx - cx)
            a1 = math.atan2(ey - cy, ex - cx)
            sweep = (a1 - a0) % (2 * math.pi) if s.ccw else -((a0 - a1) % (2 * math.pi))
            if abs(sweep) < 1e-9:
                sweep = 2 * math.pi if s.ccw else -2 * math.pi
            if math.dist((sx, sy), (ex, ey)) < 1e-9:
                # closed arc inside a multi-segment loop: split in two halves
                am = a0 + sweep / 2
                m = P3(cx + r * math.cos(am), cy + r * math.sin(am), 0)
                q1 = P3(cx + r * math.cos(a0 + sweep / 4), cy + r * math.sin(a0 + sweep / 4), 0)
                q3 = P3(cx + r * math.cos(a0 + 3 * sweep / 4), cy + r * math.sin(a0 + 3 * sweep / 4), 0)
                curves.append(adsk.core.Arc3D.createByThreePoints(P3(sx, sy, 0), q1, m))
                curves.append(adsk.core.Arc3D.createByThreePoints(m, q3, P3(ex, ey, 0)))
                continue
            # three-point arcs keep the exact shared endpoints, so neighbours
            # always meet even when Altium's centre/radius are slightly off
            am = a0 + sweep / 2
            curves.append(adsk.core.Arc3D.createByThreePoints(
                P3(sx, sy, 0), P3(cx + r * math.cos(am), cy + r * math.sin(am), 0), P3(ex, ey, 0)))
        return curves

    def poly_solid(self, outer, holes, z0, z1):
        outer = lg.clean_loop(outer) if outer else None
        if not outer:
            return None
        holes = [h for h in (lg.clean_loop(h) for h in (holes or []) if h) if h]
        try:
            solid = self._loops_solid(outer, holes, z0, z1)
        except Exception:
            if not holes:
                raise
            solid = None
        if solid is None and holes:
            # a hole that touches the outline (pixel-art logos, QR codes)
            # makes the face fail: extrude the outline and cut the holes out
            solid = self._loops_solid(outer, [], z0, z1)
            if solid is not None:
                for h in holes:
                    try:
                        cut = self._loops_solid(h, [], z0 - 0.01, z1 + 0.01)
                        if cut is not None:
                            self.tb.booleanOperation(solid, cut, DIFF)
                    except Exception as e:
                        self._fail("hole", str(e)[:120])
        return solid

    def _loops_solid(self, outer, holes, z0, z1):
        tb = self.tb
        wires = []
        for loop in [outer] + holes:
            wire_body, _ = tb.createWireFromCurves(self._curves(loop), True)
            if wire_body is None or wire_body.wires.count == 0:
                if loop is outer:
                    return None
                continue
            wires.append(wire_body)
        return self._wires_solid(wires, z0, z1)

    def _wires_solid(self, wires, z0, z1):
        """Extrude the planar face bounded by wires (first = outer) to a
        temporary solid between z0 and z1 (mm)."""
        tb = self.tb
        face_body = tb.createFaceFromPlanarWires(wires)
        if face_body is None or face_body.faces.count == 0:
            return None
        comp = self.scratch()
        sheet = comp.bRepBodies.add(face_body)
        face = sheet.faces.item(0)
        ext_in = comp.features.extrudeFeatures.createInput(
            face, adsk.fusion.FeatureOperations.NewBodyFeatureOperation)
        ext_in.setDistanceExtent(False, adsk.core.ValueInput.createByReal((z1 - z0) * CM))
        ext = comp.features.extrudeFeatures.add(ext_in)
        solid = None
        for i in range(ext.bodies.count):
            c = tb.copy(ext.bodies.item(i))
            if solid is None:
                solid = c
            else:
                tb.booleanOperation(solid, c, UNION)
        for i in range(ext.bodies.count - 1, -1, -1):
            ext.bodies.item(i).deleteMe()
        sheet.deleteMe()
        if solid is not None:
            # the face normal (hence extrude direction) follows the wire
            # orientation, so place by bounding box rather than assuming +Z
            dz = z0 * CM - solid.boundingBox.minPoint.z
            if abs(dz) > 1e-9:
                m = adsk.core.Matrix3D.create()
                m.translation = V3(0, 0, dz)
                tb.transform(solid, m)
        return solid

    # -- text ----------------------------------------------------------------
    def _text_metrics(self, t):
        """(cap height, baseline offset) in mm for Altium text height t.height.

        Stroke fonts: Altium's height is (nearly) the cap height and the
        position is on the baseline. TrueType: Altium's height is the whole
        font cell (winAscent + winDescent) and the position is the bottom of
        that cell, so the baseline sits one descent above it. Metrics come from
        the font Altium asked for, even when Fusion falls back to Arial, so the
        text keeps the size it has in Altium.
        """
        h = t.height
        if t.font_type == 1:
            cap, desc = font_metrics.metrics(t.font_name or "Arial", t.bold, t.italic)
            return h * cap, h * desc
        return h * 0.98, 0.0

    @staticmethod
    def _substitute(font):
        """(Windows font, horizontal scale) standing in for a font that isn't
        installed, chosen to keep roughly the same width so labels don't run
        into each other: condensed faces become narrowed Arial, monospaced
        ones Consolas, black/heavy weights Arial Black."""
        f = font.lower()
        if "mono" in f or "code" in f or "console" in f or "courier" in f:
            return "Consolas", 1.0
        if "black" in f or "heavy" in f:
            return "Arial Black", 1.0
        if "compressed" in f or "extra cond" in f or "extracond" in f:
            return "Arial", 0.70
        if "cond" in f or "narrow" in f:
            return "Arial", 0.82
        return "Arial", 1.0

    def _font_for(self, t):
        """(font Fusion should use, horizontal scale) for text t."""
        if t.font_type != 1 or not t.font_name:
            return "Arial", 1.0
        font = t.font_name
        if font not in self._bad_fonts:
            return font, 1.0
        sub, sx = self._substitute(font)
        if sub in self._bad_fonts:
            sub = "Arial"
        return sub, sx

    def _mark_bad(self, t, font):
        self._bad_fonts.add(font)
        if t.font_name and t.font_name in self._bad_fonts:
            sub, sx = self._substitute(t.font_name)
            if sub in self._bad_fonts:
                sub = "Arial"
            self.fallback_fonts[t.font_name] = sub + (" (narrowed)" if sx < 1 else "")

    @staticmethod
    def _ink_box(t):
        """Altium's own ink rectangle (w, h) in mm for a TrueType text that is
        not a text frame, or None. Altium stores the glyphs' bounding box with
        the text and anchors the text at its lower-left corner, so fitting
        Fusion's ink to it gives Altium's size and position whatever the font
        metrics or stand-in font. The box saved with an inverted text is the
        filled rectangle, so it also holds the border around the glyphs."""
        if t.font_type != 1 or t.frame:
            return None
        w, h = t.box_w, t.box_h
        if t.inverted:
            w, h = w - 2 * t.border, h - 2 * t.border
        if w <= 1e-3 or h <= 1e-3:
            return None
        return w, h

    def text_solid(self, t, z0, z1):
        """Extruded text at its Altium position. Returns a temporary solid."""
        depth = z1 - z0
        if (t.frame and t.box_w > 0 and t.box_h > 0) or t.inverted:
            body = self._block(t, depth)
        else:
            body = self._line(t, depth)
        if body is None:
            return None
        m = adsk.core.Matrix3D.create()
        a = math.radians(t.rotation)
        ca, sa = math.cos(a), math.sin(a)
        x, y = self.xy(t.x, t.y)
        m.setWithArray([ca, -sa, 0, x,
                        sa, ca, 0, y,
                        0, 0, 1, z0 * CM,
                        0, 0, 0, 1])
        if not self.tb.transform(body, m):
            return None
        return body

    def _line(self, t, depth):
        """A new solid for text without a frame, in the text's own unrotated
        frame: its position at the origin, bottom at z=0."""
        base = self._text_base(t, depth)
        if base is None:
            return None
        body = self.tb.copy(base)
        if not self._ink_box(t):
            # no ink box: the baseline sits base_off above the position
            self._move(body, 0, self._text_metrics(t)[1])
        return body

    def _move(self, body, dx, dy, dz=0.0):
        m = adsk.core.Matrix3D.create()
        m.translation = V3(dx * CM, dy * CM, dz * CM)
        self.tb.transform(body, m)

    def _block(self, t, depth):
        """Text frames and inverted text, placed like _line.

        A frame's text is wrapped and each line is built and justified on its
        own. Inverted text is the filled rectangle (the frame, or the ink plus
        its border) with the glyphs cut out of it.
        """
        # the glyphs that get cut out stick out of the slab at both faces
        over = 0.01 if t.inverted else 0.0
        glyphs = self._frame_lines(t, depth + 2 * over) if t.frame and t.box_w > 0 and t.box_h > 0 \
            else [self._line(t, depth + 2 * over)]
        glyphs = [g for g in glyphs if g is not None]
        if not t.inverted:
            merged = self.merge(glyphs)
            for extra in merged[1:]:
                self.tb.booleanOperation(merged[0], extra, UNION)
            return merged[0] if merged else None
        if t.frame and t.box_w > 0 and t.box_h > 0:
            x0, y0, x1, y1 = 0.0, 0.0, t.box_w, t.box_h
            if t.mirrored:
                x0, x1 = -x1, -x0
        elif glyphs:
            bb = glyphs[0].boundingBox
            x0, y0 = bb.minPoint.x / CM - t.border, bb.minPoint.y / CM - t.border
            x1, y1 = bb.maxPoint.x / CM + t.border, bb.maxPoint.y / CM + t.border
        else:
            return None
        slab = self.tb.createBox(adsk.core.OrientedBoundingBox3D.create(
            P3((x0 + x1) / 2 * CM, (y0 + y1) / 2 * CM, depth / 2 * CM), V3(1, 0, 0), V3(0, 1, 0),
            (x1 - x0) * CM, (y1 - y0) * CM, depth * CM))
        for g in glyphs:
            self._move(g, 0, 0, -over)
            if not self.tb.booleanOperation(slab, g, DIFF):
                self._fail("inverted text", "%r: letters could not be cut out" % t.text)
        return slab

    def _frame_lines(self, t, depth):
        """Solids for the lines of a text frame."""
        margin = text_layout.inner_margin(t.margin, t.box_w, t.box_h)

        def single(s):
            lt = copy.copy(t)
            lt.text, lt.frame, lt.inverted, lt.box_w, lt.box_h = s, False, False, 0.0, 0.0
            return self._text_base(lt, depth)

        def extent(body):
            bb = body.boundingBox
            return ((bb.maxPoint.x - bb.minPoint.x) / CM, bb.maxPoint.y / CM, bb.minPoint.y / CM)

        # Wrap by the widths of the font Altium used, read from its file. If
        # that isn't there the stand-in's widths are only roughly right, so
        # break a line only when it is clearly too long.
        width, font = t.box_w - 2 * margin, None
        if t.font_type == 1:
            path, _ = font_metrics.font_file(t.font_name, t.bold, t.italic)
            if path:
                try:
                    font = font_outline.load(path)
                    font_outline.ink_width(font, t.text, t.height)
                except Exception:
                    font = None
        if font is None:
            width *= 1.15

        def measure(s):
            if font is not None:
                return font_outline.ink_width(font, s, t.height)
            body = single(s)
            return extent(body)[0] if body is not None else 0.0

        e_body = single("E")
        e_h = extent(e_body)[1] if e_body is not None else self._text_metrics(t)[0]
        bodies, sizes = [], []
        for s in text_layout.wrap(t.text, width, measure):
            body = single(s) if s.strip() else None
            if body is None and s.strip():
                self._fail("text", "%r: no geometry" % s)
            bodies.append(body)
            sizes.append(extent(body) if body is not None else (0.0, e_h, 0.0))
        out = []
        for body, (x, y) in zip(bodies, text_layout.place(sizes, e_h, t.box_w, t.box_h,
                                                          t.margin, t.justify)):
            if body is not None:
                body = self.tb.copy(body)
                self._move(body, -x if t.mirrored else x, y)
                out.append(body)
        return out

    def _text_base(self, t, depth):
        """Cached solid (don't modify it) for t.text without its frame, position
        or rotation: left ink edge at x=0 (right edge when mirrored), bottom at
        z=0. y=0 is the last line's baseline, or the ink's bottom edge when
        fitted to Altium's ink box."""
        font, sx = self._font_for(t)
        outline = font == t.font_name and font in self.outline_fonts
        cap = self._text_metrics(t)[0]
        box = self._ink_box(t)
        key = (t.text, round(cap, 4), font, outline, sx, t.bold, t.italic, t.mirrored,
               round(depth, 5), box and (round(box[0], 4), round(box[1], 4)))
        base = self._text_cache.get(key)
        if base is not None:
            return base
        if outline:
            try:
                base = self._outline_base(t, depth)
            except Exception as e:
                # the font file can't be read either: use a stand-in font
                self.outline_fonts.discard(font)
                self.outline_errors[font] = _msg(e)
                self._mark_bad(t, font)
                return self._text_base(t, depth)
        else:
            base = self._sketch_base(t, font, cap, depth)
            if base is _RETRY:
                return self._text_base(t, depth)
        if base is None:
            return None
        fx, fy = sx, 1.0
        if box:
            # fit the ink to Altium's rectangle: height always, width
            # too when a stand-in font replaces the one Altium used
            bb = base.boundingBox
            iw = (bb.maxPoint.x - bb.minPoint.x) / CM
            ih = (bb.maxPoint.y - bb.minPoint.y) / CM
            if iw > 1e-6 and ih > 1e-6 and 0.5 < box[1] / ih < 2:
                fy = box[1] / ih
                fx = fy
                if font != t.font_name and 0.5 < box[0] / iw < 2:
                    fx = box[0] / iw
        if abs(fx - 1.0) > 1e-6 or abs(fy - 1.0) > 1e-6:
            # narrowed stand-in for a condensed font, or the ink fitted
            # to Altium's box (scale about the origin)
            m = adsk.core.Matrix3D.create()
            m.setWithArray([fx, 0, 0, 0, 0, fy, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1])
            self.tb.transform(base, m)
        bb = base.boundingBox
        self._move(base, -(bb.maxPoint.x if t.mirrored else bb.minPoint.x) / CM,
                   -bb.minPoint.y / CM if box else 0.0)
        self._text_cache[key] = base
        return base

    def _sketch_base(self, t, font, cap, depth):
        """Text typed in a Fusion sketch with font and extruded by depth (mm).
        Returns the temporary solid, None, or _RETRY after switching t's font
        to the glyph-outline path or a stand-in."""
        comp = self.scratch()
        sk = comp.sketches.add(comp.xYConstructionPlane)
        hc = cap * CM
        lines = t.text.split("\n")
        width = max(len(s) for s in lines) * hc * 2.0 + hc
        ti = sk.sketchTexts.createInput2(t.text, hc)
        ti.setAsMultiLine(P3(0, 0, 0), P3(width, hc * 2.4 * len(lines), 0),
                          adsk.core.HorizontalAlignments.LeftHorizontalAlignment,
                          adsk.core.VerticalAlignments.BottomVerticalAlignment, 0)
        try:
            ti.fontName = font
        except Exception:
            if font == "Arial":
                raise
            sk.deleteMe()
            self._mark_bad(t, font)
            return _RETRY
        style = 0
        if t.bold:
            style |= adsk.fusion.TextStyles.TextStyleBold
        if t.italic:
            style |= adsk.fusion.TextStyles.TextStyleItalic
        if style:
            ti.textStyle = style
        if t.mirrored:
            ti.isHorizontalFlip = True
        try:
            st = sk.sketchTexts.add(ti)
        except Exception:
            if font == "Arial":
                raise
            # font not installed for Fusion: use a stand-in
            sk.deleteMe()
            self._mark_bad(t, font)
            return _RETRY
        try:
            ext = comp.features.extrudeFeatures.addSimple(
                st, adsk.core.ValueInput.createByReal(depth * CM),
                adsk.fusion.FeatureOperations.NewBodyFeatureOperation)
            n = ext.bodies.count
        except Exception as e:
            ext, n, err = None, 0, _msg(e)
        else:
            err = "no bodies"
        if n == 0:
            # Fusion types some fonts (PostScript-flavoured .otf such as
            # "ROG Fonts") but can't make profiles from them: the extrude
            # fails with "Some input argument is invalid". Read the glyphs
            # from the font file instead.
            sk.deleteMe()
            if font == t.font_name and font not in self.outline_errors:
                self.outline_fonts.add(font)
                return _RETRY
            if font == "Arial":
                raise RuntimeError("text extrude failed: %s" % err)
            self._mark_bad(t, font)
            return _RETRY
        base = None
        for i in range(n):
            c = self.tb.copy(ext.bodies.item(i))
            if base is None:
                base = c
            else:
                self.tb.booleanOperation(base, c, UNION)
        for i in range(n - 1, -1, -1):
            ext.bodies.item(i).deleteMe()
        sk.deleteMe()
        return base

    def _outline_base(self, t, depth):
        """Text built from the glyph outlines in the font file itself,
        extruded by depth (mm): baseline at y=0, starting at x=0."""
        path, styled = font_metrics.font_file(t.font_name, t.bold, t.italic)
        if not path:
            raise font_outline.FontError("font file not found")
        font = font_outline.load(path)
        # no italic face installed: slant the upright one, as Windows does
        shear = math.tan(math.radians(12)) if t.italic and not styled else 0.0
        glyphs = font_outline.text_shapes(font, t.text, t.height, t.mirrored, shear)
        tb = self.tb
        solids, errors = [], []
        for shapes in glyphs:
            for outer, holes in shapes:
                try:
                    s = self._pts_solid(outer, -0.0, depth)
                    if s is None:
                        raise RuntimeError("no face")
                    for h in holes:
                        cut = self._pts_solid(h, -0.01, depth + 0.01)
                        if cut is not None:
                            tb.booleanOperation(s, cut, DIFF)
                    solids.append(s)
                except Exception as e:
                    errors.append(_msg(e))
        if errors:
            self._fail("glyph", "%r in %s: %s" % (t.text, t.font_name, errors[0]))
        merged = self.merge(solids)
        if not merged:
            return None
        base = merged[0]
        for extra in merged[1:]:
            tb.booleanOperation(base, extra, UNION)
        return base

    def _pts_solid(self, pts, z0, z1):
        """Solid from one closed polyline given in local mm (no board offset)."""
        curves = []
        n = len(pts)
        for i in range(n):
            x0, y0 = pts[i]
            x1, y1 = pts[(i + 1) % n]
            curves.append(adsk.core.Line3D.create(P3(x0 * CM, y0 * CM, 0), P3(x1 * CM, y1 * CM, 0)))
        wire_body, _ = self.tb.createWireFromCurves(curves, True)
        if wire_body is None or wire_body.wires.count == 0:
            return None
        return self._wires_solid([wire_body], z0, z1)

    # -- assembly of a layer ---------------------------------------------------
    def union_all(self, prims, z0, z1, progress=None, extra=None):
        """Solids for all prims, merged. Returns a list of temp bodies
        (normally one; see merge)."""
        items = []
        for q in prims:
            try:
                c = lg.prim_center(q)
                items.append((_morton(c[0] - self.b.ox + 1000, c[1] - self.b.oy + 1000), q))
            except Exception as e:
                self._fail(q[0] if q else "?", "no center: %s" % e)
        items.sort(key=lambda it: it[0])
        solids = []
        for i, (_, q) in enumerate(items):
            err = "returned nothing"
            try:
                s = self.solid(q, z0, z1)
            except Exception as e:
                s, err = None, str(e).splitlines()[0][:120] if str(e) else type(e).__name__
            if s is None:
                if not _degenerate(q):
                    self._fail(q[0], err)
            else:
                solids.append(s)
            if progress and i % 200 == 0:
                progress(i, len(items))
        if extra:
            solids.extend(extra)
        return self.merge(solids)

    def union_layer(self, prims, z0, z1, progress=None, big_edges=150):
        """Like union_all, but polygons with more than big_edges edges (pours)
        stay as separate bodies. Booleans against a pour with thousands of
        edges are what makes dense boards slow, and overlapping copper looks
        the same. Returns a list of temp bodies."""
        small, big = [], []
        for q in prims:
            if q[0] == "poly" and len(q[1]) + sum(len(h) for h in q[2]) > big_edges:
                big.append(q)
            else:
                small.append(q)
        out = list(self.union_all(small, z0, z1, progress))
        for q in big:
            try:
                s = self.solid(q, z0, z1)
            except Exception as e:
                s = None
                self._fail("pour", str(e).splitlines()[0][:120] if str(e) else type(e).__name__)
            if s is not None:
                out.append(s)
            adsk.doEvents()
        return out

    def merge(self, solids):
        """Tree union. Returns a list: the merged body, plus any piece that
        could not be joined (kept as its own body rather than lost)."""
        tb = self.tb
        solids = [s for s in solids if s is not None]
        if not solids:
            return []
        loose = []
        while len(solids) > 1:
            nxt = []
            for i in range(0, len(solids) - 1, 2):
                a, b = solids[i], solids[i + 1]
                try:
                    ok = tb.booleanOperation(a, b, UNION)   # the tool body b is not modified
                except Exception:
                    ok = False
                if not ok:
                    loose.append(b)
                nxt.append(a)
            if len(solids) % 2:
                nxt.append(solids[-1])
            solids = nxt
            adsk.doEvents()
        return solids + loose

    def subtract(self, target, tools):
        """target minus tools (a body or a list of bodies)."""
        if target is None or not tools:
            return target
        if not isinstance(tools, (list, tuple)):
            tools = [tools]
        for tool in tools:
            try:
                self.tb.booleanOperation(target, self.tb.copy(tool), DIFF)
            except Exception as e:
                self._fail("subtract", str(e)[:120])
        return target

    def _fail(self, kind, err):
        self.failed += 1
        info = self.fail_info.setdefault(kind, [0, err])
        info[0] += 1

    def fail_summary(self):
        return ", ".join("%d %s (%s)" % (n, k, e) for k, (n, e) in sorted(self.fail_info.items()))
