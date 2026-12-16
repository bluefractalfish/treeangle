from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
import csv 
import json
import math
import re
import shutil
import math

import numpy as np 
from osgeo import gdal 

from qgis.PyQt.QtCore import Qt, QObject, QPointF, QMetaType, QTimer, pyqtSignal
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
    QgsField, QgsGeometry, QgsPointXY, QgsSpatialIndex, QgsVectorFileWriter, )

from .geometry import Kite, Point
from .jobs import ExportJob 
from .splits import SPLIT_NAMES, SplitRule, split_rules_from_settings

@dataclass(frozen=True)
class ExportOptions: 
    """ settings for one run """ 
    raster_id: str = ""
    kite_layer_ids: tuple[str, ...] = ()
    output_parent: str | None = None 
    limit: int | None = None
    selected: bool = False
    include_tree_crops: bool = True 
    tag_fields: tuple[str,...] = ("exposure", 
                                  "confidence",
                                  "damage_class_name",
                                  "ground_type")
    padding_fraction: float = 0.15
    min_padding_pixels: int = 16
    crop_mode: str = "bbox"  # bbox, square, fixed
    fixed_size: int = 512
    max_crop_pixels: int = 16_000_000
    rgb_bands: tuple[int, int, int] = (1,2,3) 
    stretch: str = "percentile"
    png_max_size: int = 0 # 0 = native size, else downsampled only 
    canonicalize_sides: bool = True
    write_review: bool = True

    # other options - noncentered trees, empty patches 
    sample_area_layer_id: str = "" 
    area_sample_count: int = 0 
    offsets_per_tree: int = 0 
    offset_min_px: int = 64
    offset_max_px: int = 496
    allow_partial_trees: bool = True

    sample_seed: int = 37
    sample_max_attempts: int = 500

    single_band: int | None = None
    split_percentages: tuple[float, float, float] | None = None
    export_rotations: bool = False
    separate_bands: bool = False
    webdataset: bool = False
    shard_size_mib: int = 512
    fixed_height: int | None = None
    split_rules: dict[str, SplitRule] = field(default_factory=dict)
    run_name: str = ""
    edge_min_width_px: float = 0
    edge_min_height_px: float = 0

    def __post_init__(self):
        object.__setattr__(self, "split_rules", split_rules_from_settings(self.split_rules))

    @property
    def fixed_dimensions(self):
        return self.fixed_size, self.fixed_size if self.fixed_height is None else self.fixed_height

    @property
    def png_bands(self):
        return self.rgb_bands if self.single_band is None else (self.single_band,)

    def validate(self):
        """ validate exportOptions and check for logical consistency """
        if not self.raster_id or not self.kite_layer_ids or not self.output_parent:
            raise ValueError(" choose a raster, kite layer, and output folder")
        if not isinstance(self.run_name, str):
            raise ValueError("RUN FOLDER NAME MUST BE TEXT")
        if self.run_name:
            if (self.run_name in (".", "..") or self.run_name != self.run_name.strip()
                    or "/" in self.run_name or "\\" in self.run_name or PureWindowsPath(self.run_name).drive
                    or any(ord(char) < 32 for char in self.run_name)):
                raise ValueError("ENTER ONE RUN FOLDER NAME WITHOUT A PATH")
            directory = Path(self.output_parent).expanduser() / self.run_name
            if directory.exists() or directory.is_symlink():
                raise ValueError(f"RUN FOLDER ALREADY EXISTS: {directory}")
        for cutoff in (self.edge_min_width_px, self.edge_min_height_px):
            if type(cutoff) not in (int, float) or not math.isfinite(cutoff) or cutoff < 0:
                raise ValueError("EDGE BOX LIMITS MUST BE FINITE AND NONNEGATIVE")
        if self.crop_mode not in {"bbox", "square", "fixed"}:
            raise ValueError("choose a bounding-box, square, or fixed-size crop")
        if self.stretch not in {"percentile", "byte"}:
            raise ValueError("unknown PNG contrast settings")
        if not math.isfinite(self.padding_fraction) or self.padding_fraction < 0:
            raise ValueError("paddding must be finite and nonnegative")
        for name in ("min_padding_pixels", "fixed_size", "max_crop_pixels", "png_max_size", 
                     "area_sample_count", "offsets_per_tree", "offset_min_px", "offset_max_px", 
                     "sample_max_attempts"):
            value = getattr(self, name)
            # Zero means "use the native crop dimensions" for PNG output.
            minimum = 1 if name in {"fixed_size", "max_crop_pixels", "sample_max_attempts"} else 0 
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValueError(f"{name} must be an integer >= {minimum}")
        if self.limit is not None and (isinstance(self.limit, bool) or
                                      not isinstance(self.limit, int) or self.limit < 1):
            raise ValueError("limit must be a positive integer or None")
        if len(self.rgb_bands) != 3 or any(type(n) is not int or n < 1 for n in self.rgb_bands):
            raise ValueError("CHOOSE THREE RGB BAND NUMBERS STARTING AT 1")
        if self.single_band is not None and (type(self.single_band) is not int or self.single_band < 1):
            raise ValueError("CHOOSE A SINGLE BAND NUMBER STARTING AT 1")
        if self.separate_bands and self.single_band is not None:
            raise ValueError("CHOOSE EITHER ONE SOURCE BAND OR ALL SOURCE BANDS")
        if type(self.shard_size_mib) is not int or self.shard_size_mib < 1:
            raise ValueError("SHARD SIZE MUST BE A POSITIVE WHOLE NUMBER OF MIB")
        if self.split_percentages is not None:
            percentages = self.split_percentages
            if (len(percentages) != 3
                    or any(type(p) not in (int, float) or not 0 <= p <= 100 for p in percentages)
                    or not math.isclose(sum(percentages), 100, rel_tol=0, abs_tol=1e-8)):
                raise ValueError("TRAIN, VALIDATION AND TEST PERCENTAGES MUST TOTAL 100%")
            for name, pct in zip(SPLIT_NAMES, percentages):
                if pct:
                    try:
                        self.split_rules[name].validate()
                    except ValueError as error:
                        raise ValueError(f"{name.upper()}: {error}") from error
        if self.fixed_height is not None and (type(self.fixed_height) is not int or self.fixed_height < 1):
            raise ValueError("FIXED CROP HEIGHT MUST BE A POSITIVE INTEGER")
        if self.crop_mode == "fixed" and math.prod(self.fixed_dimensions) > self.max_crop_pixels:
            raise ValueError("FIXED DIMENSIONS EXCEED THE MAXIMUM CROP AREA")


def export_training_pairs(iface, options):
    options.validate()
    previous = getattr(iface, "_treeangle_patch_export", None)
    if previous is not None and not previous.done:
        raise RuntimeError("an export is already exporting")
    job = ExportJob(iface, options)
    iface._treeangle_patch_export = job
    job.progress.show()
    QTimer.singleShot(0, job.prepare)
    return job


