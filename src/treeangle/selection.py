"""map selection for treeangle kite layers."""

from qgis.PyQt.QtCore import QRect, Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor, QCursor
from qgis.PyQt.QtWidgets import QApplication
from qgis.core import Qgis, QgsFeatureRequest, QgsGeometry
from qgis.gui import QgsMapTool, QgsRubberBand

from .layers import is_kite


class KiteSelectionTool(QgsMapTool):
    """toggle individual kites and add every kite intersecting a dragged rectangle."""

    count_changed = pyqtSignal(int)

    def __init__(self, canvas):
        super().__init__(canvas)
        self._layer = None
        self._start = None
        self._dragging = False
        self._band = QgsRubberBand(canvas, Qgis.GeometryType.Polygon)
        self._band.setStrokeColor(QColor(45, 125, 210))
        self._band.setFillColor(QColor(45, 125, 210, 45))
        self.setCursor(QCursor(Qt.CursorShape.CrossCursor))

    def set_layer(self, layer):
        layer = layer if is_kite(layer) else None
        if layer is not self._layer:
            self._reset_drag()
            if self._layer is not None:
                self._layer.selectionChanged.disconnect(self._emit_count)
                self._layer.featureDeleted.disconnect(self._emit_count)
                self._layer.willBeDeleted.disconnect(self._layer_removed)
            self._layer = layer
            if layer is not None:
                layer.selectionChanged.connect(self._emit_count)
                layer.featureDeleted.connect(self._emit_count)
                layer.willBeDeleted.connect(self._layer_removed)
        self._emit_count()

    def _layer_removed(self):
        self._layer = None
        self._reset_drag()
        self._emit_count()

    def _emit_count(self):
        count = self._layer.selectedFeatureCount() if self._layer is not None else 0
        self.count_changed.emit(count)

    def clear_selection(self):
        self._reset_drag()
        if self._layer is not None:
            self._layer.removeSelection()

    def canvasPressEvent(self, event):
        if self._layer is not None and event.button() == Qt.MouseButton.LeftButton:
            self._start = event.pos()

    def canvasDoubleClickEvent(self, event):
        self.canvasPressEvent(event)

    def _is_drag(self, position):
        distance = (position - self._start).manhattanLength()
        return self._dragging or distance >= QApplication.startDragDistance()

    def _draw_rectangle(self, position):
        rect = QRect(self._start, position).normalized()
        # opposite corners need at least one pixel between them on both axes
        rect.setWidth(max(2, rect.width()))
        rect.setHeight(max(2, rect.height()))
        self._band.setToCanvasRectangle(rect)
        self._dragging = True

    def canvasMoveEvent(self, event):
        if self._start is not None and self._is_drag(event.pos()):
            self._draw_rectangle(event.pos())

    def canvasReleaseEvent(self, event):
        if self._start is None or event.button() != Qt.MouseButton.LeftButton:
            return
        position = event.pos()
        settings = self.canvas().mapSettings()
        request = QgsFeatureRequest().setNoAttributes()
        request.setDestinationCrs(settings.destinationCrs(), settings.transformContext())
        if self._is_drag(position):
            self._draw_rectangle(position)
            area = self._band.asGeometry()
            request.setFilterRect(area.boundingBox())
            hits = [
                feature.id() for feature in self._layer.getFeatures(request)
                if area.intersects(feature.geometry())
            ]
            if hits:
                self._layer.select(hits)
        else:
            self._toggle_nearest(position, request)
        self._reset_drag()

    def _toggle_nearest(self, position, request):
        point = QgsGeometry.fromPointXY(self.toMapCoordinates(position))
        request.setDistanceWithin(point, self.searchRadiusMU(self.canvas()))

        def distance_key(feature):
            # break ties by center distance and id so a repeat click toggles the same kite
            geometry = feature.geometry()
            return geometry.distance(point), geometry.centroid().distance(point), feature.id()

        nearest = min(self._layer.getFeatures(request), key=distance_key, default=None)
        if nearest is not None:
            fid = nearest.id()
            if fid in self._layer.selectedFeatureIds():
                self._layer.deselect(fid)
            else:
                self._layer.select(fid)

    def _reset_drag(self):
        self._start = None
        self._dragging = False
        self._band.reset(Qgis.GeometryType.Polygon)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self._start is not None:
            self._reset_drag()
            event.accept()
        else:
            super().keyReleaseEvent(event)

    def deactivate(self):
        self._reset_drag()
        super().deactivate()

    def clean_up(self):
        self.set_layer(None)
        self.canvas().scene().removeItem(self._band)
