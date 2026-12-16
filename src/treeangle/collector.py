"""
logic for determining which portions of the raster and what vector information is needed for export

given options, project; look at raster and find kite information. :

"""
from dataclasses import dataclass, asdict 
from datetime import datetime, timezone
from pathlib import Path
import csv 
import json
import math
import re
import shutil
import math
import random 
import xml.etree.ElementTree as ET

import numpy as np 
from osgeo import gdal 

from qgis.PyQt.QtCore import Qt, QObject, QPointF, QRectF, QMetaType, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor, QImage, QPainter, QPen 
from qgis.PyQt.QtWidgets import (
        QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
            QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                QListWidgetItem, QMessageBox, QPushButton, QSpinBox, QTabWidget,
                    QVBoxLayout, QWidget, QProgressDialog
                    )
from qgis.core import(
        Qgis, QgsProject, QgsRasterLayer, QgsSettings, QgsVectorLayer, 
            QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeature,
    QgsField, QgsGeometry, QgsPointXY, QgsRectangle, QgsSpatialIndex, QgsVectorFileWriter, )

from .landmarks import LINK_FIELD, ROLES, TreePose, uses_named_roles
from .geometry import axis_length_metres, distance_calculator
from .splits import KiteInCrop, SPLIT_NAMES, split_groups
SKELETON = [[1, 3], [3, 2], [2, 4], [4, 1]]
# recorded in run.json so review imports know every crown slot pair was ordered by crown_order
CROWN_RULE = "left_then_right_of_base_to_tip_in_image_pixels"
# a kite polygon undercuts the real crown, so each tree also owns a halo: its footprint's
# bounding box grown by this fraction of its longest side. any crop touching the halo is
# kept in the tree's split group, and null crops must avoid every halo.
TREE_HALO_FRACTION = 0.10

################ SAMPLE HELPERS ###################################################################

def pixel_to_world(point, transform):
    col, row = point
    x0, a, b, y0, d, e = transform
    return [x0 + a * col + b * row, y0 + d * col + e * row]


def world_to_pixel(point, transform):
    x0, a, b, y0, d, e = transform
    det = a * e - b * d
    if not math.isfinite(det) or det == 0:
        raise ValueError("determinate of transform dont work") 
    x, y = point[0] - x0, point[1] - y0
    return [(e * x - b * y) / det, (-d * x + a * y) / det]


def pixel_bbox(points):
    xs, ys = zip(*points)
    if not all(math.isfinite(v) for v in (*xs, *ys)):
        raise ValueError("non-finite coordinates. need to be finite")
    return [min(xs), min(ys), max(xs), max(ys)]


def crop_window(points,
                transform,
                raster_width,
                raster_height,
                fraction=0.15,
                minimum=16,
                fixed_size=None,
                square=False,
                fixed_height=None):

    box = pixel_bbox([world_to_pixel(p, transform) for p in points])
    xmin, ymin, xmax, ymax = box
    tolerance = 1e-6

    xmin, ymin = max(0, xmin), max(0, ymin)
    xmax, ymax = min(raster_width, xmax), min(raster_height, ymax)
    margin = math.ceil(max(minimum, fraction * max(xmax - xmin, ymax - ymin)))
    requested = [math.floor(xmin) - margin, math.floor(ymin) - margin,
                 math.ceil(xmax) + margin, math.ceil(ymax) + margin]

    if fixed_size is None and not square:
        left, top = max(0, requested[0]), max(0, requested[1])
        right, bottom = min(raster_width, requested[2]), min(raster_height, requested[3])
    else:
        needed = max(requested[2] - requested[0], requested[3] - requested[1])
        width = int(fixed_size) if fixed_size is not None else min(needed, raster_width, raster_height)
        height = int(fixed_height) if fixed_size is not None and fixed_height is not None else width
        left = max(0, min(raster_width - width, (requested[0] + requested[2] - width) // 2))
        top = max(0, min(raster_height - height, (requested[1] + requested[3] - height) // 2))
        right, bottom = left + width, top + height

    return [left, top, right - left, bottom - top], (
        left > requested[0] or top > requested[1] or
        right < requested[2] or bottom < requested[3]
    )


def shifted_transform(transform, left, top):
    origin = pixel_to_world([left, top], transform)
    return [origin[0], transform[1], transform[2], origin[1], transform[4], transform[5]]


def bbox_ring(box):
    left, top, right, bottom = box
    return [[left, top], [right, top], [right, bottom], [left, bottom], [left, top]]


def pixel_label(points, ring, transform, width, height, visibility=None, named_roles=False):
    keypoints = [world_to_pixel(p, transform) if p is not None else None for p in points]
    ring_px = [world_to_pixel(p, transform) for p in ring]
    return label_from_pixels(keypoints, ring_px, width, height, visibility, named_roles)


def label_from_pixels(keypoints, ring, width, height, visibility=None, named_roles=False):
    full_box = pixel_bbox(ring)
    clipped_box = [max(0.0, full_box[0]), max(0.0, full_box[1]),
                   min(float(width), full_box[2]), min(float(height), full_box[3])]
    def inside(p):
        return p is not None and -1e-6 <= p[0] <= width + 1e-6 and -1e-6 <= p[1] <= height + 1e-6
    truncated = not all(inside(p) for p in ring)
    if named_roles and truncated:
        clipped = polygon(ring).clipped(QgsRectangle(0, 0, width, height))
        bbox = clipped.boundingBox()
        clipped_box = ([bbox.xMinimum(), bbox.yMinimum(), bbox.xMaximum(), bbox.yMaximum()]
                       if clipped.area() > 0 else [0, 0, 0, 0])
    return {"bbox_xyxy_px": clipped_box, "bbox_unclipped_xyxy_px": full_box,
            "polygon_px": ring, "keypoints_px_p0_p1_p2_p3": keypoints,
            "keypoints_inside_image": [inside(p) for p in keypoints], "truncated": truncated,
            "source_visibility": list(visibility) if visibility is not None else [2 if p is not None else 0 for p in keypoints],
            "named_roles": named_roles}


def png_dimensions(width, height, maximum):
    scale = min(1.0, maximum / max(width, height)) if maximum else 1.0
    return max(1, round(width * scale)), max(1, round(height * scale))


def png_bbox(label, native_size, png_size):
    x0, y0, x1, y1 = label["bbox_xyxy_px"]
    sx, sy = png_size[0] / native_size[0], png_size[1] / native_size[1]
    return [x0 * sx, y0 * sy, (x1 - x0) * sx, (y1 - y0) * sy]


def kites_in_crop(sample, trees, max_edge):
    native = sample["window"][2:]
    size = png_dimensions(*native, max_edge)
    kites = []
    for number, label in sample["nearby"]:
        points = sum(inside and visibility > 0 for inside, visibility in
                     zip(label["keypoints_inside_image"], label["source_visibility"]))
        width, height = png_bbox(label, native, size)[2:]
        kites.append(KiteInCrop(label["is_target"], points, trees[number].length_m, max(width, height)))
    return kites


def crown_order(points):
    """slot order putting the left crown point in slot 2 and the right in slot 3.

    left and right are judged in image pixels (y increases down) while looking
    from base to tip. a negative cross product of base->tip and base->point lies
    on the left. needs base and tip; one missing crown point is placed by its side.
    """
    identity = [0, 1, 2, 3]
    base, tip, first, second = points
    if base is None or tip is None or (first is None and second is None):
        return identity
    def side(p):
        return (tip[0] - base[0]) * (p[1] - base[1]) - (tip[1] - base[1]) * (p[0] - base[0])
    if first is not None and second is not None:
        a, b = side(first), side(second)
        # the point further to the left belongs in the left slot
        return identity if a <= b else [0, 1, 3, 2]
    s = side(first if first is not None else second)
    if s == 0:
        return identity
    # a lone right point stored as left, or a lone left point stored as right, moves slots
    wrong = s > 0 if first is not None else s < 0
    return [0, 1, 3, 2] if wrong else identity


def coco_annotation(label, image_id, annotation_id, native_size, png_size, canonicalize=True):
    """convert a TIFF-relative label to a PNG-relative COCO pose annotation.

    crown points are always ordered left then right relative to base->tip.
    canonicalize=False exists only so old review runs can replay their stored order.
    """
    width, height = native_size
    sx, sy = png_size[0] / width, png_size[1] / height
    points = label["keypoints_px_p0_p1_p2_p3"]
    order = crown_order(points) if canonicalize else [0, 1, 2, 3]
    visibility = label.get("source_visibility", (2, 2, 2, 2))
    keypoints = []
    for i in order:
        if label["keypoints_inside_image"][i] and visibility[i]:
            x, y = points[i]
            keypoints.extend([min(width, max(0, x)) * sx, min(height, max(0, y)) * sy, visibility[i]])
        else:
            keypoints.extend([0, 0, 0])
    box = png_bbox(label, native_size, png_size)
    if min(box[2:]) <= 0:
        raise ValueError("empty bounding box")
    return {"id": annotation_id, "image_id": image_id, "category_id": 1,
            "bbox": box, "area": box[2] * box[3], "iscrowd": 0,
            "keypoints": keypoints, "num_keypoints": sum(v > 0 for v in keypoints[2::3])}, order


def new_coco():
    """ ROLES determines the order of root, tip, left, right, root. Roboflow expects the same order """ 
    return {"info": {"description": "TreeAngle fallen-tree keypoints"}, "licenses": [],
            "images": [], "annotations": [],
            "categories": [{"id": 1, "name": "fallen_tree", "supercategory": "tree",
                            "keypoints": ROLES, "skeleton": SKELETON}]}


def stretch_bands(arrays, valid, ranges):
    channels = []
    for data, (low, high) in zip(arrays, ranges):
        factor = 255.0 / (high - low) if high > low else 0.0
        scaled = (data.astype(np.float64) - low) * factor
        scaled = np.where(valid & np.isfinite(scaled), scaled, 0)
        channels.append(np.rint(np.clip(scaled, 0, 255)).astype(np.uint8))
    return np.ascontiguousarray(np.stack(channels, axis=-1))



def is_export_source(layer):
    required = {"tree_id", *[f"p{i}_{a}" for i in range(4) for a in "xy"]}
    return (isinstance(layer, QgsVectorLayer) and layer.isValid()
            and layer.geometryType() == Qgis.GeometryType.Polygon
            and required.issubset(set(layer.fields().names()))
            and not {"ta_target", "ta_export"}.intersection(layer.fields().names()))

@dataclass
class Tree:
    tree_id: str
    key: str
    points: list
    ring: list
    geometry: object
    attributes: dict
    source_layer: str
    source_fid: int
    input_crs: str
    visibility: tuple
    named_roles: bool
    kite: object
    explicit_box: bool
    length_m: float | None = None
    halo: object = None


def plain(value):
    """converts QGIS field values into ordinary JSON values."""
    if value is None or (hasattr(value, "isNull") and value.isNull()):
        return None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (str, int, bool)):
        return value
    if hasattr(value, "toString"):
        return value.toString(Qt.DateFormat.ISODate)
    return str(value)


def write_json(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def polygon(points):
    return QgsGeometry.fromPolygonXY([[QgsPointXY(*p) for p in points]])


def open_raster(raster): 
    """ use files actual crs and grid, rather than the map canvas """

    if not isinstance(raster, QgsRasterLayer) or not raster.isValid():
        raise ValueError("invalid raster selection")

    source = gdal.OpenEx(raster.source(), gdal.OF_RASTER | gdal.OF_READONLY)
    if source is None: 
        raise ValueError("gdal could not read raster. chose local tiff or vrt")
    
    transform = source.GetGeoTransform(can_return_null=True)
    crs = QgsCoordinateReferenceSystem()
    if not crs.createFromWkt(source.GetProjectionRef()):
        raise ValueError("the source needs a valid CRS")
    world_to_pixel(pixel_to_world([0, 0], transform), transform)
    return source, crs, list(transform)

def tree_halo(geometry, fraction=TREE_HALO_FRACTION):
    """axis aligned box around a tree footprint, grown to cover crown pixels outside the kite."""
    box = QgsRectangle(geometry.boundingBox())
    box.grow(fraction * max(box.width(), box.height()))
    return QgsGeometry.fromRect(box)


def tree_from_feature(feature, layer, transform, calculator=None):
    """ take qgis feature and convert into Tree class """ 
    attrs = {name: plain(feature[name]) for name in layer.fields().names() if name != LINK_FIELD}
    tree_id = str(attrs.get("tree_id") or "").strip()

    if not tree_id: 
        raise ValueError(f"missing tree_id in {layer.name()}, feature {feature.id()} ")
    pose = TreePose.from_feature(feature)
    if pose.box is None:
        shape = feature.geometry()
        parts = shape.asMultiPolygon() if shape.isMultipart() else [shape.asPolygon()]
        if not parts or not parts[0]:
            raise ValueError(f"EMPTY KITE GEOMETRY FOR {tree_id}")
        vertices = sorted((p.x(), p.y()) for p in parts[0][0][:-1])
        clicked = sorted((p.x(), p.y()) for p in pose.points)
        if len(vertices) != len(clicked) or any(math.dist(a, b) > 1e-7 for a, b in zip(vertices, clicked)):
            raise ValueError(f"KITE GEOMETRY AND LANDMARK FIELDS DISAGREE FOR {tree_id}")
    mapped = pose.transformed(transform)
    geometry = mapped.footprint()
    ring = [[p.x(), p.y()] for p in geometry.asPolygon()[0]]
    points = [[p.x(), p.y()] if p is not None else None for p in mapped.points]
    key = re.sub(r"[^A-Za-z0-9_-]", "_", tree_id)
    # roboflow infers splits from words anywhere in a filename, including custom tree ids
    key = re.sub(r"(?=train|valid|test).", r"\g<0>~", key, flags=re.IGNORECASE)
    return Tree(tree_id, key, points, ring, geometry, attrs, layer.source(), int(feature.id()),
                layer.crs().toWkt(), mapped.visibility,
                uses_named_roles(mapped, feature),
                mapped.kite(), mapped.box is not None,
                axis_length_metres(*pose.points[:2], calculator) if calculator is not None else None,
                tree_halo(geometry))



def collect_null_areas(project, options, raster_crs, transform, source):
    layer = project.mapLayer(options.sample_area_layer_id)

    if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
        raise ValueError("choose a valid null-area polygon layer")

    features = (
        layer.getSelectedFeatures()
        if layer.selectedFeatureCount() > 0
        else layer.getFeatures()
    )

    mapper = QgsCoordinateTransform(layer.crs(), raster_crs, project)
    areas = []
    width, height = options.fixed_dimensions

    for feature in features:
        shape = QgsGeometry(feature.geometry())
        shape.transform(mapper)
        xmin, ymin, xmax, ymax = pixel_bbox([
            world_to_pixel([p.x(), p.y()], transform) for p in shape.vertices()])
        bounds = (
                  max(0, math.ceil(xmin)),
                  max(0, math.ceil(ymin)), 
                  min(source.RasterXSize - width, math.floor(xmax - width)),
                  min(source.RasterYSize - height, math.floor(ymax - height))
                  ) 
        if bounds[0] <= bounds[2] and bounds[1] <= bounds[3]:
            areas.append(
                    {
                        "geometry": shape, 
                        "bounds": bounds, 
                        "region_id": str(feature.id()), 
                        "attributes": {
                                name: plain(feature[name]) 
                                for name in layer.fields().names()
                                }
                        })
    return sorted(areas, key=lambda area: area["region_id"])

def collect_trees(project, options, raster_crs, *, allow_edits=False):
    trees, targets, ids, keys, sources = [], [], set(), set(), set()
    index = QgsSpatialIndex()
    measure_lengths = any(pct and options.split_rules[name].size_measure == "length_m"
                          and options.split_rules[name].limits_size
                          for name, pct in zip(SPLIT_NAMES, options.split_percentages or ()))
    for layer_id in options.kite_layer_ids:
        layer = project.mapLayer(layer_id)
        if not is_export_source(layer) or not layer.crs().isValid():
            raise ValueError("a chosen kite layer is missing, invalid, or has no CRS")
        if layer.isEditable() and not allow_edits:
            raise ValueError(f"save edits and turn editing off for {layer.name()!r}")
        if layer.source() in sources:
            raise ValueError("the same data source is selected twice. choose only one copy")
        sources.add(layer.source())
        transform = QgsCoordinateTransform(layer.crs(), raster_crs, project)
        calculator = distance_calculator(layer.crs()) if measure_lengths else None
        selected = set(layer.selectedFeatureIds())
        iterator, feature = layer.getFeatures(), QgsFeature()
        try:
            while iterator.nextFeature(feature):
                tree = tree_from_feature(feature, layer, transform, calculator)
                if tree.tree_id in ids or tree.key.casefold() in keys:
                    raise ValueError(f"duplicate tree ID or output filename: {tree.tree_id!r}")
                ids.add(tree.tree_id)
                keys.add(tree.key.casefold())
                number = len(trees)
                trees.append(tree)
                item = QgsFeature()
                item.setId(number)
                # the halo covers the footprint, so one index serves exact and halo queries
                item.setGeometry(tree.halo)
                if not index.addFeature(item):
                    raise RuntimeError("could not index a kite")
                if not options.selected or feature.id() in selected:
                    targets.append(number)
                feature = QgsFeature()
        finally:
            iterator.close()
    targets.sort(key=lambda n: trees[n].tree_id)
    if options.limit is not None:
        targets = targets[:options.limit]
    return trees, targets, index

def read_band_arrays(dataset, bands, size):
    width, height = size
    valid = np.ones((height, width), dtype=bool)
    arrays = []
    for number in bands:
        band = dataset.GetRasterBand(number)
        array = band.ReadAsArray(buf_xsize=width, buf_ysize=height)
        mask = band.GetMaskBand().ReadAsArray(buf_xsize=width, buf_ysize=height)
        if array is None or mask is None:
            raise OSError(f"COULD NOT READ BAND {number} OR ITS VALIDITY MASK")
        if np.iscomplexobj(array):
            array = np.abs(array)
        valid &= (mask > 0) & np.isfinite(array)
        arrays.append(array)
    return arrays, valid

def display_ranges(source, options, *, bands=None):
    bands = options.png_bands if bands is None else bands
    if max(bands) > source.RasterCount:
        raise ValueError(f"SELECTED BAND EXCEEDS THE RASTER BAND COUNT ({source.RasterCount})")
    if options.stretch == "byte":
        return [[0.0, 255.0] for _ in bands]
    size = png_dimensions(source.RasterXSize, source.RasterYSize, 1024)
    arrays, valid = read_band_arrays(source, bands, size)
    if not valid.any():
        if options.separate_bands:
            # other native bands can contain data even when the preview channels have no joint coverage
            return [[0.0, 255.0] for _ in bands]
        raise ValueError("NO VALID PIXELS IN THE SELECTED BANDS FOR THE PERCENTILE STRETCH")
    ranges = []
    for array in arrays:
        low, high = map(float, np.percentile(array[valid], [2, 98]))
        ranges.append([low, high if high > low else low + 1.0])
    return ranges

def offset_window(center_x, center_y, size, minimum, maximum, rng, *, height=None):

    angle = rng.uniform(0.0, math.tau)

    radius = math.sqrt(
        rng.uniform(minimum**2, maximum**2)
    )

    shifted_x = center_x + radius * math.cos(angle)
    shifted_y = center_y + radius * math.sin(angle)

    left = round(shifted_x - size / 2)
    height = size if height is None else height
    top = round(shifted_y - height / 2)

    return [left, top, size, height]

def whole_target_in_frame(nearby):
    return any(label["is_target"] and not label["truncated"] for _, label in nearby)


def make_sample(target, 
                trees,
                index,
                source,
                transform,
                options, 
                *, 
                used_windows, 
                rng, 
                kind="centered", 
                preview_clipped=False,
                ):
    """ builds one centered or offset sample of the raster 
    corresponding to target tree return None when center crop was already exported 
    retreis duplicates or unsuiotable offset windows 
    the caller records the window in used winmdows after saving to avoid duplicate 
    """

    if kind == "centered":
        
        # get requested window from raster given target
        window, padding_clipped = crop_window(
            target.ring,
            transform,
            source.RasterXSize,
            source.RasterYSize,
            options.padding_fraction,
            options.min_padding_pixels,
            options.fixed_size if options.crop_mode == "fixed" else None,
            square=options.crop_mode == "square",
            fixed_height=options.fixed_height,
            )
        attempts = 1 
    else:
        if options.crop_mode != "fixed":
            raise ValueError("offset sampling requires fixed crop window")

        width, height = options.fixed_dimensions

        # locate trees bounding box in source pixels 
        x0, y0, x1, y1 = pixel_bbox([
            world_to_pixel(point, transform)
            for point in target.ring 
            ])

        center_x = (x0 + x1) / 2
        center_y = (y0 + y1) /2 

        padding_clipped = None
        attempts = options.sample_max_attempts 

    for _ in range(attempts):
        if kind == "offset":
            window = offset_window(
                    center_x, 
                    center_y, 
                    width,
                    options.offset_min_px, 
                    options.offset_max_px, 
                    rng, height=height
                    )


        left, top, width, height = window

        # reject window outside of raster
        if (
                left < 0 
                or top < 0
                or left + width > source.RasterXSize 
                or top + height > source.RasterYSize
                ):
            continue 
        # share this set across every exported tree
        key = tuple(window)

        if key in used_windows:
            if kind == "centered":
                return None 
            continue 


        crop_transform = shifted_transform(transform, left, top)
        corners = [pixel_to_world(p, crop_transform) for p in bbox_ring([0, 0, width, height])]
        footprint = polygon(corners)

        nearby, omitted, context = [], [], []
        png_size = png_dimensions(width, height, options.png_max_size)

        candidates = index.intersects(footprint.boundingBox())
        
        for number in sorted(candidates):
            tree = trees[number]
            if not tree.geometry.intersects(footprint):
                # unlabeled crown pixels near the kite still tie this crop to the tree's split
                if tree.halo.intersects(footprint):
                    context.append(tree.tree_id)
                continue
            label = pixel_label(
                    tree.points,
                    tree.ring,
                    crop_transform, width, height, tree.visibility, tree.named_roles
                    )
            x0, y0, x1, y1 = label["bbox_xyxy_px"]
            if not (x1 > x0 and y1 > y0):
                context.append(tree.tree_id)
            else:
                label.update(
                        tree_id=tree.tree_id,
                        is_target=tree.tree_id == target.tree_id
                        )
                if (label["truncated"] and not label["is_target"]
                        and (options.edge_min_width_px or options.edge_min_height_px)):
                    w, h = png_bbox(label, (width, height), png_size)[2:]
                    if w + 1e-7 < options.edge_min_width_px or h + 1e-7 < options.edge_min_height_px:
                        omitted.append(tree.tree_id)
                        continue
                nearby.append((number, label))
        require_whole_target = not preview_clipped if kind == "centered" else not options.allow_partial_trees
        if require_whole_target and not whole_target_in_frame(nearby):
            if kind == "centered":
                raise ValueError("TARGET WOULD BE MISSING OR TRUNCATED")
            continue

        return {
                "sample_id": (
                    f"{target.key}_{kind}_"
                    f"{left}_{top}_{width}_{height}"
                    ), 
                "sample_kind": kind, 
                "target_tree_id": target.tree_id,
                "window": window,
                "geotransform": crop_transform,
                "corners": corners,
                "padding_clipped": padding_clipped,
                "omitted_edge_tree_ids": omitted,
                "context_tree_ids": context,
                "nearby": nearby
                }


def make_null_sample(areas, 
                     trees,
                     index, 
                     source, 
                     transform,
                     options,
                     *,
                     used_windows, 
                     rng 
                     ):
    width, height = options.fixed_dimensions
    weights = [
                (a["bounds"][2] - a["bounds"][0] + 1) * 
                (a["bounds"][3] - a["bounds"][1] + 1) for a in areas
               ]
    for _ in range(options.sample_max_attempts):
        area = rng.choices(areas, weights=weights, k=1)[0]
        xmin, ymin, xmax, ymax = area["bounds"]
        left, top = rng.randint(xmin, xmax), rng.randint(ymin, ymax)
        window = [left, top, width, height]
        if tuple(window) in used_windows:
            continue 
        crop_transform = shifted_transform(transform, left, top)
        corners = [
                pixel_to_world(p, crop_transform) 
                for p in bbox_ring([0, 0, width, height])
                ]
        footprint = polygon(corners) 
        if not area["geometry"].contains(footprint):
            continue 
        if any(
                trees[n].halo.intersects(footprint)
                for n in index.intersects(footprint.boundingBox())
                ):
            continue 
        valid = np.ones((height, width), dtype=bool)
        for number in set(options.png_bands):
            band = source.GetRasterBand(number)
            data = band.ReadAsArray(*window)
            mask = band.GetMaskBand().ReadAsArray(*window)
            if data is None or mask is None:
                raise ValueError("data is None")

            valid &= (mask > 0) & np.isfinite(data) 
            
        if not valid.all(): 
            continue 
        return {"sample_id": f"null_{left}_{top}_{width}_{height}", "sample_kind": "null",
                "target_tree_id": "", "region_id": area["region_id"],
                "region_attributes": area["attributes"], "window": window,
                "geotransform": crop_transform, "corners": corners,
                "padding_clipped": False, "nearby": []} 

    raise ValueError(f"no tree-free, valid null crop after {options.sample_max_attempts} attempts; "
                     "remaining null requests stopped")


def sample_tags(sample, fields, export_id): 
    aliases = {"exposure": "visibility", "damage_class_name":"damage_class", "ground_type":"ground"}
    tags = {"group_"+sample["split_group"], "sample_"+sample["sample_kind"]}
    if "region_id" in sample:
        tags.add(f"region_{export_id}_{sample['region_id']}")
    attributes = [link["attributes"] for link in sample["annotations"]]
    attributes.append(sample.get("region_attributes", {}))
    for attrs in attributes:
        for field in fields:
            if attrs.get(field) is not None and str(attrs[field]).strip():
                tags.add(f"{aliases.get(field, field)}_{attrs[field]}")
    return sorted(
            {
                re.sub(r"[^a-z0-9_-]+", "_", tag.lower()).strip("_")[:64] 
                for tag in tags
            }
        )


def rotated_sample(sample, degrees):
    """describe a clockwise rotation on the same source footprint."""
    width, height = sample["window"][2:]
    transform = sample["geotransform"]
    variant = dict(sample, rotation_clockwise=degrees, tif_size=[width, height])
    if not degrees:
        return variant
    # map original pixel edges directly into the rotated image
    pixels = {90: (height, 0, -1, 0, 1, 0),
              180: (width, -1, 0, height, 0, -1),
              270: (0, 0, 1, width, -1, 0)}[degrees]
    for _ in range(degrees // 90):
        x, a, b, y, d, e = transform
        # the old bottom left becomes the new top left, using continuous pixel edges
        transform = [x + height * b, -b, a, y + height * e, -e, d]
        width, height = height, width

    nearby = []
    for number, original in sample["nearby"]:
        points = [pixel_to_world(p, pixels) if p is not None else None for p in original["keypoints_px_p0_p1_p2_p3"]]
        ring = [pixel_to_world(p, pixels) for p in original["polygon_px"]]
        label = label_from_pixels(points, ring, width, height, original.get("source_visibility"), original.get("named_roles", False))
        label.update(tree_id=original["tree_id"], is_target=original["is_target"])
        nearby.append((number, label))
    variant.update(sample_id=f"{sample['sample_id']}_r{degrees}", geotransform=transform,
                   corners=[pixel_to_world(p, transform) for p in bbox_ring([0, 0, width, height])],
                   nearby=nearby, tif_size=[width, height])
    return variant


TIFF_OPTIONS = ["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER"]


def copy_band_calibration(source, destination):
    destination.SetDescription(source.GetDescription())
    destination.SetUnitType(source.GetUnitType())
    if source.GetScale() is not None:
        destination.SetScale(source.GetScale())
    if source.GetOffset() is not None:
        destination.SetOffset(source.GetOffset())
    imagery = source.GetMetadata("IMAGERY")
    if imagery:
        destination.SetMetadata(imagery, "IMAGERY")


def native_crop(source, window, single_band=None, *, path=None):
    """read the native window, preserving the selected band's validity mask."""
    mask = "auto"
    dtype = gdal.GDT_Unknown
    if single_band is not None:
        selected = source.GetRasterBand(single_band)
        dtype = selected.DataType
        flags = selected.GetMaskFlags()
        if flags == 0 or flags & gdal.GMF_ALPHA:
            mask = f"mask,{single_band}"
    image = gdal.Translate(str(path) if path else "", source, options=gdal.TranslateOptions(
        format="GTiff" if path else "MEM", srcWin=window, overviewLevel="NONE", strict=True, outputType=dtype,
        bandList=[single_band] if single_band is not None else None, maskBand=mask,
        creationOptions=TIFF_OPTIONS if path else []))
    if image is None:
        raise OSError("COULD NOT READ THE NATIVE CROP" if path is None else f"COULD NOT WRITE GEOTIFF {path.name}")
    if single_band is not None:
        copy_band_calibration(selected, image.GetRasterBand(1))
    return image


def write_tiff(source, path, sample, single_band=None):
    image = native_crop(source, sample["window"], single_band, path=path)
    if image.FlushCache() not in (None, gdal.CE_None):
        raise OSError(f"COULD NOT FLUSH GEOTIFF {path.name}")
    return image


def write_band_stack(directory, key, source):
    """reference the aligned native bands by relative filename on their exact pixel grid."""
    stack = None
    for number in range(1, source.RasterCount + 1):
        name = f"{key}.tb{number:02d}.tif"
        template = gdal.Translate("", str(directory / name), format="VRT")
        if template is None:
            raise OSError(f"COULD NOT BUILD A VIRTUAL RASTER FOR {name}")
        original = source.GetRasterBand(number)
        template_band = template.GetRasterBand(1)
        copy_band_calibration(original, template_band)
        template_band.SetColorInterpretation(original.GetColorInterpretation())
        root = ET.fromstring(template.GetMetadata("xml:VRT")[0])
        band = root.find("VRTRasterBand")
        root.remove(band)
        band.set("band", str(number))
        # each component can carry its own validity mask
        mask = root.find("MaskBand")
        if mask is not None:
            root.remove(mask)
            band.append(mask)
        for filename in band.iter("SourceFilename"):
            filename.set("relativeToVRT", "1")
            filename.text = name
        if stack is None:
            stack = root
        stack.append(band)
    ET.ElementTree(stack).write(directory / f"{key}.vrt", encoding="utf-8", xml_declaration=True)


def write_rotated_tiff(crop, path, sample):
    width, height = sample["tif_size"]
    turns = -sample["rotation_clockwise"] // 90
    output = gdal.GetDriverByName("GTiff").Create(
        str(path), width, height, crop.RasterCount, crop.GetRasterBand(1).DataType, TIFF_OPTIONS)
    if output is None:
        raise OSError(f"COULD NOT CREATE ROTATED GEOTIFF {path.name}")

    def rotate_band(source, destination):
        data = source.ReadAsArray()
        if data is None or destination.WriteArray(np.ascontiguousarray(np.rot90(data, turns))) != gdal.CE_None:
            raise OSError(f"COULD NOT ROTATE RASTER BAND IN {path.name}")

    try:
        output.SetGeoTransform(sample["geotransform"])
        output.SetProjection(crop.GetProjectionRef())
        output.SetMetadata(crop.GetMetadata())
        for number in range(1, crop.RasterCount + 1):
            source = crop.GetRasterBand(number)
            band = output.GetRasterBand(number)
            band.SetMetadata(source.GetMetadata())
            copy_band_calibration(source, band)
            band.SetColorInterpretation(source.GetColorInterpretation())
            if source.GetColorTable() is not None:
                band.SetColorTable(source.GetColorTable())
            if source.GetNoDataValue() is not None:
                band.SetNoDataValue(source.GetNoDataValue())
            rotate_band(source, band)

            # nodata and alpha masks follow their data bands automatically
            flags = source.GetMaskFlags()
            if flags == 0 or (flags == gdal.GMF_PER_DATASET and number == 1):
                if band.CreateMaskBand(flags) != gdal.CE_None:
                    raise OSError(f"COULD NOT CREATE VALIDITY MASK IN {path.name}")
                rotate_band(source.GetMaskBand(), band.GetMaskBand())
        if output.FlushCache() not in (None, gdal.CE_None):
            raise OSError(f"COULD NOT FLUSH ROTATED GEOTIFF {path.name}")
    finally:
        output = None


def make_png(crop, options, ranges, *, bands=None):
    size = png_dimensions(crop.RasterXSize, crop.RasterYSize, options.png_max_size)
    # the selected source band is band one in a single-band geotiff
    if bands is None:
        bands = options.rgb_bands if options.single_band is None else (1,)
    arrays, valid = read_band_arrays(crop, bands, size)
    return png_from_arrays(arrays, valid, ranges)


def png_from_arrays(arrays, valid, ranges):
    pixels = stretch_bands(arrays, valid, ranges)
    height, width, channels = pixels.shape
    image_format = QImage.Format.Format_Grayscale8 if channels == 1 else QImage.Format.Format_RGB888
    image = QImage(pixels.tobytes(), width, height, width * channels, image_format).copy()
    return image, float(valid.mean())


def write_png(image, path):
    if not image.save(str(path), "PNG"):
        raise OSError(f"COULD NOT SAVE {path.name}")


def draw_review(image, annotations, *, all_boxes=False):
    review = image.copy()
    gray = image.format() == QImage.Format.Format_Grayscale8
    # a dark outline and a light center keep marks visible on bright and dark bands
    strokes = (("black", 3, 1), ("white", 1, 0)) if gray else (("red", 1, 0),)
    painter = QPainter(review)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    try:
        for color, width, shadow in strokes:
            painter.setPen(QPen(QColor(color), width))
            for ann in annotations:
                points = [ann["keypoints"][i:i + 3] for i in range(0, 12, 3)]
                if all_boxes or ann["num_keypoints"] < 4:
                    painter.drawRect(QRectF(*ann["bbox"]))
                for a, b in ((0, 2), (2, 1), (1, 3), (3, 0), (0, 1)):
                    if points[a][2] and points[b][2]:
                        painter.drawLine(QPointF(*points[a][:2]), QPointF(*points[b][:2]))
                for name, (x, y, visible) in zip(ROLES, points):
                    if visible:
                        if visible == 1:
                            painter.drawRect(QRectF(x - 3, y - 3, 6, 6))
                        else:
                            painter.drawEllipse(QPointF(x, y), 3, 3)
                        painter.drawText(QPointF(x + 4 + shadow, y - 4 + shadow), name)
    finally:
        painter.end()
    return review


def write_vector_layer(path, name, geometry_type, rows, crs, first):
    layer = QgsVectorLayer(geometry_type, name, "memory")
    layer.setCrs(crs)
    fields = [QgsField("tree_id", QMetaType.Type.QString),
              QgsField("ta_export", QMetaType.Type.Int),
              QgsField("details_json", QMetaType.Type.QString)]
    provider = layer.dataProvider()
    if not provider.addAttributes(fields):
        raise RuntimeError(f"COULD NOT ADD FIELDS TO {name}")
    layer.updateFields()
    features = []
    for tree_id, geometry, details in rows:
        feature = QgsFeature(layer.fields())
        feature.setAttributes([tree_id, 1, json.dumps(details, allow_nan=False)])
        feature.setGeometry(geometry)
        features.append(feature)
    ok, added = provider.addFeatures(features)
    if not ok or len(added) != len(features):
        raise RuntimeError(f"cannot prepare {name} features")
    settings = QgsVectorFileWriter.SaveVectorOptions()
    settings.driverName, settings.layerName = "GPKG", name
    settings.actionOnExistingFile = (QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
        if first else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer)
    result = QgsVectorFileWriter.writeAsVectorFormatV3(
        layer, str(path), QgsProject.instance().transformContext(), settings)
    if result[0] != QgsVectorFileWriter.WriterError.NoError:
        raise OSError(f"COULD NOT WRITE {name} TO GEOPACKAGE: {result[1]}")


def write_vectors(path, trees, used, samples, crs, transform):
    kites, lines, boxes = [], [], []
    for number in sorted(used):
        tree = trees[number]
        details = {"source_layer": tree.source_layer, "source_fid": tree.source_fid,
                   "source_crs_wkt": tree.input_crs, "attributes": tree.attributes,
                   "keypoints_world_p0_p1_p2_p3": tree.points}
        details["source_visibility"] = tree.visibility
        if tree.kite is not None:
            kites.append((tree.tree_id, tree.kite, details))
        base, tip = tree.points[:2]
        if base is not None and tip is not None and base != tip:
            lines.append((tree.tree_id, QgsGeometry.fromPolylineXY([QgsPointXY(*base), QgsPointXY(*tip)]), details))
        box = pixel_bbox([world_to_pixel(p, transform) for p in tree.ring])
        boxes.append((
            tree.tree_id,
            tree.geometry if tree.explicit_box else polygon([pixel_to_world(p, transform) for p in bbox_ring(box)]), details)
            )
    crops = [(s["target_tree_id"], polygon(s["corners"]), s) for s in samples]
    for i, (name, kind, rows) in enumerate((
            ("kites", "Polygon", kites), ("fall_vectors", "LineString", lines),
            ("bounding_boxes", "Polygon", boxes), ("crop_bounds", "Polygon", crops))):
        write_vector_layer(path, name, kind, rows, crs, i == 0)


def write_split_groups(path, samples, split_export=False, run_id=None):
    if not split_export:
        for sample, group in zip(samples, split_groups(samples)):
            sample["split_group"] = f"{run_id or path.parent.name}_{group}"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        fields = ["target_tree_id", "split_group"]
        if split_export:
            fields.append("split")
        writer.writerow(["file_name", *fields])
        for sample in samples:
            for png in (sample["png"], *sample.get("band_pngs", {}).values()):
                writer.writerow([Path(png).name, *(sample[key] for key in fields)])

