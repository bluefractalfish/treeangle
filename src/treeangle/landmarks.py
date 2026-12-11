"""the four named tree landmarks and their independent detection footprint."""

from dataclasses import dataclass
import math

from qgis.core import Qgis, QgsGeometry, QgsPointXY, QgsRectangle

from .geometry import Kite, Point

ROLES = ("base", "tip", "left", "right")
VIS_FIELDS = tuple(role + "_v" for role in ROLES)
BOX_FIELD = "ta_box_wkt"
LINK_FIELD = "rf_links"


def value(feature, name):
    if feature.fields().indexOf(name) < 0:
        return None
    v = feature[name]
    return None if v is None or (hasattr(v, "isNull") and v.isNull()) else v


def uses_named_roles(pose, feature):
    return pose.box is not None or 1 in pose.visibility or bool(value(feature, "obs_id"))


def rectangle(a, b):
    if a.x() == b.x() or a.y() == b.y():
        raise ValueError("THE DETECTION BOX NEEDS TWO DISTINCT CORNERS AND POSITIVE AREA")
    return QgsGeometry.fromRect(QgsRectangle(a, b))


@dataclass
class TreePose:
    points: tuple
    visibility: tuple
    box: QgsGeometry | None = None

    def __post_init__(self):
        if len(self.points) != 4 or len(self.visibility) != 4:
            raise ValueError("EXPECTED BASE, TIP, LEFT AND RIGHT LANDMARK SLOTS")
        for p, v in zip(self.points, self.visibility):
            if v not in (0, 1, 2) or (p is None) != (v == 0):
                raise ValueError("A VISIBLE OR OBSCURED LANDMARK NEEDS A POSITION")
            if p is not None and not (math.isfinite(p.x()) and math.isfinite(p.y())):
                raise ValueError("LANDMARK COORDINATES MUST BE FINITE")
        if self.box is not None and self.box.isMultipart() and len(self.box.asGeometryCollection()) == 1:
            self.box = self.box.asGeometryCollection()[0]
        if self.box is None:
            if 0 in self.visibility:
                raise ValueError("DRAW A DETECTION BOX FOR A PARTIAL TREE")
        elif (self.box.isEmpty() or self.box.type() != Qgis.GeometryType.Polygon
              or self.box.isMultipart() or len(self.box.asPolygon()) != 1
              or not self.box.isGeosValid() or self.box.area() <= 0):
            raise ValueError("THE DETECTION FOOTPRINT MUST BE A VALID POLYGON WITH POSITIVE AREA")

    @classmethod
    def from_feature(cls, feature):
        points, flags = [], []
        for i, name in enumerate(VIS_FIELDS):
            x, y = value(feature, f"p{i}_x"), value(feature, f"p{i}_y")
            v = value(feature, name)
            if v is None:
                v = 0 if x is None and y is None else 2
            if v not in (0, 1, 2) or (v and (x is None or y is None)):
                raise ValueError(f"INVALID {ROLES[i].upper()} LANDMARK OR VISIBILITY")
            points.append(QgsPointXY(float(x), float(y)) if v else None)
            flags.append(int(v))
        wkt = value(feature, BOX_FIELD)
        box = QgsGeometry.fromWkt(wkt) if wkt else None
        if box is None and 0 in flags:
            box = feature.geometry()
        return cls(tuple(points), tuple(flags), box)

    def kite(self):
        if 0 in self.visibility:
            return None
        base, tip, left, right = self.points
        try:
            Kite(*(Point(p.x(), p.y()) for p in self.points)).validate()
        except ValueError:
            if self.box is None:
                raise
            return None
        return QgsGeometry.fromPolygonXY([[base, left, tip, right, base]])

    def geometry(self):
        kite = self.kite()
        return kite if kite is not None else QgsGeometry(self.box)

    def footprint(self):
        return QgsGeometry(self.box) if self.box is not None else self.geometry()

    def transformed(self, transform):
        box = None
        if self.box is not None:
            box = QgsGeometry(self.box)
            box.transform(transform)
        points = tuple(transform.transform(p) if p is not None else None for p in self.points)
        return TreePose(points, self.visibility, box)

    def with_point(self, i, point, visibility):
        points, flags = list(self.points), list(self.visibility)
        points[i], flags[i] = point, visibility
        box = self.box
        if box is None and not visibility:
            box = QgsGeometry.fromRect(self.geometry().boundingBox())
        return TreePose(tuple(points), tuple(flags), box)

    def fields(self):
        values = dict(zip(VIS_FIELDS, self.visibility))
        values[BOX_FIELD] = self.box.asWkt(17) if self.box is not None else None
        for i, p in enumerate(self.points):
            values[f"p{i}_x"] = p.x() if p is not None else None
            values[f"p{i}_y"] = p.y() if p is not None else None
        return values
