""" the interface handles the creation and navegation of all QGIS tools 

    
    FormDialog: dialog for damage form creation and selection 
    ExportDialog: dioalog for exporting kites/patches for training 
    CaptureTool: handles annotations and draws preview 
    EditTool: handles selecting and dragging points when editing existing Kite


"""
from dataclasses import dataclass, asdict, replace
from pathlib import Path
import json
import math


from qgis.PyQt.QtCore import Qt, QObject, QPointF, QMetaType, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor, QImage, QPainter, QPen 
from qgis.PyQt.QtWidgets import (
        QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
            QFileDialog, QFormLayout, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                QListWidgetItem, QMessageBox, QPushButton, QSpinBox, QTabWidget,
                    QVBoxLayout, QWidget, QProgressDialog
                    )
from qgis.core import(
        Qgis, QgsProject, QgsRasterLayer, QgsSettings, QgsVectorLayer, 
            QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeature,
    QgsField, QgsGeometry, QgsPointXY, QgsSpatialIndex, QgsVectorFileWriter, )



from .collector import (
        open_raster, collect_trees, display_ranges, write_json, make_sample, write_tiff, 
        make_png, coco_annotation, write_png, write_split_groups, write_vectors, draw_review
        )
from .export import ExportOptions
from .crop_browser import CropBrowser
from .splits import DEFAULT_SPLIT_PERCENTAGES, ROTATION_CHOICES, SPLIT_NAMES, SplitRule, split_rules_from_settings


from enum import Enum  
from math import hypot
from typing import Callable  

from qgis.PyQt.QtCore import Qt, pyqtSignal, QSettings, QPoint, QTimer 
from qgis.PyQt.QtGui import QColor, QCursor
from qgis.gui import (
        QgsMapMouseEvent,
        QgsMapCanvas, 
        QgsMapTool, 
        QgsRubberBand, 
        QgsMapLayerComboBox
        )



from qgis.PyQt.QtWidgets import (
        QAbstractItemView, 
        QComboBox,
        QDialog,
        QDialogButtonBox,
        QDockWidget,
        QDoubleSpinBox,
        QFormLayout,
        QGroupBox,
        QLineEdit,
        QMessageBox,
        QPlainTextEdit,
        QTableWidget,
        QTableWidgetItem,
        QVBoxLayout,
        QWidget,
)

from qgis.core import (
        Qgis, 
        QgsFeature, 
        QgsProject,
        QgsFeatureRequest, 
        QgsGeometry, 
        QgsPointXY, 
        QgsRectangle, 
        QgsVectorLayer,
    )


from .landmarks import ROLES, TreePose, rectangle
from .layers import points_from, save_pose
from .damage_classes import (

        AttributeForm,
        BranchLoss, 
        Confidence, 
        DamageClass, 
        Exposure,
        FailureMode, 
        GroundType,
        Health, 
        Intactness,
        TreeType, 
        display_name, 
        Ternary

        ) 
from .collector import is_export_source

__all__ = [
        "FormDialog", 
        "CaptureTool", 
        "EditTool",
        "TreeDock"
        ]

ANNOTATOR_KEY = "treeangle/annotator"



KITE_STROKE = QColor(255, 120, 0, 255)
KITE_FILL = QColor(255, 152, 0, 55)
KITE_MINOR = QColor(40, 180, 255, 255)
KITE_MAJOR = QColor(220, 30, 50, 255)
KITE_VERTEX = QColor(255, 255, 255, 255)
PREVIEW_HALO = QColor(0, 0, 0, 210)

KITE_WIDTH = 1
AXIS_WIDTH = 1


EDIT_STROKE = QColor(25, 118, 210, 24)
EDIT_FILL = QColor(25, 118, 210, 35)
EDIT_STROKE_WIDTH = 1 


class FormDialog(QDialog): 
    """ collect a named template or prefill from active class """
    
    def __init__(
            self, 
            parent: QWidget | None = None, 
            template: DamageClass | None = None, 
            edit_existing: bool = False, 
            ) -> None: 
        super().__init__(parent)
        
        if edit_existing and template is None: 
            raise ValueError(
                    " EDIT requires an existing damage class "
                    )

        self._editing_class_id = (
                template.class_id 
                if edit_existing and template is not None 
                else None 
                )
        self.setWindowTitle(
                "EDIT DAMAGE CLASS" 
                if edit_existing 
                else "CREATE DAMAGE CLASS"
                )
        self.setMinimumWidth(440)

        current = (
                template.attributes 
                if template is not None 
                else AttributeForm()
                )

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText(
                "EX: uprooted, heavy branch loss"
                )

        if edit_existing and template is not None: 
            self.name_edit.setText(template.name)

        self.failure_mode = _dropdown(FailureMode)

        self.branch_loss = _dropdown(BranchLoss)
        
        self.tree_type = _dropdown(TreeType)
        self.root_plate_visible = _dropdown(Ternary)
        self.crown_intactness = _dropdown(Intactness) 
        self.ground_type = _dropdown(GroundType)
        self.health = _dropdown(Health)
        self.exposure = _dropdown(Exposure)
        self.confidence = _dropdown(Confidence)
        
        self.notes = QPlainTextEdit()
        self.notes.setMaximumHeight(90)

        self.annotator = QLineEdit()

        self.mosaic_id = QLineEdit()
        self.bundle_id = QLineEdit()
        self.tile_id = QLineEdit()

        _select(
                self.failure_mode, 
                current.failure_mode, 
                )  
        _select(
                self.branch_loss, 
                current.branch_loss, 
                )
        _select(
                self.root_plate_visible, 
                current.root_plate_visible
                )
        _select(
                self.crown_intactness, 
                current.intactness
                ) 
        _select( 
                self.ground_type, 
                current.ground_type
                ) 
        _select(
                self.health, 
                current.health_of_tree 
                )
        _select(
                self.tree_type, 
                current.tree_type
                )
        _select(
                self.exposure, 
                current.exposure 
                ) 
        _select(
                self.confidence, 
                current.confidence 
                )

        self.notes.setPlainText(current.notes)

        saved_annotator = str(
                QSettings().value(
                    ANNOTATOR_KEY, 
                    "",
                    )
                or ""
                ) 

        self.annotator.setText(
                current.annotator or saved_annotator 
                )

        if template is not None: 
            self.mosaic_id.setText(template.mosaic_id)
            self.bundle_id.setText(template.bundle_id)
            self.tile_id.setText(template.tile_id)

        self._build_layout()

    def _build_layout(self) -> None: 
        """ create and arrange all widgets in the dialog """

        class_group = QGroupBox("DAMAGE CLASS")
        class_layout = QFormLayout(class_group) 

        class_layout.addRow(
                "class name ", 
                self.name_edit, 
                )

        class_layout.addRow(
                "failure mode", 
                self.failure_mode,
                ) 

        class_layout.addRow(
                "health of tree", 
                self.health
                )
        class_layout.addRow(
                "tree type", 
                self.tree_type
                )
        class_layout.addRow(
                "branchloss class ", 
                self.branch_loss
                ) 


        class_layout.addRow(
                "root plate visible", 
                self.root_plate_visible
                ) 

        class_layout.addRow(
                "ground type", 
                self.ground_type
                )

        class_layout.addRow(
                "crown intactness", 
                self.crown_intactness
                )

        class_layout.addRow(
                "visibility", 
                self.exposure
                ) 

        class_layout.addRow(
                "confidence", 
                self.confidence
                )

        class_layout.addRow(
                "notes", 
                self.notes
                )

        class_layout.addRow(
                "annotator", 
                self.annotator
                )
        
        provenance_group = QGroupBox(
                "provenance"
                )

        provenance_layout = QFormLayout(
                provenance_group
                )
        provenance_layout.addRow(
                "mosaic id",
                self.mosaic_id
                )
        provenance_layout.addRow(
                "bundle id", 
                self.bundle_id
                )

        provenance_layout.addRow(
                "tile id", 
                self.tile_id
                )
        
        buttons = QDialogButtonBox() 
        buttons.addButton(QDialogButtonBox.StandardButton.Save)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)

        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        
        layout = QVBoxLayout(self)
        layout.addWidget(class_group)
        layout.addWidget(provenance_group)
        layout.addWidget(buttons)

    def accept(self) -> None: 
        """ validate class name before closing window"""

        if not self.name_edit.text().strip():
            QMessageBox.warning(
                    self, 
                    "TREEANGLE", 
                    "ENTER DAMAGE CLASS NAME"
                    )
            self.name_edit.setFocus()
            return 

        super().accept()
        
    def result_data(self) -> DamageClass:
        """cnvert the completed dialog into a damage class"""

        attributes = AttributeForm(
            annotator=self.annotator.text().strip(),
            branch_loss=self.branch_loss.currentData(),
            failure_mode=self.failure_mode.currentData(),
            intactness=self.crown_intactness.currentData(),
            notes=self.notes.toPlainText().strip(),
        )

        QSettings().setValue(
            ANNOTATOR_KEY,
            attributes.annotator,
        )

        return DamageClass.create(
            self.name_edit.text().strip(),
            attributes,
            class_id = self._editing_class_id,
            mosaic_id=self.mosaic_id.text().strip(),
            bundle_id=self.bundle_id.text().strip(),
            tile_id=self.tile_id.text().strip(),
        )

def _dropdown(enum_type: type[Enum]) -> QComboBox: 
    """ create dropwdown containing each member of enum"""

    dd = QComboBox()

    for item in enum_type:
        dd.addItem(
                display_name(item), 
                item
                ) 

    return dd 

def _select(drop_down: QComboBox, value: Enum) -> None: 
    """ select an enum value stored in dropdown"""

    index = drop_down.findData(value)

    if index >= 0: 
        drop_down.setCurrentIndex(index)

def _spin(
        minimum: float, 
        maximum: float, 
        step: float, 
        decimals: int, 
        ) -> QDoubleSpinBox: 
    """ create decimal input, can also represent None"""

    spin = QDoubleSpinBox()

    unset_value = minimum - step 
    spin.setRange(
            unset_value, maximum
            )
    spin.setSingleStep(step)
    spin.setDecimals(decimals)
    spin.setSpecialValueText("not set")
    spin.setValue(unset_value) 
    return spin

def _set_spin(spin: QDoubleSpinBox, value: float | None) -> None: 
    """ load python float or None into an optional spin box """

    if value is None: 
        spin.setValue(spin.minimum())
    else: 
        spin.setValue(value)

def _spin_value(spin: QDoubleSpinBox) -> float | None: 
    """ convert spin value into float or None"""

    if spin.value() == spin.minimum():
        return None 
    return spin.value()





def _histext(value: object) -> str:
    """ convert qgis attribute into displayable text"""

    if value is None: 
        return ""

    text = str(value) 
    if text.upper() == "NULL":
        return ""

    return text 

def _metric_record(value: object) -> str: 
    """ format a measurments to two decimals"""

    try:
        return f"{float(str(value)):.2f}"
    except (TypeError, ValueError):
        return "-"

class TreeDock(QDockWidget): 
    """ display measurments stored in the active annotation layer"""
    feature_clicked = pyqtSignal(int)

    def __init__(
            self, 
            parent: QWidget | None = None, 
            ) -> None: 
        super().__init__("TREE HISTORY", parent)

        self.setObjectName("TreeDock")
        self.setMinimumWidth(480)

        self._layer: QgsVectorLayer | None = None 

        self._table = QTableWidget(0,5,self)
        self._table.setHorizontalHeaderLabels(
                (
                "tree", 
                "height", 
                "width", 
                "damage class", 
                "created"   
                )
            )

        self._table.setAlternatingRowColors(True)

        self._table.setEditTriggers(
                QAbstractItemView.EditTrigger.NoEditTriggers    
                )
        self._table.setSelectionBehavior(
                QAbstractItemView.SelectionBehavior.SelectRows  
                )
        self._table.verticalHeader().setVisible(False)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.cellClicked.connect(self._row_clicked)

        self.setWidget(self._table)
        
        self._history_dirty = False 
        self._history_timer = QTimer(self)
        self._history_timer.setSingleShot(True)
        self._history_timer.timeout.connect(self._flush_history)

    def set_layer(
            self, 
            layer: QgsVectorLayer | None, 
            ) -> None: 
        if self._layer is layer: 
            return 
        self._layer = layer 
        self.refresh()

    def refresh(self, *_unused: object) -> None: 
        self._history_dirty = True 

        if self.isVisible():
            self._history_timer.start(120) 

    def showEvent(self, event): 
        super().showEvent(event) 

        if self._history_dirty: 
            self._history_timer.start(120) 

    def _flush_history(self) -> None: 
        if not self._history_dirty or not self.isVisible(): 
            return 

        table = self._table
        updates = table.updatesEnabled()
        sorting = table.isSortingEnabled()
        signals = table.blockSignals(True)

        try:
            table.setUpdatesEnabled(False)
            table.setSortingEnabled(False)

            self._rebuild_history()
            self._history_dirty = False
        finally:
            table.setSortingEnabled(sorting)
            table.setUpdatesEnabled(updates)
            table.blockSignals(signals)
    
    def _rebuild_history(self,*_unused: object) -> None: 
        """ rebuild table from annotation geopackage  """

        layer = self._layer 

        self._table.setRowCount(0)

        if layer is None or not layer.isValid(): 
            return 

        records: list[
                tuple[str, int, str, str, str, str]
                ] = []

        request = QgsFeatureRequest()
        request.setFlags(Qgis.FeatureRequestFlag.NoGeometry)

        request.setSubsetOfAttributes(
            [
                "tree_id",
                "tree_h_m",
                "crown_w_m",
                "damage_class_name",
                "created_at",
            ],
            layer.fields(),
        )

        iterator = layer.getFeatures(request)
        feature = QgsFeature()

        try: 
            while iterator.nextFeature(feature): 
                created_at = _histext(feature.attribute("created_at"))
                tree_id = _histext(feature.attribute("tree_id"))
                damage_class = _histext(feature.attribute("damage_class_name"))
                records.append(
                        (
                            created_at, 
                            int(feature.id()), 
                            tree_id, 
                            _metric_record(feature.attribute("tree_h_m")), 
                            _metric_record(feature.attribute("crown_w_m")),
                            damage_class
                            )
                        )
                feature = QgsFeature()
        finally: 
            iterator.close()

        records.sort(
                key = lambda record: (
                    record[0], 
                    record[1]
                    )
                )
        self._table.setRowCount(len(records))
        
        for row, record in enumerate(records): 
            (
                    created_at, 
                    feature_id, 
                    tree_id, 
                    height, 
                    width, 
                    damage_class, 
                    ) = record 

            short_tree_id = (
                    tree_id.split("-",1)[0]
                    if tree_id 
                    else str(feature_id)
                    )

            tree_item = QTableWidgetItem(short_tree_id)
            tree_item.setToolTip(tree_id or f"feature {feature_id}")

            tree_item.setData(
                    Qt.ItemDataRole.UserRole, 
                    feature_id
                    )
            values = (
                    tree_item, 
                    QTableWidgetItem(height), 
                    QTableWidgetItem(width), 
                    QTableWidgetItem(damage_class), 
                    QTableWidgetItem(created_at), 
                    )

        
            for column, item in enumerate(values): 
                self._table.setItem(
                        row, 
                        column, 
                        item,
                    )


    def _row_clicked(self, row: int, _column: int) -> None:
        """emits feature ID stored in clicked row"""

        tree_item = self._table.item(row, 0)

        if tree_item is None: 
            return 

        stored_id = tree_item.data(
                Qt.ItemDataRole.UserRole
                )

        try: 
            feature_id = int(stored_id)
        except (TypeError, ValueError): 
            return 

        self.feature_clicked.emit(feature_id)




def landmark_markers(canvas):
    bands = []
    for icon, color in ((QgsRubberBand.IconType.ICON_CIRCLE, KITE_VERTEX),
                        (QgsRubberBand.IconType.ICON_BOX, KITE_MINOR)):
        band = QgsRubberBand(canvas, Qgis.GeometryType.Point)
        band.setIcon(icon)
        band.setIconSize(8)
        band.setColor(color)
        band.setSecondaryStrokeColor(PREVIEW_HALO)
        band.setWidth(2)
        band.setZValue(1003)
        bands.append(band)
    return bands


def show_landmarks(bands, points, flags, crs_or_layer):
    for band, flag in zip(bands, (2, 1)):
        band.reset(Qgis.GeometryType.Point)
        placed = [p for p, v in zip(points, flags) if v == flag]
        if placed:
            band.setToGeometry(QgsGeometry.fromMultiPointXY(placed), crs_or_layer)


class CaptureTool(QgsMapTool): 
    capture_complete = pyqtSignal(object)
    hint = pyqtSignal(str)
    
    def __init__(self, canvas) -> None: 
        super().__init__(canvas)

        self._canvas = canvas 
        self._points = []
        self._visibility = []
        self._box_corner = None

        self._kite = QgsRubberBand(
                canvas, 
                Qgis.GeometryType.Polygon,
                ) 
        self._minor_axis = QgsRubberBand(
                canvas, 
                Qgis.GeometryType.Line,
                )
        self._major_axis = QgsRubberBand(
                canvas, 
                Qgis.GeometryType.Line
                )
        self._markers = landmark_markers(canvas)

        # styling section 
        self._kite.setStrokeColor(KITE_STROKE)
        self._kite.setFillColor(KITE_FILL)
        self._kite.setWidth(KITE_WIDTH)
        self._kite.setSecondaryStrokeColor(PREVIEW_HALO)

        self._minor_axis.setStrokeColor(KITE_MINOR)
        self._minor_axis.setWidth(AXIS_WIDTH)
        self._minor_axis.setSecondaryStrokeColor(PREVIEW_HALO)

        self._major_axis.setStrokeColor(KITE_MAJOR)
        self._major_axis.setWidth(AXIS_WIDTH)
        self._major_axis.setSecondaryStrokeColor(PREVIEW_HALO)

        # Keep the preview above raster imagery.
        self._kite.setZValue(1000)
        self._minor_axis.setZValue(1001)
        self._major_axis.setZValue(1002)

        self.setCursor(
                QCursor(Qt.CursorShape.CrossCursor)
                )


    @property
    def points(self) -> tuple[QgsPointXY | None, ...]:
        return tuple(self._points)

    def instruction(self):
        if len(self._points) == 4:
            return "Click the opposite box corner" if self._box_corner is not None else "Click the first detection box corner"
        return f"{ROLES[len(self._points)].upper()}  •  click visible, Shift+click obscured, S skip, Enter finish"

    def _advance(self, point, visibility):
        self._points.append(point)
        self._visibility.append(visibility)
        if len(self._points) == 4 and 0 not in self._visibility:
            self._complete(None)
        else:
            self._render()
            self.hint.emit(self.instruction())

    def _complete(self, box):
        pose = TreePose(tuple(self._points), tuple(self._visibility), box)
        self.reset()
        self.capture_complete.emit(list(pose.points) if pose.visibility == (2, 2, 2, 2) else pose)
        self.hint.emit(self.instruction())

    def canvasPressEvent(self, e):
        if e is None:
            return
        if e.button() == Qt.MouseButton.RightButton:
            self.undo_point()
        elif e.button() == Qt.MouseButton.LeftButton:
            p = e.mapPoint()
            if len(self._points) < 4:
                self._advance(p, 1 if e.modifiers() & Qt.KeyboardModifier.ShiftModifier else 2)
            elif self._box_corner is None:
                self._box_corner = p
                self.hint.emit(self.instruction())
            else:
                try:
                    box = rectangle(self._box_corner, p)
                except ValueError as error:
                    self.hint.emit(str(error))
                    return
                self._complete(box)

    def canvasMoveEvent(self, e):
        if e is not None and self._points:
            self._render(e.mapPoint())

    def keyPressEvent(self, e):
        if e is None:
            return
        key = e.key()
        if key == Qt.Key.Key_Escape:
            self.reset()
            self.hint.emit(self.instruction())
        elif key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            self.undo_point()
        elif key == Qt.Key.Key_S and len(self._points) < 4:
            self._advance(None, 0)
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and len(self._points) < 4:
            remaining = 4 - len(self._points)
            self._points.extend([None] * remaining)
            self._visibility.extend([0] * remaining)
            self._render()
            self.hint.emit(self.instruction())
        else:
            super().keyPressEvent(e)
            return
        e.accept()

    def undo_point(self):
        if self._box_corner is not None:
            self._box_corner = None
        elif self._points:
            self._points.pop()
            self._visibility.pop()
        self._render()
        self.hint.emit(self.instruction())

    def reset(self):
        self._points.clear()
        self._visibility.clear()
        self._box_corner = None
        self._clear_preview()

    def deactivate(self) -> None: 
        """ clear the preview when another map tool is selected """

        self.reset()
        super().deactivate()

    def clean_up(self) -> None: 
        """ removes all preview graphics when plugin unloads """

        self.reset()
        if self._canvas is None: 
            return  

        scene = self._canvas.scene()

        if scene is None: 
            return 

        for band in self._bands: 
            scene.removeItem(band)


    @property
    def _bands(self) -> tuple[QgsRubberBand, ...]:
        """ return every remporary preview rubber band """

        return (
                self._kite, 
                self._minor_axis, 
                self._major_axis, 
                *self._markers
                )

    def _clear_preview(self) -> None: 
        """ remove all remporary geometries """

        self._kite.reset(
            Qgis.GeometryType.Polygon
        )
        self._minor_axis.reset(
            Qgis.GeometryType.Line
        )
        self._major_axis.reset(
            Qgis.GeometryType.Line
        )
        for marker in self._markers:
            marker.reset(Qgis.GeometryType.Point)

    def _render(self, cursor: QgsPointXY | None=None) -> None: 
        """ draw the currently available kite components """
        
        self._clear_preview() 

        preview = list(self._points) 

        if cursor is not None and len(preview) < 4: 
            preview.append(cursor) 

        if not preview: 
            return 
        
        if not self._canvas: 
            return 

        canvas_crs = (
                self._canvas
                .mapSettings() 
                .destinationCrs()
                )
        
        known = [p for p in preview if p is not None]
        show_landmarks(self._markers, preview, [*self._visibility, 2], canvas_crs)
        if len(preview) >= 2 and all(p is not None for p in preview[:2]):
            self._major_axis.setToGeometry(_arrow_geometry(*preview[:2], self._canvas.mapUnitsPerPixel()), canvas_crs)
        if self._box_corner is not None and cursor is not None:
            self._kite.setToGeometry(QgsGeometry.fromRect(QgsRectangle(self._box_corner, cursor)), canvas_crs)
        if len(preview) == 4 and all(p is not None for p in preview[2:]):
            self._minor_axis.setToGeometry(QgsGeometry.fromPolylineXY(preview[2:]), canvas_crs)
        if len(known) == 4:
            base, tip, left, right = known
            self._kite.setToGeometry(QgsGeometry.fromPolygonXY([[base, left, tip, right, base]]), canvas_crs)


def _arrow_geometry(
        origin: QgsPointXY, 
        end: QgsPointXY, 
        map_unit_per_pixel: float, 
        ) -> QgsGeometry: 
    dx = end.x() - origin.x()
    dy = end.y() - origin.y()

    axis_length = hypot(dx, dy)

    if axis_length <= 0.0: 
        return QgsGeometry.fromPolylineXY([origin, end])

    unit_x = dx / axis_length 
    unit_y = dy / axis_length 

    head_length = min(
            max(
                map_unit_per_pixel * 11.0,
                1.0e-12,
                ), 
            axis_length * 0.55
            )
    head_width = head_length * 10 

    head_base_x = end.x() - unit_x * head_length 
    head_base_y = end.y() - unit_y * head_length 

    arrow_left = QgsPointXY(
            head_base_x - unit_y * head_width, 
            head_base_y + unit_x * head_width
            )

    #arrow_right = QgsPointXY(
    #        head_base_x + unit_y * head_width, 
    #        head_base_y - unit_x * head_width
    #        )
    
    return QgsGeometry.fromMultiPolylineXY(
            [
                [origin, end], 
                [end, arrow_left], 
                #  [end, arrow_right]
            ]
        )

class EditTool(QgsMapTool):
    """ select and drag existing control points """
    edit_complete = pyqtSignal()
    def __init__(
            self, 
            canvas: QgsMapCanvas, 
            annlayer: QgsVectorLayer, 
            fallvecs: QgsVectorLayer, 
            message_callback: Callable[[str, bool], None],
            ) -> None: 
        super().__init__(canvas)

        self._canvas = canvas 
        self._annlayer = annlayer
        self._fallvecs = fallvecs
        self._message_callback = message_callback 

        self._feature_id: int | None = None 
        self._role_index: int | None = None 

        self._points: list[QgsPointXY] = []
        self._pending_role = None
        self._pressed_position = None
        self._drawing_box = False
        self._box_corner = None
        self._markers = landmark_markers(canvas)

        self._preview = QgsRubberBand(
                canvas, 
                Qgis.GeometryType.Polygon
                )

        self._preview.setStrokeColor(
                EDIT_STROKE
                )
        self._preview.setFillColor(
                EDIT_FILL
                )
        self._preview.setWidth(
                EDIT_STROKE_WIDTH
                )
        self.setCursor(
                QCursor(Qt.CursorShape.SizeAllCursor)
                )

    @property 
    def target_layer(self) -> QgsVectorLayer: 
        return self._annlayer 

    @property 
    def fallvec_layer(self) -> QgsVectorLayer: 
        
        return self._fallvecs
         
    def canvasPressEvent(self, e: QgsMapMouseEvent | None) -> None:
        if (
                e is None 
                or e.button() != Qt.MouseButton.LeftButton
            ):
                return 

        p = self.toLayerCoordinates(self._annlayer, e.pixelPoint())
        if self._drawing_box or self._pending_role is not None:
            selected = self._selected()
            if selected is None:
                return
            pose = TreePose.from_feature(selected)
            if self._drawing_box:
                if self._box_corner is None:
                    self._box_corner = p
                    self._message_callback("Click the opposite detection box corner", False)
                    return
                try:
                    box = rectangle(self._box_corner, p)
                except ValueError as error:
                    self._message_callback(str(error), True)
                    return
                self._save(selected.id(), TreePose(pose.points, pose.visibility, box))
            else:
                flag = 1 if e.modifiers() & Qt.KeyboardModifier.ShiftModifier else 2
                self._save(selected.id(), pose.with_point(self._pending_role, p, flag))
            self._finish_drag()
            return
        hit = self._nearest_role(e.pixelPoint())
        if hit is None:
            request = QgsFeatureRequest().setFilterRect(QgsRectangle(p, p).buffered(self._canvas.mapUnitsPerPixel()))
            for feature in self._annlayer.getFeatures(request):
                if feature.geometry().intersects(QgsGeometry.fromPointXY(p)):
                    self._annlayer.selectByIds([feature.id()])
                    pose = TreePose.from_feature(feature)
                    show_landmarks(self._markers, pose.points, pose.visibility, self._annlayer)
                    self._message_callback("Tree selected. Press 1–4 for a landmark or B to redraw the box.", False)
                    return
            return
        self._feature_id, self._role_index, self._points = hit
        self._annlayer.selectByIds([self._feature_id])
        self._pressed_position = e.pixelPoint()
        pose = TreePose.from_feature(self._annlayer.getFeature(self._feature_id))
        show_landmarks(self._markers, pose.points, pose.visibility, self._annlayer)
        self.setCursor(QCursor(Qt.CursorShape.DragMoveCursor))

    def canvasMoveEvent(self, e: QgsMapMouseEvent | None) -> None:
        """ move points in preview """

        if (
                e is None 
                or self._feature_id is None 
                or self._role_index is None
                ): 
            return 

        point = self.toLayerCoordinates(self._annlayer, e.pixelPoint())

        self._points[self._role_index] = point 
        self._render()


    def canvasReleaseEvent(self, e: QgsMapMouseEvent | None) -> None:
        """ validate, save edited kite"""

        if (
                e is None 
                or e.button() != Qt.MouseButton.LeftButton 
                or self._feature_id is None 
                or self._role_index is None
            ): 
            return 

        self._points[self._role_index] = (
                self.toLayerCoordinates(
                    self._annlayer, 
                    e.pixelPoint()
                    )
                )
        feature = self._annlayer.getFeature(self._feature_id)
        original = TreePose.from_feature(feature)
        flag = 1 if e.modifiers() & Qt.KeyboardModifier.ShiftModifier else original.visibility[self._role_index]
        if e.pixelPoint() == self._pressed_position:
            if flag == original.visibility[self._role_index]:
                self._finish_drag()
                return
            self._points[self._role_index] = original.points[self._role_index]
        pose = original.with_point(self._role_index, self._points[self._role_index], flag)
        self._save(self._feature_id, pose)
        self._finish_drag()

    def _selected(self):
        ids = self._annlayer.selectedFeatureIds()
        if len(ids) == 1:
            return self._annlayer.getFeature(ids[0])
        self._message_callback("SELECT ONE TREE TO EDIT", True)
        return None

    def _save(self, fid, pose):
        try:
            save_pose(self._annlayer, self._fallvecs, fid, pose)
        except (ValueError, RuntimeError) as error:
            self._message_callback(str(error), True)
        else:
            show_landmarks(self._markers, pose.points, pose.visibility, self._annlayer)
            self._message_callback("Tree landmarks and measurements updated", False)
            self.edit_complete.emit()

    def keyPressEvent(self, e):
        if e is None:
            return
        key = e.key()
        if key == Qt.Key.Key_Escape:
            self._finish_drag()
        elif key in (Qt.Key.Key_1, Qt.Key.Key_2, Qt.Key.Key_3, Qt.Key.Key_4, Qt.Key.Key_B):
            if self._selected() is None:
                return
            self._finish_drag()
            if key == Qt.Key.Key_B:
                self._drawing_box = True
                self._message_callback("Click two opposite corners of the detection box", False)
            else:
                self._pending_role = int(key) - int(Qt.Key.Key_1)
                self._message_callback(f"{ROLES[self._pending_role]} • click visible, Shift+click obscured, Delete for missing", False)
        elif key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete) and self._pending_role is not None:
            feature = self._selected()
            if feature is not None:
                pose = TreePose.from_feature(feature)
                self._save(feature.id(), pose.with_point(self._pending_role, None, 0))
            self._finish_drag()
        else:
            super().keyPressEvent(e)
            return
        e.accept()

    def deactivate(self) -> None:
        """ cancel editing when another map tool is selected """
        self._finish_drag()
        for marker in self._markers:
            marker.reset(Qgis.GeometryType.Point)
        super().deactivate() 

    def clean_up(self) -> None: 
      """ remoev the edit preview when plugin unloads """ 

      self._finish_drag()
      scene = self._canvas.scene()

      if scene is not None: 
            for band in (self._preview, *self._markers):
                scene.removeItem(band)

    def _finish_drag(self) -> None: 
        """ ckear current edit op"""

        self._feature_id = None 
        self._role_index = None 

        self._points = []
        self._pending_role = None
        self._pressed_position = None
        self._drawing_box = False
        self._box_corner = None

        self._preview.reset(
                Qgis.GeometryType.Polygon
                )
        self.setCursor(
                QCursor(Qt.CursorShape.CrossCursor)
                )
        
    def _nearest_role(
            self, 
            screen_position: QPoint, 
            ) -> tuple[int, int, list[QgsPointXY]] | None: 
        """ find nearest stored points"""

        click = self.toLayerCoordinates(
                self._annlayer, 
                screen_position 
                )   
        offset = self.toLayerCoordinates(
                self._annlayer, 
                QPoint(
                    screen_position.x() + 12, 
                    screen_position.y()
                    ), 
                )
        tolerance = max(
                abs(offset.x() - click.x()), 
                abs(offset.y() - click.y()), 
                1.0e-12 
                )

        search_rectangle  = QgsRectangle(
                click.x() - tolerance, 
                click.y() - tolerance, 
                click.x() + tolerance, 
                click.y() + tolerance 
                )

        request = QgsFeatureRequest()
        request.setFilterRect(search_rectangle)
        
        best: (
                tuple[int, int, list[QgsPointXY]] | None
                ) = None 

        best_distance = tolerance 

        iterator = self._annlayer.getFeatures(request)
        feature = QgsFeature()

        try:
            while iterator.nextFeature(feature):
                points = points_from(feature)

                for role_index, point in enumerate(points):
                    if point is None:
                        continue
                    dx = point.x() - click.x()
                    dy = point.y() - click.y()
                    distance = hypot(dx, dy)

                    if distance <= best_distance:
                        best_distance = distance
                        best = (
                            int(feature.id()),
                            role_index,
                            points,
                        )

                feature = QgsFeature()
        finally:
            iterator.close()
        return best 

    def _render(self) -> None: 
        """ draws edited kite without saving """

        if len(self._points) != 4: 
            return 

        original = TreePose.from_feature(self._annlayer.getFeature(self._feature_id))
        show_landmarks(self._markers, self._points, original.visibility, self._annlayer)
        if 0 not in original.visibility:
            base, tip, left, right = self._points
            self._preview.setToGeometry(QgsGeometry.fromPolygonXY([[base, left, tip, right, base]]), self._annlayer)

#################################################################################################
########### EXPORT DIALOG #######################################################################
#################################################################################################

def size_limit_spin(parent, value, suffix=""):
    spin = QDoubleSpinBox(parent)
    spin.setRange(0, 1_000_000)
    spin.setDecimals(2)
    spin.setSpecialValueText("Off")
    spin.setSuffix(suffix)
    spin.setValue(value)
    return spin


class SplitRuleEditor(QWidget):
    def __init__(self, percentage, rule, parent):
        super().__init__(parent)
        form = QFormLayout(self)
        self.percentage = QDoubleSpinBox(self)
        self.percentage.setRange(0, 100)
        self.percentage.setSuffix(" %")
        self.percentage.setValue(percentage)
        form.addRow("Share of original crops", self.percentage)
        self.measure = QComboBox(self)
        self.measure.addItem("Base-to-tip length (metres)", "length_m")
        self.measure.addItem("Longest box side (PNG pixels)", "box_px")
        self.measure.setCurrentIndex(max(0, self.measure.findData(rule.size_measure)))
        form.addRow("Tree size measure", self.measure)
        grid = QGridLayout()
        for column, label in enumerate(("Apply to", "Min size", "Max size", "Min keypoints")):
            grid.addWidget(QLabel(label, self), 0, column)
        self.min_size, self.max_size, self.min_keypoints = self.add_limits(
            grid, 1, "Every kite", rule.min_size, rule.max_size, rule.min_keypoints)
        self.target_min_size, self.target_max_size, self.target_min_keypoints = self.add_limits(
            grid, 2, "Target kite", rule.target_min_size, rule.target_max_size, rule.target_min_keypoints)
        form.addRow(grid)
        self.measure.currentIndexChanged.connect(self.update_units)
        self.update_units()
        self.rotations = QComboBox(self)
        for key, title in ROTATION_CHOICES.items():
            self.rotations.addItem(title, key)
        self.rotations.setCurrentIndex(max(0, self.rotations.findData(rule.rotations)))
        form.addRow("Extra clockwise rotations", self.rotations)

    def add_limits(self, grid, row, scope, low, high, points):
        grid.addWidget(QLabel(scope, self), row, 0)
        minimum, maximum = size_limit_spin(self, low), size_limit_spin(self, high)
        count = QSpinBox(self)
        count.setRange(0, 4)
        count.setValue(points)
        for column, (widget, label) in enumerate(((minimum, "minimum size"), (maximum, "maximum size"),
                                                  (count, "minimum keypoints")), 1):
            widget.setAccessibleName(f"{scope} {label}")
            grid.addWidget(widget, row, column)
        return minimum, maximum, count

    def update_units(self):
        unit = " m" if self.measure.currentData() == "length_m" else " px"
        for spin in (self.min_size, self.max_size, self.target_min_size, self.target_max_size):
            spin.setSuffix(unit)

    def rule(self):
        return SplitRule(size_measure=self.measure.currentData(), rotations=self.rotations.currentData(),
                         min_size=self.min_size.value(), max_size=self.max_size.value(),
                         min_keypoints=self.min_keypoints.value(), target_min_size=self.target_min_size.value(),
                         target_max_size=self.target_max_size.value(), target_min_keypoints=self.target_min_keypoints.value())


class ExportDialog(QDialog):
    SETTINGS_KEY =  "treeangle/export/options" 

    @classmethod
    def select_reviewed_layer(cls, layer):
        settings = QgsSettings()
        try:
            saved = json.loads(str(settings.value(cls.SETTINGS_KEY, "{}")))
        except (TypeError, ValueError):
            saved = {}
        saved = saved if isinstance(saved, dict) else {}
        saved.update(kite_layer_ids=[layer.id()], selected=False)
        settings.setValue(cls.SETTINGS_KEY, json.dumps(saved))
    
    def __init__(self, iface, annotation_layer = None) -> None: 
        super().__init__(iface.mainWindow())
        self.iface = iface 
        self.options = None 
        self.browser = None
        self.setWindowTitle("EXPORT KITES")
        self.resize(600,610)
        self.project = QgsProject.instance()

        try:
            saved = json.loads(str(QgsSettings().value(self.SETTINGS_KEY, "{}")))
            if not isinstance(saved, dict):
                saved = {}

        except (TypeError, ValueError):
            saved = {}

        self.saved = saved 
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget(self)
        self.columns = QHBoxLayout()
        self.columns.addWidget(self.tabs, 1)
        layout.addLayout(self.columns, 1)
        
        self.add_sources(annotation_layer)
        self.add_crop_settings()
        self.add_sample_settings()
        self.add_image_settings()
        self.add_split_settings()
        self.add_packaging_settings()


        buttons = QDialogButtonBox(parent=self)
        self.run_button = buttons.addButton("Run export", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.run_button.setEnabled(self.raster.count() > 0 and self.kites.count() > 0)
        if not self.run_button.isEnabled():
            layout.insertWidget(0, self.note(
                "load a local raster and a TreeAngle kite layer first")
                                )
    
    def add_crop_settings(self):
        form = self.tab("crop")
        self.crop_tab = form.parentWidget()
        self.mode = QComboBox(self) 
        for title, value in (("bounding box + padding", "bbox"), 
                             ("square around tree + padding", "square"),
                             ("fixed dimensions in source pixels", "fixed")):
            self.mode.addItem(title, value) 

        self.mode.setCurrentIndex(max(0, self.mode.findData(self.saved.get("crop_mode", "square"))))  
        form.addRow("crop shape", self.mode) 
        self.padding = QDoubleSpinBox(self)
        self.padding.setRange(0,200)
        self.padding.setDecimals(1)
        self.padding.setSuffix(" % per side") 
        self.padding.setValue(100 * float(self.saved.get("padding_fraction", .15))) 
        form.addRow("context padding", self.padding)
        self.minimum = self.integer(0, 100000,self.saved.get("min_padding_pixels", 16), " px")
        form.addRow("min padding", self.minimum)
        self.fixed = self.integer(1, 16384, self.saved.get("fixed_size", 512), " px")
        self.height_px = self.integer(0, 16384, self.saved.get("fixed_height") or 0, " px")
        self.height_px.setSpecialValueText("same as width")
        form.addRow("fixed width", self.fixed)
        form.addRow("fixed height", self.height_px)
        self.max_area = QDoubleSpinBox(self)
        self.max_area.setRange(.01, 64)
        self.max_area.setDecimals(2)
        self.max_area.setSuffix(" megapixels")
        self.max_area.setValue(float(self.saved.get("max_crop_pixels", 16_000_000)) / 1_000_000)
        form.addRow("max crop area", self.max_area)
        self.edge_width = size_limit_spin(self, self.saved.get("edge_min_width_px", 0), " px")
        self.edge_height = size_limit_spin(self, self.saved.get("edge_min_height_px", 0), " px")
        form.addRow("Minimum clipped neighbor width", self.edge_width)
        form.addRow("Minimum clipped neighbor height", self.edge_height)
        form.addRow(self.note("An edge-cut neighbor below either limit is omitted from the labels. "
                              "Limits use the original orientation at the final PNG resolution."))
        self.mode.currentIndexChanged.connect(self.update_crop)
        self.update_crop()
        form.addRow(self.note("Dimensions use source raster pixels. The maximum PNG edge in Images "
                              "controls the exported image resolution."))
        browse = QPushButton("Browse centered crops", self)
        browse.clicked.connect(self.open_crop_browser)
        form.addRow(browse)
        form.addRow(self.note("Browse every target in the chosen kite layers. Selected trees only "
                              "also applies here. Maximum trees limits the export."))

    def add_sources(self, annotation_layer):
        form = self.tab("sources") 
        self.raster = QComboBox(self)
        for layer in self.project.mapLayers().values():
            if isinstance(layer, QgsRasterLayer) and layer.isValid() and layer.providerType() == "gdal":
                self.raster.addItem(layer.name(), layer.id()) 

        raster_index = self.raster.findData(self.saved.get("raster_id", ""))
        active = self.iface.activeLayer()
        if raster_index < 0 and isinstance(active, QgsRasterLayer):
            raster_index = self.raster.findData(active.id())
        self.raster.setCurrentIndex(max(0, raster_index))
        form.addRow("raster (GEOTIFF/VRT)", self.raster)

        self.kites = QListWidget(self)
        self.kites.setMaximumHeight(150)
        
        candidates = [layer for layer in self.project.mapLayers().values()
                      if is_export_source(layer)]

        preferred = self.iface.activeLayer()

        if preferred not in candidates:
            preferred = annotation_layer 
        checked = set(self.saved.get("kite_layer_ids", [])).intersection(layer.id() for layer in candidates)
        if not checked and preferred in candidates:
            checked.add(preferred.id())
        if len(candidates) == 1:
            checked = {candidates[0].id()}
        for layer in sorted(candidates, key=lambda l: (l.name(), l.source())):
            item = QListWidgetItem(layer.name(), self.kites) 
            item.setData(Qt.ItemDataRole.UserRole, layer.id())
            item.setToolTip(layer.source())
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if layer.id() in checked else Qt.CheckState.Unchecked)
        

        form.addRow("kite layers", self.kites)
        self.selected = self.check("selected trees only", self.saved.get("selected", False)) 

        self.limit = self.integer(0, 1_000_000, self.saved.get("limit") if self.saved.get("limit") is not None else "20") 
        self.limit.setSpecialValueText("all trees") 
        form.addRow("maximum trees", self.limit) 
        form.addRow(self.selected)
        self.include_trees = self.check("export tree crops", self.saved.get("include_tree_crops", True))
        form.addRow(self.include_trees)
        self.tag_fields = QLineEdit(",".join(self.saved.get("tag_fields", ExportOptions.tag_fields)), self)
        form.addRow("tag fields (comma separated)", self.tag_fields)
        form.addRow(self.note("field names from kites. split group tags area always included with each tree in crop contributing tags"))

        row = QWidget(self) 
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0,0,0,0) 
        base = (
                Path(self.project.fileName()).parent 
                if self.project.fileName() 
                else Path.home()
                )

        self.output = QLineEdit("", row) 
        browse = QPushButton("browse", row)
        browse.clicked.connect(self.browse_output)
        layout.addWidget(self.output, 1 ) 
        layout.addWidget(browse)
        form.addRow("output folder", row) 
        self.run_name = QLineEdit(self)
        self.run_name.setPlaceholderText("Automatic timestamp")
        form.addRow("Run folder name", self.run_name)
        form.addRow(self.note("Each export creates a new folder inside the output folder. Existing layer filters apply."))

    def add_image_settings(self):
        form = self.tab("images")
        self.band_mode = QComboBox(self)
        self.band_mode.addItems(["RGB", "Single band", "All bands as separate GeoTIFFs"])
        form.addRow("output bands", self.band_mode)
        self.single_band = QComboBox(self)
        form.addRow("source band", self.single_band)
        self.bands = [QComboBox(self) for _ in range(3)]
        for name, combo in zip(("RED", "GREEN", "BLUE"), self.bands):
            form.addRow(name, combo)
        def show_band_fields(mode):
            for combo in [self.single_band, *self.bands]:
                visible = (combo is self.single_band) == (mode == 1)
                combo.setVisible(visible)
                form.labelForField(combo).setVisible(visible)

        self.band_mode.currentIndexChanged.connect(show_band_fields)
        show_band_fields(self.band_mode.currentIndex())
        self.raster.currentIndexChanged.connect(self.fill_bands)
        self.fill_bands()
        self.stretch = QComboBox(self)
        self.stretch.addItem("2–98%", "percentile")
        self.stretch.addItem("keep 8-bit values (0–255)", "byte")
        self.stretch.setCurrentIndex(max(0, self.stretch.findData(self.saved.get("stretch", "percentile"))))
        form.addRow("PNG_CONTRAST", self.stretch)
        self.png_size = self.integer(0, 4096, self.saved.get("png_max_size", 0), " px")
        self.png_size.setSpecialValueText("native_crop")
        form.addRow("max PNG edge", self.png_size)
        self.sides = self.check("l_crown/r_crown consistent relative to base->tip",
                                self.saved.get("canonicalize_sides", True))
        form.addRow(self.sides)
        self.review = self.check("save drawn review images", self.saved.get("write_review", True))
        form.addRow(self.review)
        self.rotations = self.check("include 90°, 180° and 270° clockwise rotations for unsplit exports",
                                    self.saved.get("export_rotations", False))
        form.addRow(self.rotations)
        form.addRow(self.note("RGB keeps all bands in one GeoTIFF. All bands as separate GeoTIFFs "
                              "also writes a grayscale PNG per band, the RGB PNG and a virtual "
                              "raster for stacking. Each band's review is grayscale. PNG contrast "
                              "and sizing apply to the training and review PNGs."))

    def add_packaging_settings(self):
        form = self.tab("packaging")
        self.webdataset = self.check("also write WebDataset TAR shards", self.saved.get("webdataset", False))
        form.addRow(self.webdataset)
        self.shard_size = self.integer(1, 32768, self.saved.get("shard_size_mib", ExportOptions.shard_size_mib), " MiB")
        self.shard_size.setEnabled(self.webdataset.isChecked())
        self.webdataset.toggled.connect(self.shard_size.setEnabled)
        form.addRow("target shard size", self.shard_size)
        form.addRow(self.note("Each TAR in shard/ includes the same tiles, annotations and enabled "
                              "reviews as the loose files. A crop and its rotations stay in one TAR "
                              "and can exceed the target size."))

    def add_split_settings(self):
        form = self.tab("splits")
        saved = self.saved.get("split_percentages")
        self.split_enabled = self.check("export geographic train / validation / test splits", saved is not None)
        form.addRow(self.split_enabled)
        tabs = QTabWidget(self)
        form.addRow(tabs)
        try:
            rules = split_rules_from_settings(self.saved.get("split_rules", {}))
        except (ValueError, TypeError):
            rules = split_rules_from_settings({})
        self.split_editors = {}
        self.percentages = []
        for name, value in zip(SPLIT_NAMES, saved or DEFAULT_SPLIT_PERCENTAGES):
            editor = SplitRuleEditor(value, rules[name], tabs)
            self.split_editors[name] = editor
            self.percentages.append(editor.percentage)
            tabs.addTab(editor, name.capitalize())
        tabs.setEnabled(self.split_enabled.isChecked())
        self.split_enabled.toggled.connect(tabs.setEnabled)
        self.rotations.setDisabled(self.split_enabled.isChecked())
        self.split_enabled.toggled.connect(self.rotations.setDisabled)
        form.addRow(self.note("Every kite includes the target and all retained neighbors. Visible and obscured "
                              "keypoints count when they fall inside the crop. A target minimum of 4 requires all four."))
        form.addRow(self.note("Shares must total 100% before rotations and band copies. Crops sharing pixels or a tree "
                              "stay in one split. Each split keeps only crops that meet its rules."))
    
    def add_sample_settings(self):
        form = self.tab("sampling")
        
        # user defined polygon area for random samples 
        self.sample_area = QgsMapLayerComboBox(self)
        self.sample_area.setProject(self.project)
        self.sample_area.setFilters(
                Qgis.LayerFilter.PolygonLayer   
                )
        self.sample_area.setAllowEmptyLayer(
                True, 
                "choose an area to sample from" 
                )
        saved_id = self.saved.get(
                "sample_area_layer_id", 
                "", 
                )
        saved_layer = self.project.mapLayer(saved_id)

        if isinstance(saved_layer, QgsVectorLayer):
            self.sample_area.setLayer(saved_layer)
        else:
            self.sample_area.setLayer(None)

        form.addRow(
                "null-area layer", 
                self.sample_area    
                )

        self.area_sample_count = self.integer(
                0, 1000000, 
                self.saved.get("area_sample_count", 0), 
                " patches", 
                )

        form.addRow(
                "null crops from selected polygons",
                self.area_sample_count
                ) 

        # additional windows around each target tree -- provides displaced examples where tree isnt centered    
        
        self.offsets_per_tree = self.integer(
                0, 100, 
                self.saved.get("offsets_per_tree", 0), 
                " patches per tree"
                )
        form.addRow(
                "offset patches per kite", 
                self.offsets_per_tree
                )

        self.offset_min_px = self.integer(
                0, 100_000, 
                self.saved.get("offset_min_px", 64), 
                " px", 
                )
        form.addRow(
                "min center displacement", 
                self.offset_min_px
                )

        self.offset_max_px = self.integer(
                0, 100_000, 
                self.saved.get("offset_max_px", 496), 
                " px", 
                )
        form.addRow(
                "max center displacement", 
                self.offset_max_px
                )

        self.allow_partial_trees = self.check(
                "allow offset crops to cut through target trees",
                self.saved.get("allow_partial_trees", True), 
                )

        form.addRow(self.allow_partial_trees)
        
        self.sample_max_attempts = self.integer(
                1, 
                100_000, 
                self.saved.get("sample_max_attempts", 496), 
                " iterations",
                )
        form.addRow("maximum sampling attempts", self.sample_max_attempts)
        self.sample_seed = self.integer(
                0, 
                2_000_000, 
                self.saved.get("sample_seed", 37), 
                )
        form.addRow(
                "random seed", 
                self.sample_seed
                )






    def fill_bands(self, *_):
        layer_id = self.raster.currentData()
        raster = self.project.mapLayer(layer_id) if layer_id else None
        if not isinstance(raster, QgsRasterLayer):
            return
        count = raster.bandCount()
        renderer = raster.renderer()
        defaults = [min(n, count) for n in (1, 2, 3)]
        gray = renderer.grayBand() if hasattr(renderer, "grayBand") else 1
        single = count == 1
        if renderer is not None and all(hasattr(renderer, n) for n in ("redBand", "greenBand", "blueBand")):
            defaults = [renderer.redBand(), renderer.greenBand(), renderer.blueBand()]
        if raster.id() == self.saved.get("raster_id"):
            defaults = self.saved.get("rgb_bands", defaults)
            single = self.saved.get("single_band") is not None
            if single:
                gray = self.saved["single_band"]
        for combo, default in zip([self.single_band, *self.bands], [gray, *defaults]):
            combo.clear()
            for n in range(1, count + 1):
                combo.addItem(f"{n}: {raster.bandName(n)}", n)
            combo.setCurrentIndex(max(0, combo.findData(default)))
        separate = raster.id() == self.saved.get("raster_id") and self.saved.get("separate_bands", False)
        self.band_mode.setCurrentIndex(2 if separate else int(single))


    def tab(self, title): 
        widget = QWidget(self)
        form = QFormLayout(widget)
        self.tabs.addTab(widget, title)
        return form 

    def note(self, text):
        label = QLabel(text, self)
        label.setWordWrap(True) 
        return label 

    def integer(self, minimum, maximum, value, suffix=""):
        spin = QSpinBox(self)
        spin.setRange(minimum, maximum)
        spin.setValue(int(value))
        spin.setSuffix(suffix)
        return spin

    def check(self, text, checked):
        widget = QCheckBox(text, self)
        widget.setChecked(bool(checked))
        return widget


    def browse_output(self):
        chosen = QFileDialog.getExistingDirectory(self, "choose output folder", self.output.text())
        if chosen:
            self.output.setText(chosen) 

    def update_crop(self): 
        fixed = self.mode.currentData() == "fixed"
        self.fixed.setEnabled(fixed)
        self.height_px.setEnabled(fixed)

    def open_crop_browser(self, _checked=False):
        self.tabs.setCurrentWidget(self.crop_tab)
        if self.browser is None:
            self.setWindowTitle("TreeAngle — Centered crop browser")
            self.browser = CropBrowser(self.iface, self.crop_options, self)
            self.columns.addWidget(self.browser, 2)
            for widget in (self.mode, self.raster, self.band_mode, self.single_band, *self.bands, self.stretch):
                widget.currentIndexChanged.connect(self.browser.schedule)
            for spin in (self.fixed, self.height_px, self.padding, self.minimum, self.max_area,
                         self.png_size, self.edge_width, self.edge_height):
                spin.valueChanged.connect(self.browser.schedule)
            self.kites.itemChanged.connect(self.browser.schedule)
            self.selected.toggled.connect(self.browser.schedule)
            self.sides.toggled.connect(self.browser.schedule)
            screen = self.screen().availableGeometry()
            self.resize(min(screen.width(), max(self.width(), 1080)), self.height())
        self.browser.schedule()

    def keyPressEvent(self, event):
        if self.browser is not None and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            # the editor has already committed its value before the event reaches the dialog
            focused = self.focusWidget()
            if isinstance(focused, QPushButton):
                focused.click()
            event.accept()
            return
        super().keyPressEvent(event)

    def crop_options(self):
        ids = tuple(self.kites.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.kites.count())
                    if self.kites.item(i).checkState() == Qt.CheckState.Checked)
        if not ids:
            raise ValueError("CHOOSE AT LEAST ONE KITE LAYER IN SOURCES")
        raster_id = self.raster.currentData()
        if not raster_id or self.project.mapLayer(raster_id) is None:
            raise ValueError("CHOOSE A LOADED RASTER IN SOURCES")
        return ExportOptions(
            raster_id=raster_id, kite_layer_ids=ids, selected=self.selected.isChecked(),
            crop_mode=self.mode.currentData(), fixed_size=self.fixed.value(), fixed_height=self.height_px.value() or None,
            padding_fraction=self.padding.value() / 100, min_padding_pixels=self.minimum.value(),
            max_crop_pixels=round(self.max_area.value() * 1_000_000),
            edge_min_width_px=self.edge_width.value(), edge_min_height_px=self.edge_height.value(),
            rgb_bands=tuple(combo.currentData() for combo in self.bands),
            single_band=self.single_band.currentData() if self.band_mode.currentIndex() == 1 else None,
            separate_bands=self.band_mode.currentIndex() == 2, stretch=self.stretch.currentData(),
            png_max_size=self.png_size.value(), canonicalize_sides=self.sides.isChecked())

    def accept(self):
        """ reads raster, kite layers, crop_dimensions, output_folder, and png settings. stores in exportOptions """ 
        try:
            crop = self.crop_options()
            if not self.output.text().strip():
                raise ValueError("choose an output folder")
            selected_count = 0
            for layer_id in crop.kite_layer_ids:
                layer = self.project.mapLayer(layer_id)
                if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
                    raise ValueError("chosen kite layer is no longer available")
                if layer.isEditable():
                    raise ValueError(f"save edits and turn editing off for {layer.name()!r}")
                selected_count += layer.selectedFeatureCount()
            if self.include_trees.isChecked() and self.selected.isChecked() and selected_count == 0:
                raise ValueError("no kites are selected in the chosen layers")
            area_layer = self.sample_area.currentLayer()
            if self.area_sample_count.value() > 0:
                if (
                    not isinstance(area_layer, QgsVectorLayer)
                    or not area_layer.isValid()
                    or area_layer.geometryType()
                    != Qgis.GeometryType.Polygon):
                     raise ValueError( "Choose a valid polygon sampling-area layer")
                if not area_layer.crs().isValid():
                    raise ValueError(
                        "The sampling-area layer needs a valid CRS"
                    )

                if area_layer.isEditable():
                    raise ValueError(
                        "Save the sampling-area edits and turn editing off"
                    )
            options = replace(crop,
                output_parent=str(Path(self.output.text().strip()).expanduser().absolute()),
                run_name=self.run_name.text().strip(),
                limit=self.limit.value() or None,
                include_tree_crops=self.include_trees.isChecked(), 
                tag_fields=tuple(name.strip() for name in self.tag_fields.text().split(",") if name.strip()),
                webdataset=self.webdataset.isChecked(),
                shard_size_mib=self.shard_size.value(),
                split_percentages=tuple(spin.value() for spin in self.percentages) if self.split_enabled.isChecked() else None,
                split_rules={name: editor.rule() for name, editor in self.split_editors.items()},
                export_rotations=self.rotations.isChecked(),
                write_review=self.review.isChecked(), 
                sample_area_layer_id = (
                    area_layer.id() 
                    if isinstance(area_layer, QgsVectorLayer) 
                    else ""
                    ), 
                area_sample_count=self.area_sample_count.value(), 
                offsets_per_tree=self.offsets_per_tree.value(), 
                offset_min_px=self.offset_min_px.value(), 
                offset_max_px=self.offset_max_px.value(), 
                allow_partial_trees=self.allow_partial_trees.isChecked(), 
                sample_seed=self.sample_seed.value(), 
                sample_max_attempts=self.sample_max_attempts.value()
                )


            options.validate()
            QgsSettings().setValue(self.SETTINGS_KEY, json.dumps(asdict(options)))
            self.options = options
        except (TypeError, ValueError, RuntimeError) as error:
            QMessageBox.warning(self, "export settings", str(error))
            return
        super().accept()



