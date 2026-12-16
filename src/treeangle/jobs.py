from dataclasses import asdict
from datetime import datetime, timezone
from os.path import relpath
from pathlib import Path
import random
from tempfile import TemporaryDirectory

from osgeo import gdal
from qgis.PyQt.QtCore import Qt, QObject, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QTransform
from qgis.PyQt.QtWidgets import QProgressDialog
from qgis.core import QgsProject

from .collector import (
        CROWN_RULE, open_raster, collect_trees, display_ranges, write_json, make_sample, write_tiff,
        make_png, coco_annotation, write_png, write_split_groups, write_vectors, 
        draw_review, new_coco, collect_null_areas, make_null_sample, sample_tags,
        rotated_sample, write_rotated_tiff, write_band_stack, kites_in_crop, whole_target_in_frame
        )
from .shards import ShardWriter
from .damage_classes import DAMAGE_FIELDS
from .splits import SPLIT_NAMES, assign_geographic_splits, rotation_angles


def split_folder(split):
    return "validate" if split == "validation" else (split or "")


class ExportJob(QObject):
    finished = pyqtSignal(object)

    def __init__(self, iface, options):
        super().__init__(iface.mainWindow())
        self.iface, self.options = iface, options
        self.done = self.cancelled = False
        self.source = self.output_dir = None
        self.export_id = datetime.now(timezone.utc).strftime("run_%y%m%d_%H%M%S_%f")
        self.position = 0
        self.used_windows = set()
        self.rng = random.Random(options.sample_seed)
        self.split_export = options.split_percentages is not None
        self.planning = self.split_export
        self.planned = []
        self.active_rules = {name: options.split_rules[name] for name, pct in
                             zip(SPLIT_NAMES, options.split_percentages or ()) if pct}
        filtered = any(r.limits_size or r.min_keypoints or r.target_min_keypoints
                       for r in self.active_rules.values())
        self.eligibility = {} if filtered else None
        self.filtered_crops = []
        self.cocos = {split: new_coco() for split in (SPLIT_NAMES if self.split_export else (None,))}
        self.shard_writers = {}
        self.file_streams = ("png", "tif", "review") if options.write_review else ("png", "tif")
        self.samples, self.errors, self.used = [], [], set()
        self.image_count = 0
        self.annotation_count = 0
        self.progress = QProgressDialog("PREPARING KITES", "CANCEL", 0, 0, iface.mainWindow())
        self.progress.setWindowModality(Qt.WindowModality.NonModal)
        self.progress.setAutoClose(False)
        self.progress.setAutoReset(False)
        self.progress.setMinimumDuration(0)
        self.progress.canceled.connect(self.cancel)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.step)

    def prepare(self):
        if self.done:
            return
        try:
            project = QgsProject.instance()
            raster = project.mapLayer(self.options.raster_id)
            self.source, self.crs, self.transform = open_raster(raster)
            self.trees, self.targets, self.index = collect_trees(
                    project, self.options, self.crs
                    )
            if not self.options.include_tree_crops:
                self.targets=[]
            # all centered crops processed before offsets 
            self.requests = [(number, "centered", None) for number in self.targets]
            for number in self.targets:
                for _ in range(self.options.offsets_per_tree):
                    self.requests.append((number, "offset", None))
            self.areas=[]
            if self.options.area_sample_count>0:
                self.areas=collect_null_areas(project, 
                                              self.options, 
                                              self.crs,
                                              self.transform, 
                                              self.source 
                                              )
                if not self.areas:
                    raise ValueError("nothing requested")

                self.requests.extend(
                        (None, "null", None)
                        for _ in range(self.options.area_sample_count)
                        )

            if not self.requests:
                raise ValueError("nothing requested")

            self.ranges = display_ranges(self.source, self.options)

            # run name declaration 
            directory = Path(self.options.output_parent).expanduser() / (self.options.run_name or self.export_id)
            directory.mkdir(parents=True, exist_ok=False)
            self.output_dir = directory
            (self.output_dir / "INCOMPLETE.txt").write_text(
                    "wait for the export to finish before uploading\n"
                    )
            (directory / "_pending").mkdir()
            for split in self.cocos:
                folder = split_folder(split)
                for stream in self.file_streams:
                    (directory / stream / folder).mkdir(parents=True)
                if self.options.webdataset:
                    shard_dir = directory / "shard" / folder
                    shard_dir.mkdir(parents=True)
                    self.shard_writers[split] = ShardWriter(shard_dir, self.options.shard_size_mib * 1024**2)
            self.run = {"export_id": self.export_id, "options": asdict(self.options),
                        "crown_rule": CROWN_RULE,
                        "raster_source": raster.source(),
                        "raster_crs_wkt": self.crs.toWkt(),
                        "source_geotransform": self.transform,
                        "png_bands": self.options.png_bands,
                        "band_ranges": self.ranges,
                        "keypoint_roles": ["base", "tip", "left", "right"],
                        "pixel_convention": "continuous pixel edges, origin at top left",
                        "assumption": "in-frame landmarks keep their visible (2) or obscured (1) status. "
                        "unplaced and out-of-frame landmarks are missing (0)."
                        }
            if self.options.single_band is None:
                self.run["rgb_ranges"] = self.ranges
            if self.options.separate_bands:
                self.run["source_bands"] = {
                    f"tb{n:02d}": {"number": n, "description": self.source.GetRasterBand(n).GetDescription(),
                                   "data_type": gdal.GetDataTypeName(self.source.GetRasterBand(n).DataType),
                                   "png_range": display_ranges(self.source, self.options, bands=(n,))[0]}
                    for n in range(1, self.source.RasterCount + 1)}
            if self.split_export:
                self.run["split_percentages"] = dict(zip(SPLIT_NAMES, self.options.split_percentages))
            write_json(self.output_dir / "run.json", self.run)
            self.progress.setRange(0, len(self.requests))
            self.timer.start(0)
        except Exception as error:
            self.errors.append({"stage": "preparing to fly", "error": str(error)})
            self.finish()


    def sample_request(self, number, kind):
        target = self.areas if kind == "null" else self.trees[number]
        sampler = make_null_sample if kind == "null" else make_sample
        return sampler(
                target,
                self.trees,
                self.index,
                self.source,
                self.transform,
                self.options, 
                used_windows = self.used_windows, 
                rng=self.rng, 
                **({} if kind == "null" else {"kind": kind, "preview_clipped": self.eligibility is not None})
                )

    def stage_rasters(self, directory, variants):
        original = variants[0]
        separate = self.options.separate_bands
        numbers = range(1, self.source.RasterCount + 1) if separate else (self.options.single_band,)
        for number in numbers:
            suffix = f".tb{number:02d}.tif" if separate else ".tif"
            path = directory / (original["sample_id"] + suffix)
            crop = write_tiff(self.source, path, original, number)
            try:
                for variant in variants[1:]:
                    write_rotated_tiff(crop, directory / (variant["sample_id"] + suffix), variant)
            finally:
                crop = None
        if separate:
            for variant in variants:
                write_band_stack(directory, variant["sample_id"], self.source)
        return directory / (original["sample_id"] + (".vrt" if separate else ".tif"))

    def write_tile_labels(self, staging, sample, native_name, preview, preview_annotations):
        size = sample["tif_size"]
        annotations = []
        for link in sample["annotations"]:
            ann, _ = coco_annotation(link["native_label"], sample["image_id"], link["annotation_id"],
                                     size, size)
            ann.update({k: link[k] for k in ("tree_id", "is_target", "truncated", "attributes",
                                              "native_label", "coco_order_as_original_p_indices")})
            annotations.append(ann)
        data = {k: sample[k] for k in ("sample_id", "sample_kind", "target_tree_id", "split", "split_group",
                                        "region_id", "region_attributes", "window", "rotation_clockwise", "omitted_edge_tree_ids", "context_tree_ids",
                                        "geotransform", "corners") if k in sample}
        data.update(images=[dict(preview, file_name=native_name, width=size[0], height=size[1])],
                    annotations=annotations, categories=self.cocos[sample.get("split")]["categories"],
                    crs_wkt=self.run["raster_crs_wkt"])
        if "bands" in sample:
            data["bands"] = {tag: Path(file).name for tag, file in sample["bands"].items()}
        label = Path(sample["labels"])
        data["preview"] = {"image": dict(preview), "annotations": preview_annotations}
        if self.options.webdataset:
            if "band_pngs" in sample:
                data["band_pngs"] = {tag: Path(file).name for tag, file in sample["band_pngs"].items()}
            write_json(staging / label.name, data)
        data["preview"]["image"]["file_name"] = Path(relpath(sample["png"], label.parent)).as_posix()
        if "band_pngs" in sample:
            data["band_pngs"] = {tag: Path(relpath(file, label.parent)).as_posix()
                                 for tag, file in sample["band_pngs"].items()}
        write_json(staging / "tif" / label.name, data)

    def stage_png(self, staging, sample, image, coverage, image_id, first_annotation_id):
        annotations, links = [], []
        size = [image.width(), image.height()]
        for number, label in sample.pop("nearby"):
            annotation_id = first_annotation_id + len(annotations)
            ann, order = coco_annotation(label, image_id, annotation_id, sample["tif_size"],
                                         size)
            ann["tree_id"] = label["tree_id"]
            attrs = self.trees[number].attributes
            ann["attributes"] = {name: attrs[name] for name in DAMAGE_FIELDS if attrs.get(name) is not None}
            annotations.append(ann)
            links.append({"annotation_id": annotation_id, "tree_id": self.trees[number].tree_id,
                          "attributes": self.trees[number].attributes, "is_target": label["is_target"],
                          "truncated": label["truncated"], "coco_order_as_original_p_indices": order,
                          "native_label": label})

        key = sample["sample_id"]
        name = key + ".png"
        png = staging / "png" / name
        write_png(image, png)
        if not self.options.separate_bands and png.stat().st_size > 20_000_000:
            raise ValueError("PNG EXCEEDS 20 MB. CHOOSE A SMALLER MAXIMUM PNG EDGE")

        folder = split_folder(sample.get("split"))
        png_dir, native_dir, review_dir = (Path(stream) / folder for stream in ("png", "tif", "review"))
        sample.update(image_id=image_id, png=(png_dir / name).as_posix(),
                      png_size=size, valid_pixel_fraction=coverage, annotations=links)
        if self.options.single_band is None:
            sample["valid_rgb_fraction"] = coverage
        record = {"id": image_id, "file_name": name, "width": size[0], "height": size[1]}
        if self.options.separate_bands:
            native_name = key + ".vrt"
            sample["stack"] = (native_dir / native_name).as_posix()
            sample["bands"] = {tag: (native_dir / f"{key}.{tag}.tif").as_posix() for tag in self.run["source_bands"]}
            sample["band_pngs"] = {tag: (png_dir / f"{key}.{tag}.png").as_posix() for tag in sample["bands"]}
            if self.options.write_review:
                sample["reviews"] = {tag: (review_dir / f"{key}.{tag}.png").as_posix() for tag in sample["bands"]}
        else:
            native_name = key + ".tif"
            sample["tif"] = (native_dir / native_name).as_posix()
            if self.options.write_review:
                write_png(draw_review(image, annotations), staging / "review" / name)
                sample["review"] = (review_dir / name).as_posix()
        sample["labels"] = (native_dir / (key + ".json")).as_posix()
        self.write_tile_labels(staging, sample, native_name, record, annotations)
        return sample, record, annotations

    def stage_band_pngs(self, staging, crop, records):
        for tag, band in self.run["source_bands"].items():
            image, _ = make_png(crop, self.options, [band["png_range"]], bands=(band["number"],))
            for sample, _, annotations in records:
                degrees = sample["rotation_clockwise"]
                view = image.transformed(QTransform().rotate(degrees)) if degrees else image
                name = Path(sample["band_pngs"][tag]).name
                write_png(view, staging / "png" / name)
                if self.options.write_review:
                    write_png(draw_review(view, annotations), staging / "review" / name)

    def write_shard(self, staging, split, records, files):
        members = {sample["sample_id"]: [] for sample, _, _ in records}
        for stream, path in files:
            name = path.name
            key, _, component = name.partition(".")
            if stream == "review":
                name = path.stem + ".review.png"
            elif component == "json":
                # references inside the tar use flat member names
                path = staging / name
            members[key].append((name, path))
        entries = (item for group in members.values() for item in group)
        shard = self.shard_writers[split].write_family(entries, staging).relative_to(self.output_dir)
        for sample, _, _ in records:
            sample["shard"] = shard.as_posix()
            sample["shard_members"] = [name for name, _ in members[sample["sample_id"]]]

    def publish_family(self, staging, split, records):
        folder = split_folder(split)
        files = []
        try:
            for stream in self.file_streams:
                directory = self.output_dir / stream / folder
                for path in sorted((staging / stream).iterdir()):
                    destination = directory / path.name
                    path.replace(destination)
                    files.append((stream, destination))
            if self.options.webdataset:
                self.write_shard(staging, split, records, files)
        except Exception:
            for _, path in files:
                path.unlink(missing_ok=True)
            raise

    def add_coco_images(self, coco, sample, preview, annotations):
        views = [(None, sample["png"]), *sample.get("band_pngs", {}).items()]
        for index, (tag, file) in enumerate(views):
            image_id = preview["id"] + index
            meta = {"sample_id": sample["sample_id"]}
            if tag:
                meta["band"] = tag
            coco["images"].append(dict(preview, id=image_id, file_name=Path(file).name, treeangle=meta))
            coco["annotations"].extend(dict(ann, image_id=image_id, id=ann["id"] + index * len(annotations))
                                       for ann in annotations)

    def write_sample(self, sample):
        split = sample.get("split")
        records = []
        image_id = self.image_count + 1
        annotation_id = self.annotation_count + 1
        with TemporaryDirectory(dir=self.output_dir / "_pending") as temporary:
            staging = Path(temporary)
            for stream in self.file_streams:
                (staging / stream).mkdir()
            choice = self.active_rules[split].rotations if split else ("all" if self.options.export_rotations else "none")
            angles = rotation_angles(choice, self.options.sample_seed, sample["sample_id"])
            variants = [rotated_sample(sample, degrees) for degrees in angles]
            original = self.stage_rasters(staging / "tif", variants)
            crop = gdal.OpenEx(str(original), gdal.OF_RASTER | gdal.OF_READONLY)
            if crop is None:
                raise OSError(f"COULD NOT OPEN EXPORTED TILE {original.name}")
            try:
                image, coverage = make_png(crop, self.options, self.ranges)
                for degrees, variant in zip(angles, variants):
                    view = image.transformed(QTransform().rotate(degrees)) if degrees else image
                    record = self.stage_png(staging, variant, view, coverage, image_id, annotation_id)
                    records.append(record)
                    views = 1 + len(variant.get("band_pngs", {}))
                    image_id += views
                    annotation_id += views * len(record[2])
                if self.options.separate_bands:
                    self.stage_band_pngs(staging, crop, records)
            finally:
                crop = None

            self.publish_family(staging, split, records)

        coco = self.cocos[split]
        for variant, record, annotations in records:
            self.samples.append(variant)
            self.add_coco_images(coco, variant, record, annotations)
        self.image_count = image_id - 1
        self.annotation_count = annotation_id - 1
        self.used.update(number for number, _ in sample["nearby"])

    def export_one(self, number, kind="centered", sample=None):
        if sample is None:
            sample = self.sample_request(number, kind)
        if sample is None:
            return
        if self.eligibility is not None:
            kites = kites_in_crop(sample, self.trees, self.options.png_max_size)
            eligible = [name for name, rule in self.active_rules.items() if rule.accepts(kites)]
            if not eligible:
                self.record_filtered(sample, eligible, "no eligible split")
                return
            if kind == "centered" and not whole_target_in_frame(sample["nearby"]):
                self.record_filtered(sample, eligible, "centered target missing or clipped")
                return
            self.eligibility[sample["sample_id"]] = eligible
        if self.planning:
            self.planned.append((number, kind, sample))
        else:
            self.write_sample(sample)
        self.used_windows.add(tuple(sample["window"]))

    def record_filtered(self, sample, eligible, reason):
        self.filtered_crops.append({
            "sample_id": sample["sample_id"], "target_tree_id": sample["target_tree_id"],
            "eligible_splits": eligible, "reason": reason,
        })

    def finish_planning(self):
        assign_geographic_splits([sample for _, _, sample in self.planned],
                                 self.options.split_percentages, self.export_id, eligibility=self.eligibility)
        self.requests = []
        for request in self.planned:
            sample = request[2]
            if "split" in sample:
                self.requests.append(request)
            else:
                self.record_filtered(sample, self.eligibility[sample["sample_id"]], "geographic group assigned elsewhere")
        self.planned.clear()
        self.eligibility = None
        self.planning = False
        self.position = 0
        self.progress.setRange(0, len(self.requests))

    def step(self):
        if self.done:
            return
        if self.cancelled:
            self.finish()
            return
        if self.position == len(self.requests) and self.planning:
            try:
                self.finish_planning()
            except Exception as error:
                self.errors.append({"stage": "geographic splits", "error": str(error)})
                self.finish()
                return
        if self.position == len(self.requests):
            self.finish()
            return
        number, kind, sample = self.requests[self.position]
        target_id = "null" if kind == "null" else self.trees[number].tree_id
        phase = "PLANNING SPLITS" if self.planning else "WRITING CROPS"
        self.progress.setLabelText(
                f"{phase}  {self.position + 1}/{len(self.requests)}  {target_id}"
                )
        try:
            self.export_one(number, kind, sample)
        except OSError as error:
            self.errors.append({"tree_id": target_id, "error": str(error)})
            self.cancelled = True  # stop repeated writes after a filesystem failure
        except Exception as error:
            self.errors.append({"tree_id": target_id, "error": str(error)})
            if kind == "null" and sample is None:
                self.requests = self.requests[:self.position + 1]
        if sample is not None:
            self.requests[self.position] = None
        self.position += 1
        self.progress.setValue(self.position)
        if not self.planning and self.position % 50 == 0:
            try:
                self.save_labels()
            except OSError as error:
                self.errors.append({"stage": "checkpoint", "error": str(error)})
                self.cancelled = True
        self.timer.start(0)

    def save_labels(self):
        samples = {sample["sample_id"]: sample for sample in self.samples}
        for split, coco in self.cocos.items():
            for image in coco["images"]:
                meta = image["treeangle"]
                sample = samples[meta["sample_id"]]
                if "split_group" in sample and "split_group" not in meta:
                    meta.update(split_group=sample["split_group"],
                                tags=sample_tags(sample, self.options.tag_fields, self.export_id))
                    if split:
                        meta["split"] = split
                    if split or self.options.export_rotations:
                        meta["rotation_clockwise"] = sample["rotation_clockwise"]
            directory = self.output_dir / "png" / split_folder(split)
            write_json(directory / "_annotations.coco.json", coco)
        manifest = {
            "cancelled": self.cancelled, "exported": len(self.samples), "png_images": self.image_count,
            "errors": self.errors, "samples": self.samples}
        if self.split_export:
            manifest["split_counts"] = self.split_counts()
            manifest["split_crop_counts"] = self.split_counts(originals_only=True)
            manifest["filtered_crops"] = self.filtered_crops
        write_json(self.output_dir / "manifest.json", manifest)

    def split_counts(self, originals_only=False):
        counts = dict.fromkeys((s for s in self.cocos if s), 0)
        for sample in self.samples:
            if "split" in sample and (not originals_only or not sample["rotation_clockwise"]):
                counts[sample["split"]] += 1
        return counts

    def cancel(self):
        if not self.done:
            self.cancelled = True
            self.timer.stop()
            self.finish()

    def finish(self):
        if self.done:
            return
        self.done = True
        self.timer.stop()
        finalized = False
        try:
            if self.output_dir is not None:
                write_split_groups(self.output_dir / "split_groups.csv", self.samples, self.split_export, self.export_id)
                if self.samples:
                    write_vectors(self.output_dir / "kites.gpkg", self.trees, self.used,
                                  self.samples, self.crs, self.transform)
                self.save_labels()
                (self.output_dir / "_pending").rmdir()
                marker = self.output_dir / "INCOMPLETE.txt"
                if self.cancelled or self.errors:
                    marker.write_text("EXPORT INCOMPLETE. SEE manifest.json FOR SAVED IMAGES AND ERRORS.\n")
                else:
                    marker.unlink(missing_ok=True)
                finalized = True
        except Exception as error:
            self.errors.append({"stage": "finish", "error": str(error)})
            if self.output_dir is not None:
                try:
                    self.save_labels()
                except Exception as manifest_error:
                    self.errors.append({"stage": "manifest", "error": str(manifest_error)})
        finally:
            self.source = None
            self.progress.close()
            self.progress.deleteLater()
            if getattr(self.iface, "_treeangle_patch_export", None) is self:
                self.iface._treeangle_patch_export = None
            result = {"output_dir": str(self.output_dir or ""), "exported": len(self.samples), "png_images": self.image_count,
                      "failed": len(self.errors), "cancelled": self.cancelled,
                      "finalized": finalized, "errors": self.errors, "split_counts": self.split_counts(),
                      "split_crop_counts": self.split_counts(originals_only=True), "filtered": len(self.filtered_crops)}
            for error in self.errors:
                print(f"TreeAngle export: {error}")
            self.finished.emit(result)
            self.deleteLater()

