"""put reviewed coco boxes and landmarks back into their original map locations."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4

from qgis.core import (
    QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeature, QgsGeometry,
    QgsPointXY, QgsProject, QgsSpatialIndex, QgsVectorFileWriter, QgsVectorLayer,
)

from .collector import CROWN_RULE, bbox_ring, coco_annotation, crown_order, pixel_bbox, pixel_to_world, world_to_pixel
from .damage_classes import DAMAGE_FIELDS
from .geometry import measure
from .landmarks import BOX_FIELD, LINK_FIELD, ROLES, TreePose, uses_named_roles, value
from .layers import (
    DEFAULT_LAYER_NAME, DEFAULT_VECTOR_NAME, SCHEMA_VERSION, create_fall_vector_feature,
    ensure_pose_fields, fall_vector_path, is_fall_vector, is_kite, open_fall_vectors,
    update_kite_geometry, upsert_fall_vector,
)


# roboflow can round a coordinate when serializing the reviewed image
PIXEL_TOLERANCE = 0.05
POSSIBLE_MATCH = 0.38
STRONG_MATCH = 0.72
MATCH_MARGIN = 0.12
ABSENT = (0, 0, 0)


def close(a, b):
    return all(abs(x - y) <= PIXEL_TOLERANCE for x, y in zip(a, b))


def clip_box(box, size):
    return [max(0, box[0]), max(0, box[1]), min(size[0], box[2]), min(size[1], box[3])]


def read_json(path):
    with Path(path).open(encoding="utf-8") as stream:
        return json.load(stream)


def image_key(name):
    name = Path(str(name).replace("\\", "/")).name.lower()
    name = re.split(r"\.rf\.[a-z0-9_-]+\.", name, maxsplit=1)[0]
    name = re.sub(r"[._](png|jpe?g)$", "", name)
    return name.replace(".", "_")


def category_order(category):
    names = category.get("keypoints", [])
    aliases = {"root": "base", "crownleft": "left", "leftcrown": "left",
               "crownright": "right", "rightcrown": "right"}
    roles = [re.sub(r"[^a-z0-9]", "", str(n).lower()) for n in names]
    roles = [aliases.get(n, n) for n in roles]
    if len(set(roles)) != len(roles) or set(roles) - set(ROLES):
        raise ValueError(f"UNRECOGNIZED OR DUPLICATE LANDMARK ROLES {names}")
    if not roles and "tree" not in str(category.get("name", "")).lower():
        raise ValueError(f"EXPECTED A TREE CATEGORY, RECEIVED {category.get('name')}")
    return [ROLES.index(n) for n in roles]


@dataclass
class Label:
    box: list
    points: list

    @classmethod
    def read(cls, annotation, order):
        x, y, w, h = map(float, annotation["bbox"])
        if not all(map(math.isfinite, (x, y, w, h))) or min(w, h) <= 0:
            raise ValueError("A REVIEWED TREE NEEDS A FINITE BOX WITH POSITIVE AREA")
        flat = annotation.get("keypoints") or []
        if flat and len(flat) != 3 * len(order):
            raise ValueError("KEYPOINT COUNT DOES NOT MATCH THE CATEGORY'S LANDMARK NAMES")
        points = [ABSENT] * 4
        for i in range(len(flat) // 3):
            px, py, v = flat[i * 3:i * 3 + 3]
            if v not in (0, 1, 2) or (v and not all(map(math.isfinite, (px, py)))):
                raise ValueError("INVALID LANDMARK POSITION OR VISIBILITY")
            if v:
                points[order[i]] = (float(px), float(py), int(v))
        return cls([x, y, x + w, y + h], points)

    def stored(self):
        return {"box": self.box, "points": self.points}

    def signature(self):
        return tuple(round(n, 5) for n in [*self.box, *(v for p in self.points for v in p)])


class CropView:
    def __init__(self, sample, name, run, to_layer, to_raster):
        self.name = name
        self.affine = sample["geotransform"]
        self.size = sample["png_size"]
        native = sample.get("tif_size", sample["window"][2:])
        self.scale = [n / p for n, p in zip(native, self.size)]
        self.to_layer, self.to_raster = to_layer, to_raster
        self.original = {}
        self.native_labels = {}
        # runs under the current rule ordered every crown pair by side, not by stored slot
        self.crown_rule = run.get("crown_rule") == CROWN_RULE
        for link in sample["annotations"]:
            ann, order = coco_annotation(link["native_label"], 0, 0, native, self.size,
                                         run["options"].get("canonicalize_sides", True))
            self.original[str(link["tree_id"])] = (
                Label.read(ann, range(4)), link.get("coco_order_as_original_p_indices", order),
                link.get("attributes", {}))
            self.native_labels[str(link["tree_id"])] = link["native_label"]
        version = run.get("export_id")
        if not version:
            version = [(tree_id, label.stored(), order, {k: attrs.get(k) for k in DAMAGE_FIELDS})
                       for tree_id, (label, order, attrs) in sorted(self.original.items())]
        key = json.dumps([version, name, self.affine, self.size, run["raster_crs_wkt"]], sort_keys=True)
        self.key = sha256(key.encode()).hexdigest()

    def world(self, xy):
        p = pixel_to_world([s * v for s, v in zip(self.scale, xy)], self.affine)
        return self.to_layer.transform(QgsPointXY(*p))

    def pixel(self, p):
        p = self.to_raster.transform(p)
        xy = world_to_pixel([p.x(), p.y()], self.affine)
        return [v / s for v, s in zip(xy, self.scale)]

    def footprint(self, box):
        return QgsGeometry.fromPolygonXY([[self.world(p) for p in bbox_ring(box)]])

    def original_pose(self, tree_id):
        label = self.native_labels[tree_id]
        _, order, _ = self.original[tree_id]
        native = label["keypoints_px_p0_p1_p2_p3"]
        flags = label.get("source_visibility", [2 if p is not None else 0 for p in native])

        def location(p):
            return self.world([v / s for v, s in zip(p, self.scale)])

        points = tuple(location(native[i]) if flags[i] else None for i in order)
        ring = bbox_ring(label["bbox_unclipped_xyxy_px"])
        if label.get("named_roles") and (0 in flags or self.original[tree_id][2].get(BOX_FIELD)):
            ring = label["polygon_px"]
        box = QgsGeometry.fromPolygonXY([[location(p) for p in ring]])
        return TreePose(points, tuple(flags[i] for i in order), box)

    def bounds(self, geometry):
        return pixel_bbox([self.pixel(p) for p in geometry.asPolygon()[0]])

    def project(self, pose):
        points = []
        for p, v in zip(pose.points, pose.visibility):
            xy = self.pixel(p) if v else None
            if xy and all(-1e-6 <= n <= m + 1e-6 for n, m in zip(xy, self.size)):
                points.append((*xy, v))
            else:
                points.append(ABSENT)
        return Label(clip_box(self.bounds(pose.footprint()), self.size), points)


def affinity(a, b):
    ax, ay, ar, ab = a.box
    bx, by, br, bb = b.box
    overlap = max(0, min(ar, br) - max(ax, bx)) * max(0, min(ab, bb) - max(ay, by))
    if not overlap:
        return 0
    iou = overlap / ((ar - ax) * (ab - ay) + (br - bx) * (bb - by) - overlap)
    distances = [math.dist(p[:2], q[:2]) for p, q in zip(a.points, b.points) if p[2] and q[2]]
    if not distances:
        return iou
    scale = max(2, 0.2 * math.hypot(ar - ax, ab - ay))
    agreement = sum(max(0, 1 - d / scale) for d in distances) / len(distances)
    if len(distances) == 1:
        return max(iou, (2 * iou + agreement) / 3)
    return max(iou, (iou + 2 * agreement) / 3)


@dataclass
class Record:
    tree_id: str
    fid: int | None
    pose: TreePose
    history: dict
    number: int
    changed: bool = False
    linked: bool = False
    named_roles: bool = False
    edited_roles: set = field(default_factory=set)
    edited_boxes: list = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    updates: dict = field(default_factory=dict)

    def baseline(self, view):
        if view.key in self.history:
            return Label(**self.history[view.key]["label"])
        original = view.original.get(self.tree_id)
        return original[0] if original else None


def conflict(view, record, detail):
    raise ValueError(f"CONFLICTING {detail} FOR TREE {record.tree_id} IN {view.name}. "
                     "RECONCILE THE OVERLAPPING REVIEWS OR IMPORT ONE REVIEWED IMAGE FOR THIS TREE.")


def apply_observation(record, view, label, native_id, roles, attributes, new):
    before = record.baseline(view)
    pose = record.pose
    points, flags = list(pose.points), list(pose.visibility)
    if view.crown_rule:
        # derive the slot order from the pose as it is now, so an earlier import that
        # already stored the crown in canonical order is not swapped back
        order = crown_order([view.pixel(p) if p is not None else None for p in points])
    else:
        order = view.original.get(record.tree_id, (None, range(4)))[1]
        if record.named_roles:
            order = range(4)
    if list(order) != list(range(4)):
        points = [points[i] for i in order]
        flags = [flags[i] for i in order]
    edited = False
    for i, (x, y, v) in enumerate(label.points):
        if i not in roles:
            continue
        if before and close(before.points[i], (x, y, v)):
            continue
        if not before and not v:
            continue
        if flags[i] == v and (not v or close(view.pixel(points[i]), (x, y))):
            if before or new:
                record.edited_roles.add(i)
            continue
        if i in record.edited_roles:
            conflict(view, record, ROLES[i].upper())
        points[i], flags[i] = (view.world((x, y)) if v else None), v
        record.edited_roles.add(i)
        edited = True

    full = view.bounds(pose.footprint())
    last_box = before.box if before else clip_box(full, view.size)
    box = pose.box
    edges = [i for i in range(4) if abs(last_box[i] - label.box[i]) > PIXEL_TOLERANCE]
    if edges:
        proposed = list(label.box)
        for i, edge in enumerate((0, 0, *view.size)):
            outside = full[i] < edge if i < 2 else full[i] > edge
            if i not in edges or (outside and abs(proposed[i] - edge) <= PIXEL_TOLERANCE):
                proposed[i] = full[i]
        if proposed[2] <= proposed[0] or proposed[3] <= proposed[1]:
            conflict(view, record, "BOX EDGES")
        if not close(proposed, full):
            candidate = view.footprint(proposed)
            for earlier, raw, changed_edges in record.edited_boxes:
                projected = clip_box(earlier.bounds(candidate), earlier.size)
                if any(abs(projected[i] - raw[i]) > PIXEL_TOLERANCE for i in changed_edges):
                    conflict(view, record, "BOXES")
            box, edited = candidate, True
    if new or not before or edges:
        record.edited_boxes.append((view, clip_box(label.box, view.size), range(4) if not before else edges))
    if edited:
        if box is None:
            # keep the exported detection bounds independent of corrected landmarks
            box = view.footprint(full)
        record.pose = TreePose(tuple(points), tuple(flags), box)
        record.named_roles = True
        record.changed = True
    history = record.history.get(view.key, {})
    original = view.original.get(record.tree_id)
    previous = {**(original[2] if original else {}), **history.get("attributes", {})}
    if new and original:
        attributes = {**original[2], **attributes}
    attrs = {k: attributes[k] for k in DAMAGE_FIELDS if k in attributes}
    for k, v in attrs.items():
        if v is not None and not isinstance(v, str):
            raise ValueError(f"EXPECTED TEXT FOR THE TREE ATTRIBUTE {k.upper()}")
        if not new and k in previous and previous[k] == v:
            continue
        if k in record.updates and record.updates[k] != v:
            conflict(view, record, k.upper())
        if record.metadata.get(k) != v:
            record.updates[k] = v
    entry = {**history, "label": label.stored(), "native_id": native_id or history.get("native_id"),
             "attributes": {**history.get("attributes", {}), **attrs}}
    if json.dumps(record.history.get(view.key), sort_keys=True) != json.dumps(entry, sort_keys=True):
        record.history[view.key] = entry
        record.linked = True


class ReviewIndex:
    def __init__(self, layer):
        self.records, self.numbers, self.native = {}, {}, {}
        self.previous_labels = defaultdict(set)
        self.ambiguous = 0
        aliases = defaultdict(set)
        self.index = QgsSpatialIndex()
        for feature in layer.getFeatures():
            tree_id = str(value(feature, "tree_id") or "")
            if not tree_id or tree_id in self.records:
                raise ValueError(f"MISSING OR DUPLICATE MAP TREE ID {tree_id}")
            history = json.loads(value(feature, LINK_FIELD) or "{}")
            record = self.add(tree_id, feature.id(), TreePose.from_feature(feature), history)
            record.named_roles = uses_named_roles(record.pose, feature)
            record.metadata = {k: value(feature, k) for k in DAMAGE_FIELDS}
            for name in ("review_tree_id", "roboflow_tree_id"):
                alias = value(feature, name)
                if alias:
                    aliases[str(alias)].add(tree_id)
            for key, entry in history.items():
                self.bind(key, entry.get("native_id"), record)
                if entry.get("external_tree_id"):
                    aliases[entry["external_tree_id"]].add(tree_id)
                self.previous_labels[key, Label(**entry["label"]).signature()].add(tree_id)
        self.aliases = {alias: next(iter(ids)) for alias, ids in aliases.items()
                        if len(ids) == 1 and alias not in self.records}

    def add(self, tree_id, fid, pose, history):
        record = Record(tree_id, fid, pose, history, len(self.records))
        self.records[tree_id] = self.numbers[record.number] = record
        self.index.addFeature(record.number, pose.footprint().boundingBox())
        return record

    def bind(self, key, native, record):
        if native is not None:
            pair = (key, native)
            if pair in self.native and self.native[pair] is not record:
                raise ValueError("TWO TREES SHARE A ROBOFLOW BOX ID IN ONE IMAGE")
            self.native[pair] = record

    def candidates(self, view, label, projected):
        bounds = view.footprint(label.box).boundingBox()
        ids = {self.numbers[n].tree_id for n in self.index.intersects(bounds)}
        x, y, right, bottom = label.box
        for tree_id, (original, _, _) in view.original.items():
            a, b, c, d = original.box
            if x < c and y < d and right > a and bottom > b:
                ids.add(tree_id)
        scores = {}
        for tree_id in ids:
            record = self.records.get(tree_id)
            if record is None:
                score = affinity(label, view.original[tree_id][0])
            else:
                previous = record.baseline(view)
                if tree_id not in projected:
                    projected[tree_id] = view.project(record.pose)
                score = max(affinity(label, projected[tree_id]), affinity(label, previous) if previous else 0)
            if score >= POSSIBLE_MATCH:
                scores[tree_id] = score
        return scores

    def image(self, view, observations):
        view.original = {self.aliases.get(t, t): entry for t, entry in view.original.items()}
        assigned, used = {}, set()
        supplied = {}
        unbound = defaultdict(list)
        for i, (ann, label, native, _) in enumerate(observations):
            external = ann.get("tree_id")
            given = str(external) if external is not None else ""
            if given:
                if given in supplied.values():
                    raise ValueError(f"TWO BOXES CLAIM TREE {given} IN {view.name}")
                supplied[i] = given
            known = self.aliases.get(given, given)
            linked = self.native.get((view.key, native))
            tree_id = known if known in self.records or known in view.original else None
            if tree_id and linked and linked.tree_id != tree_id:
                raise ValueError(f"CONFLICTING TREE IDS IN {view.name}")
            tree_id = tree_id or (linked.tree_id if linked else None)
            if tree_id:
                if tree_id in used:
                    raise ValueError(f"TWO BOXES CLAIM TREE {tree_id} IN {view.name}")
                assigned[i] = tree_id
                used.add(tree_id)
            else:
                unbound[label.signature()].append(i)

        for signature, group in unbound.items():
            exact = sorted(self.previous_labels.get((view.key, signature), set()) - used)
            if len(group) == len(exact) == 1:
                assigned[group[0]] = exact[0]
                used.add(exact[0])
            elif exact:
                # identical duplicate observations can survive coco id renumbering as a group
                for i in group:
                    attrs = observations[i][0].get("attributes") or {}
                    direct = next((t for t in exact if t not in used and
                                   self.records[t].history[view.key].get("attributes", {}) == attrs), None)
                    if direct:
                        assigned[i] = direct
                        used.add(direct)

        projected = {}
        pending = {i: self.candidates(view, item[1], projected) for i, item in enumerate(observations)
                   if i not in assigned}

        # assign strong reciprocal matches before resolving nearby unbound boxes
        while pending:
            rankings = {i: sorted(((s, t) for t, s in scores.items() if t not in used), reverse=True)
                        for i, scores in pending.items()}
            resolved = []
            for i, ranking in rankings.items():
                if not ranking:
                    assigned[i] = None
                    resolved.append(i)
                    continue
                score, tree_id = ranking[0]
                other = max((c.get(tree_id, 0) for j, c in pending.items() if j != i), default=0)
                runner_up = ranking[1][0] if len(ranking) > 1 else 0
                if score >= STRONG_MATCH and score - max(other, runner_up) >= MATCH_MARGIN:
                    assigned[i] = tree_id
                    used.add(tree_id)
                    resolved.append(i)
            if not resolved:
                # preserve ambiguous trees separately instead of choosing a neighbor
                self.ambiguous += len(pending)
                for i in pending:
                    assigned[i] = None
                break
            for i in resolved:
                del pending[i]

        for i, (ann, label, native, roles) in enumerate(observations):
            tree_id = assigned[i] or supplied.get(i)
            record = self.records.get(tree_id)
            new = record is None
            if new:
                if tree_id in view.original:
                    pose = view.original_pose(tree_id)
                else:
                    points = tuple(view.world(p[:2]) if p[2] else None for p in label.points)
                    pose = TreePose(points, tuple(p[2] for p in label.points), view.footprint(label.box))
                record = self.add(tree_id or str(uuid4()), None, pose, {})
                record.named_roles = True
            old_bounds = record.pose.footprint().boundingBox()
            attributes = ann.get("attributes") or {}
            apply_observation(record, view, label, native, roles, attributes, new)
            external = supplied.get(i)
            if external and external != record.tree_id:
                self.aliases[external] = record.tree_id
                record.history[view.key]["external_tree_id"] = external
                record.linked = True
            current = record.pose.footprint().boundingBox()
            if old_bounds != current:
                previous = QgsFeature(record.number)
                previous.setGeometry(QgsGeometry.fromRect(old_bounds))
                self.index.deleteFeature(previous)
                self.index.addFeature(record.number, current)
            self.bind(view.key, native, record)


def review_files(path):
    path = Path(path)
    if path.is_file():
        return [path]
    files = sorted(path.rglob("_annotations.coco.json"))
    if not files:
        files = sorted(path.glob("*.coco.json")) or sorted(path.glob("annotations.json"))
    if not files:
        raise ValueError("CHOOSE AN EXTRACTED COCO KEYPOINT EXPORT WITH AN ANNOTATIONS JSON FILE")
    return files


def read_reviews(index, manifest_path, review_path, layer):
    manifest = read_json(manifest_path)
    run = read_json(Path(manifest_path).with_name("run.json"))
    crs = QgsCoordinateReferenceSystem()
    if not crs.createFromWkt(run["raster_crs_wkt"]) or not layer.crs().isValid():
        raise ValueError("THE SOURCE RUN AND ANNOTATION LAYER EACH NEED A VALID CRS")
    context = QgsProject.instance().transformContext()
    transforms = (QgsCoordinateTransform(crs, layer.crs(), context),
                  QgsCoordinateTransform(layer.crs(), crs, context))
    samples = {}
    for sample in manifest["samples"]:
        for path in [sample["png"], *sample.get("band_pngs", {}).values()]:
            name = Path(path).name
            key = image_key(name)
            if key in samples:
                raise ValueError(f"AMBIGUOUS SOURCE IMAGE NAME {name}")
            samples[key] = sample, name
    seen = set()
    for path in review_files(review_path):
        coco = read_json(path)
        images = {im["id"]: im for im in coco["images"]}
        categories = {cat["id"]: cat for cat in coco["categories"]}
        if len(images) != len(coco["images"]):
            raise ValueError(f"DUPLICATE COCO IMAGE IDS IN {path.name}")
        grouped = defaultdict(list)
        for ann in coco["annotations"]:
            if ann["image_id"] not in images or ann["category_id"] not in categories:
                raise ValueError(f"ANNOTATION REFERENCES AN UNKNOWN IMAGE OR CATEGORY IN {path.name}")
            grouped[ann["image_id"]].append(ann)
        for image_id, im in images.items():
            image_extra = im.get("extra") or {}
            keys = {image_key(n) for n in (im["file_name"], image_extra.get("name")) if n}
            found = samples.keys() & keys
            if len(found) != 1:
                raise ValueError(f"COULD NOT IDENTIFY ONE ORIGINAL TREEANGLE PNG FOR {im['file_name']}")
            key = found.pop()
            sample, name = samples[key]
            if key in seen:
                raise ValueError(f"MULTIPLE REVIEWS OF THE SAME PNG {name}. SELECT ONE ORIGINAL-SIZE COPY.")
            seen.add(key)
            if sample["png_size"] != [im["width"], im["height"]]:
                raise ValueError(f"SIZE MISMATCH FOR {name}. EXPORT ORIGINAL-SIZE IMAGES FROM ROBOFLOW.")
            view = CropView(sample, name, run, *transforms)
            observations = []
            for ann in grouped[image_id]:
                roles = category_order(categories[ann["category_id"]])
                label = Label.read(ann, roles)
                left, top, right, bottom = clip_box(label.box, view.size)
                if right <= left or bottom <= top:
                    raise ValueError(f"TREE BOX FALLS OUTSIDE {name}")
                extra = ann.get("extra") or {}
                image_ref = extra.get("roboflow_image_id") or image_extra.get("roboflow_image_id")
                box_ref = extra.get("native_box_id")
                native = json.dumps([image_ref, box_ref]) if box_ref is not None else None
                observations.append((ann, label, native, roles))
            index.image(view, observations)
    if not seen:
        raise ValueError("THE REVIEW CONTAINS NO IMAGES")
    return run, len(seen)


def copy_layer(source, path, name):
    if source.isModified():
        raise ValueError(f"SAVE THE CURRENT EDITS TO {source.name()} BEFORE IMPORTING")
    if source.subsetString():
        source = source.clone()
        if not source.setSubsetString(""):
            raise ValueError("COULD NOT READ ALL TREES BEHIND THE LAYER FILTER")
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName, options.layerName = "GPKG", name
    result = QgsVectorFileWriter.writeAsVectorFormatV3(
        source, str(path), QgsProject.instance().transformContext(), options)
    if result[0] != QgsVectorFileWriter.WriterError.NoError:
        raise RuntimeError(f"COULD NOT COPY {source.name()} TO THE REVIEW PACKAGE. {result[1]}")


def write_records(layer, vectors, index, run):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for target in (layer, vectors):
        if not target.startEditing():
            raise RuntimeError(f"COULD NOT EDIT THE REVIEW COPY OF {target.name()}")
    ensure_pose_fields(layer)
    source = run.get("raster_source", "")
    lines = {}
    for line in vectors.getFeatures():
        tree_id = str(line["tree_id"])
        if tree_id in lines:
            raise ValueError(f"DUPLICATE FALL VECTORS FOR TREE {tree_id}")
        lines[tree_id] = line
    for record in index.records.values():
        new = record.fid is None
        if new:
            feature = QgsFeature(layer.fields())
            for name, v in {"tree_id": record.tree_id, "schema_version": SCHEMA_VERSION,
                            "source_name": Path(source).name, "source_uri": source,
                            "source_crs": layer.crs().authid(), "created_at": now}.items():
                feature[name] = v
            feature.setGeometry(record.pose.geometry())
            if not layer.addFeature(feature):
                raise RuntimeError("COULD NOT ADD THE REVIEWED TREE")
            fid = feature.id()
        else:
            fid = record.fid
        if new or record.changed:
            pose = record.pose
            metrics = measure(*pose.points, layer.crs(), explicit_box=pose.box is not None)
            update_kite_geometry(layer, fid, pose.points, metrics, pose=pose)
        if record.updates:
            fields = {**record.updates, "updated_at": now}
            if not layer.changeAttributeValues(fid, {layer.fields().indexOf(k): v for k, v in fields.items()}):
                raise RuntimeError("COULD NOT SAVE THE REVIEWED DAMAGE ATTRIBUTES")
        if record.linked:
            payload = json.dumps(record.history, separators=(",", ":"), sort_keys=True)
            if not layer.changeAttributeValue(fid, layer.fields().indexOf(LINK_FIELD), payload):
                raise RuntimeError("COULD NOT SAVE THE REVIEWED IMAGE ASSOCIATION")
        base, tip = record.pose.points[:2]
        existing = lines.get(record.tree_id)
        if base is None or tip is None or base == tip:
            if existing is not None and not vectors.deleteFeature(existing.id()):
                raise RuntimeError("COULD NOT REMOVE THE FALL VECTOR WITH A MISSING AXIS")
        elif existing is None:
            line = create_fall_vector_feature(vectors, layer.getFeature(fid), record.pose.points)
            if not vectors.addFeature(line):
                raise RuntimeError("COULD NOT CREATE THE REVIEWED FALL VECTOR")
        elif (record.changed or record.updates
              or [QgsPointXY(p) for p in existing.geometry().vertices()] != [base, tip]):
            upsert_fall_vector(vectors, layer.getFeature(fid), record.pose.points)
    for target in (layer, vectors):
        if not target.commitChanges():
            raise RuntimeError(f"COULD NOT SAVE {target.name()}. {' '.join(target.commitErrors())}")


def stage_review(source, vector_source, manifest, review, stage):
    path = stage / "reviewed.gpkg"
    copy_layer(source, path, DEFAULT_LAYER_NAME)
    layer = QgsVectorLayer(f"{path}|layername={DEFAULT_LAYER_NAME}", DEFAULT_LAYER_NAME, "ogr")
    index = ReviewIndex(layer)
    run, images = read_reviews(index, manifest, review, layer)
    vector_path = fall_vector_path(path)
    if vector_source is not None:
        if not is_fall_vector(vector_source) or vector_source.crs() != source.crs():
            raise ValueError("THE COMPANION FALL-VECTOR LAYER HAS AN INCOMPATIBLE SCHEMA OR CRS")
        copy_layer(vector_source, vector_path, DEFAULT_VECTOR_NAME)
    vectors = open_fall_vectors(vector_path, source.crs())
    if vector_source is None:
        missing = [layer.fields().field(k) for k in DAMAGE_FIELDS if vectors.fields().indexOf(k) < 0]
        if missing and not vectors.dataProvider().addAttributes(missing):
            raise RuntimeError("COULD NOT COPY THE DAMAGE FIELDS TO THE FALL-VECTOR LAYER")
        vectors.updateFields()
    write_records(layer, vectors, index, run)
    return {"images": images, "added": sum(r.fid is None for r in index.records.values()),
            "corrected": sum(r.fid is not None and bool(r.changed or r.updates) for r in index.records.values()),
            "total": len(index.records), "ambiguous": index.ambiguous}


def import_review(source, manifest, review, output_parent, *, vector_source=None):
    """publish a complete new editable pair after all reviewed images have been reconciled."""
    if not is_kite(source):
        raise ValueError("CHOOSE AN EDITABLE TREEANGLE KITE LAYER")
    if vector_source is None and source.providerType() == "ogr":
        old_path = fall_vector_path(source)
        if old_path.is_file():
            for candidate in QgsProject.instance().mapLayers().values():
                if is_fall_vector(candidate) and Path(candidate.source().split("|")[0]).resolve() == old_path:
                    vector_source = candidate
                    break
            else:
                vector_source = QgsVectorLayer(f"{old_path}|layername={DEFAULT_VECTOR_NAME}", DEFAULT_VECTOR_NAME, "ogr")
    parent = Path(output_parent).expanduser()
    parent.mkdir(parents=True, exist_ok=True)
    date = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = parent / f"review_{date}_{uuid4().hex[:8]}"
    with TemporaryDirectory(prefix=".treeangle-review-", dir=parent) as temp:
        stage = Path(temp) / "review"
        stage.mkdir()
        result = stage_review(source, vector_source, manifest, review, stage)
        stage.rename(target)
    return dict(result, kites=target / "reviewed.gpkg",
                vectors=fall_vector_path(target / "reviewed.gpkg"))
