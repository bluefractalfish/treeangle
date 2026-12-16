"""browse export windows directly from a loaded raster and its map annotations."""

from dataclasses import dataclass
from functools import partial

from osgeo import gdal
from qgis.PyQt import sip
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QImage, QKeySequence, QPainter, QPixmap
from qgis.PyQt.QtWidgets import (
    QCheckBox, QComboBox, QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel,
    QPushButton, QSpinBox, QVBoxLayout, QWidget,
)
from qgis.core import QgsApplication, QgsCoordinateTransform, QgsProject, QgsTask

from .collector import (
    coco_annotation, collect_trees, display_ranges, draw_review, make_png,
    make_sample, native_crop, open_raster, png_dimensions, png_from_arrays, polygon, read_band_arrays,
)
from .export import ExportOptions


@dataclass
class CropRequest:
    source_path: str
    options: ExportOptions
    bands: tuple
    sample: dict
    clipped: bool

    @property
    def range_key(self):
        return self.bands, self.options.stretch, self.options.separate_bands


def read_crop(task, request, ranges):
    # gdal handles belong to the thread that opens them
    if task.isCanceled():
        return None
    source = gdal.OpenEx(request.source_path, gdal.OF_RASTER | gdal.OF_READONLY)
    if source is None:
        raise OSError("COULD NOT OPEN THE SOURCE RASTER")
    bands = request.bands
    if ranges is None:
        ranges = display_ranges(source, request.options, bands=bands)
    if task.isCanceled():
        return None
    window = request.sample["window"]
    # a combined memory crop uses the first band's type; individual tiffs preserve their own
    combined_type = source.GetRasterBand(1).DataType
    simple_masks = (gdal.GMF_NODATA, gdal.GMF_ALL_VALID, gdal.GMF_PER_DATASET)
    separate_channels = request.options.separate_bands and len(bands) == 3 and any(
        band.DataType != combined_type or band.GetMaskFlags() not in simple_masks
        for band in map(source.GetRasterBand, bands))
    if separate_channels:
        size = png_dimensions(*window[2:], request.options.png_max_size)
        arrays, valid = [], None
        for number in bands:
            if task.isCanceled():
                return None
            crop = native_crop(source, window, number)
            (array,), mask = read_band_arrays(crop, (1,), size)
            arrays.append(array)
            valid = mask if valid is None else valid & mask
        image, coverage = png_from_arrays(arrays, valid, ranges)
    else:
        single = bands[0] if len(bands) == 1 else None
        crop = native_crop(source, window, single)
        image, coverage = make_png(crop, request.options, ranges, bands=(1,) if single else bands)
    return ranges, image, coverage


class CropImageView(QGraphicsView):
    def __init__(self, parent):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.item = self.scene().addPixmap(QPixmap())
        self.native = False
        self.setMinimumSize(260, 220)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.set_native(False)

    def set_native(self, native):
        self.native = native
        policy = Qt.ScrollBarPolicy.ScrollBarAsNeeded if native else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        self.setHorizontalScrollBarPolicy(policy)
        self.setVerticalScrollBarPolicy(policy)
        self.resetTransform()
        self.fit()
        self.centerOn(self.item)

    def fit(self):
        rect = self.item.boundingRect()
        if not self.native and not rect.isEmpty():
            self.fitInView(rect, Qt.AspectRatioMode.KeepAspectRatio)

    def show_image(self, image):
        self.item.setPixmap(QPixmap.fromImage(image))
        self.setSceneRect(self.item.boundingRect())
        self.fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()


class CropBrowser(QWidget):
    def __init__(self, iface, read_options, parent):
        super().__init__(parent)
        self.iface = iface
        self.read_options = read_options
        self.project = QgsProject.instance()
        self.source = self.raster_id = self.index_key = self.target_id = None
        self.targets = []
        self.ranges = {}
        self.wanted = self.task = None
        self.closed = False
        self.watched = set()
        self.sample = None
        self.image = QImage()
        self.annotations = []
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(150)
        self.timer.timeout.connect(self.refresh)

        layout = QVBoxLayout(self)
        nav = QHBoxLayout()
        self.previous = QPushButton("Previous tree", self)
        self.next = QPushButton("Next tree", self)
        self.previous.setShortcut(QKeySequence("Alt+Left"))
        self.next.setShortcut(QKeySequence("Alt+Right"))
        self.previous.setToolTip("Previous tree (Alt+Left)")
        self.next.setToolTip("Next tree (Alt+Right)")
        self.previous.clicked.connect(lambda: self.step(-1))
        self.next.clicked.connect(lambda: self.step(1))
        self.position = QSpinBox(self)
        self.position.setKeyboardTracking(False)
        self.position.setAccessibleName("Tree number")
        self.position.valueChanged.connect(self.refresh)
        for widget in (self.previous, self.position, self.next):
            nav.addWidget(widget)
        layout.addLayout(nav)

        self.name = QLabel(self)
        self.name.setTextFormat(Qt.TextFormat.PlainText)
        self.name.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.name)
        self.view = CropImageView(self)
        layout.addWidget(self.view, 1)
        views = QHBoxLayout()
        self.band = QComboBox(self)
        self.band.setAccessibleName("Band to preview")
        self.band.currentIndexChanged.connect(self.schedule)
        views.addWidget(self.band)
        self.overlay = QCheckBox("Annotations", self)
        self.overlay.setChecked(True)
        self.overlay.toggled.connect(self.show_overlay)
        views.addWidget(self.overlay)
        native = QCheckBox("100% zoom", self)
        native.toggled.connect(self.view.set_native)
        views.addWidget(native)
        layout.addLayout(views)
        self.details = QLabel(self)
        self.details.setWordWrap(True)
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.details)
        actions = QHBoxLayout()
        reload = QPushButton("Refresh trees", self)
        reload.clicked.connect(self.refresh_trees)
        actions.addWidget(reload)
        self.locate = QPushButton("Show crop on map", self)
        self.locate.clicked.connect(self.show_on_map)
        actions.addWidget(self.locate)
        layout.addLayout(actions)
        self.set_navigation(0, 0)
        self.locate.setEnabled(False)
        self.project.layersRemoved.connect(self.refresh_trees)
        parent.finished.connect(self.dispose)

    def dispose(self, *_):
        self.closed = True
        self.timer.stop()
        self.watch_layers(())
        self.project.layersRemoved.disconnect(self.refresh_trees)
        self.wanted = self.source = self.read_options = None
        if self.task is not None:
            self.task.cancel()
            self.task = None

    def schedule(self, *_):
        if not self.closed:
            self.timer.start()

    def refresh_trees(self, *_):
        self.index_key = None
        self.schedule()

    def selection_changed(self, *_):
        if self.index_key is not None and self.index_key[-1]:
            self.refresh_trees()

    def watch_layers(self, layer_ids):
        chosen = set(layer_ids)
        for layer_id in chosen ^ self.watched:
            layer = self.project.mapLayer(layer_id)
            if layer is None:
                continue
            for signal, slot in ((layer.layerModified, self.refresh_trees),
                                 (layer.editingStopped, self.refresh_trees),
                                 (layer.subsetStringChanged, self.refresh_trees),
                                 (layer.selectionChanged, self.selection_changed)):
                if layer_id in chosen:
                    signal.connect(slot)
                else:
                    signal.disconnect(slot)
        self.watched = chosen

    def set_navigation(self, count, number):
        self.position.blockSignals(True)
        self.position.setRange(1 if count else 0, count)
        self.position.setValue(number)
        self.position.setSuffix(f" / {count}")
        self.position.blockSignals(False)
        self.position.setEnabled(count > 1)
        self.previous.setEnabled(count > 1)
        self.next.setEnabled(count > 1)

    def step(self, offset):
        count = len(self.targets)
        if count:
            self.position.setValue((self.position.value() - 1 + offset) % count + 1)

    def prepare(self, options):
        if options.raster_id != self.raster_id or self.source is None:
            self.source = None
            self.ranges.clear()
            self.index_key = None
            self.source, self.crs, self.transform = open_raster(self.project.mapLayer(options.raster_id))
            self.raster_id = options.raster_id
        key = (options.raster_id, options.kite_layer_ids, options.selected)
        if self.index_key != key:
            self.watch_layers(options.kite_layer_ids)
            self.trees, self.targets, self.index = collect_trees(self.project, options, self.crs, allow_edits=True)
            number = next((i for i, n in enumerate(self.targets, 1)
                           if self.trees[n].tree_id == self.target_id), 1)
            self.set_navigation(len(self.targets), number)
            self.index_key = key

    def preview_bands(self, options):
        self.band.setVisible(options.separate_bands)
        if options.separate_bands:
            if self.band.count() != self.source.RasterCount + 1:
                self.band.blockSignals(True)
                self.band.clear()
                self.band.addItem("RGB composite", None)
                for n in range(1, self.source.RasterCount + 1):
                    self.band.addItem(f"tb{n:02d}", n)
                self.band.blockSignals(False)
            n = self.band.currentData()
            if n is not None:
                return (n,)
        return options.png_bands

    def refresh(self, *_):
        if self.closed:
            return
        self.timer.stop()
        try:
            options = self.read_options()
            self.prepare(options)
        except Exception as error:
            self.index_key = None
            self.targets = []
            self.set_navigation(0, 0)
            self.name.clear()
            self.clear_image(str(error))
            return
        if not self.targets:
            self.name.clear()
            self.clear_image("NO TARGET TREES. CHECK THE KITE LAYERS AND THE SELECTED TREES FILTER.")
            return

        tree = self.trees[self.targets[self.position.value() - 1]]
        self.target_id = tree.tree_id
        self.name.setText(tree.tree_id)
        try:
            sample = make_sample(tree, self.trees, self.index, self.source, self.transform, options,
                                 used_windows=(), rng=None, preview_clipped=True)
            if sample is None:
                raise ValueError("THE CROP DIMENSIONS EXCEED THE RASTER. REDUCE THE WIDTH OR HEIGHT.")
            target = next((label for _, label in sample["nearby"] if label["is_target"]), None)
            if target is None:
                raise ValueError("THIS TREE IS OUTSIDE THE CHOSEN RASTER.")
            width, height = sample["window"][2:]
            if width * height > options.max_crop_pixels:
                raise ValueError("THE WINDOW EXCEEDS THE MAXIMUM CROP AREA.")
            bands = self.preview_bands(options)
            request = CropRequest(self.source.GetDescription(), options, bands, sample, target["truncated"])
            needs_range = options.stretch == "percentile" and request.range_key not in self.ranges
            self.clear_image("Calculating contrast for these bands…" if needs_range else "Reading crop…")
            self.wanted = request
            if self.task is None:
                self.start_read(self.wanted)
        except Exception as error:
            self.clear_image(str(error))

    def start_read(self, request):
        self.task = QgsTask.fromFunction(
            "Read TreeAngle crop", read_crop, request=request, ranges=self.ranges.get(request.range_key),
            on_finished=partial(self.read_finished, request))
        QgsApplication.taskManager().addTask(self.task)

    def read_finished(self, request, error, result=None):
        if sip.isdeleted(self) or self.closed:
            return
        self.task = None
        if result is not None and request.options.raster_id == self.raster_id:
            self.ranges[request.range_key] = result[0]
        if self.wanted is not request:
            if self.wanted is not None:
                self.start_read(self.wanted)
            return
        if error or result is None:
            self.clear_image(str(error) if error else "CROP READ CANCELLED")
            return
        try:
            _, image, coverage = result
            sample = request.sample
            width, height = sample["window"][2:]
            size = (image.width(), image.height())
            annotations = [coco_annotation(label, 1, i, (width, height), size, request.options.canonicalize_sides)[0]
                           for i, (_, label) in enumerate(sample["nearby"], 1)]
            self.sample, self.image, self.annotations = sample, image, annotations
            self.show_overlay()
            self.view.centerOn(self.view.item)
            self.locate.setEnabled(True)
            details = (f"{width} × {height} source px   ·   {size[0]} × {size[1]} PNG px"
                       f"   ·   {len(annotations)} mapped trees")
            if sample.get("omitted_edge_tree_ids"):
                details += f"   ·   {len(sample['omitted_edge_tree_ids'])} edge boxes omitted"
            if request.clipped:
                details += "\nThe centered export skips this tree because the target crosses the crop edge."
            if coverage == 0:
                details += "\nThis window has no valid pixels in the displayed bands."
            self.details.setText(details)
        except Exception as error:
            self.clear_image(str(error))

    def clear_image(self, message):
        self.wanted = None
        self.sample, self.image, self.annotations = None, QImage(), []
        self.view.show_image(self.image)
        self.locate.setEnabled(False)
        self.details.setText(message)

    def show_overlay(self, *_):
        image = self.image
        if not image.isNull() and self.overlay.isChecked():
            image = draw_review(image, self.annotations, all_boxes=True)
        self.view.show_image(image)

    def show_on_map(self):
        if self.sample is None:
            return
        try:
            canvas = self.iface.mapCanvas()
            extent = polygon(self.sample["corners"])
            extent.transform(QgsCoordinateTransform(self.crs, canvas.mapSettings().destinationCrs(), self.project))
            canvas.setExtent(extent.boundingBox())
            canvas.refresh()
        except (ValueError, RuntimeError) as error:
            self.details.setText(str(error))
