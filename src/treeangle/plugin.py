"""
    PUBLIC: TreeAnglePlugin(iface)

    treeangle plugin controller for joining lower level logic with QGIS 

"""

from __future__ import annotations

from pathlib import Path
from dataclasses import replace 
from enum import Enum 
from typing import TypeVar 

from qgis.PyQt.QtCore import QStandardPaths, Qt
from qgis.PyQt.QtGui import QIcon

try:
    # Qt 6
    from qgis.PyQt.QtGui import QAction
except ImportError:
    # Qt 5
    from qgis.PyQt.QtWidgets import QAction

from qgis.PyQt.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QInputDialog,
    QLabel,
    QMessageBox
)

from qgis.core import (
    Qgis,
    QgsCoordinateTransform,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
    QgsSettings,
    QgsFeature, 
    QgsFeatureRequest
)

from .damage_classes import (
    DamageClass,
    DamageClassStore,
    AttributeForm,
    Confidence,
    Exposure, 
    GroundType, 
    Health, 
    TreeType, 
    display_name
)
from .frontend import (
    CaptureTool,
    EditTool,
    FormDialog,
    TreeDock, 
    ExportDialog
)
from .export import export_training_pairs
from .geometry import measure
from .landmarks import TreePose
from .review import import_review
from .selection import KiteSelectionTool
from .layers import (
    RasterSource,
    add_feature_now,
    create_kite_feature,
    delete_feature_now,
    fall_vector_path,
    is_fall_vector,
    is_kite,
    layer_storage_path,
    open_fall_vectors,
    open_layer,
    source_from,
    synchronize,
    upsert_fall_vector,
    apply_annotation_values, 
    points_from
) 

EnumValue = TypeVar(
    "EnumValue",
    bound=Enum,
)

EXPOSURE_SETTING_KEY = "treeangle/current_exposure"
CONFIDENCE_SETTING_KEY = "treeangle/current_confidence"
TREE_TYPE_SETTING_KEY = "treeangle/current_tree_type"
GROUND_TYPE_SETTING_KEY = "treeangle/current_ground_type"
HEALTH_SETTING_KEY = "treeangle/current_health"

def _exec_dialog(dialog: QDialog) -> bool:
    """run a dialog under either Qt 5 or Qt 6"""

    execute = getattr(dialog, "exec", None)

    if execute is None:
        execute = dialog.exec_

    return bool(execute())

class TreeAnglePlugin:

    """ treeangle plugin interface """
    def __init__(self, iface) -> None: 

        self.iface = iface 

        self._watched_annotation_layer = None
        self.canvas = iface.mapCanvas()
        self.toolbar = None
        self.actions: list[QAction] = [] 
        self.attribute_toolbar = None 

        # layers 
        self.annotation_layer = None 
        self.fall_vector_layer = None 

        # tools 
        self.capture_tool = None 
        self.edit_tool = None 
        self.selection_tool: KiteSelectionTool | None = None
        self.history_dock: TreeDock | None = None 
        self._watched_annotation_layer: QgsVectorLayer | None = None 
        self.exposure_dropdown: QComboBox | None = None
        self.confidence_dropdown: QComboBox | None = None
        self.tree_type_dropdown: QComboBox | None = None
        self.ground_type_dropdown: QComboBox | None = None
        self.health_dropdown: QComboBox | None = None
        self.apply_fields_action: QAction | None = None

        #actions 
        self.create_action: QAction | None = None 
        self.create_class_action: QAction | None = None 
        self.capture_action: QAction | None = None
        self.edit_action: QAction | None = None 
        self.apply_class_action: QAction | None = None 
        self.select_action: QAction | None = None  
        self.deselect_action: QAction | None = None
        self.selected_count_label: QLabel | None = None
        self.export_action = None 
        self._export_job = None 
        self._export_dialog = None

        self.edit_class_action = None 
        self.delete_class_action = None 

        #damage classes 
        self.damage_dropdown: QComboBox | None=None 
        self.damage_store = DamageClassStore()

        #treecount
        self.tree_count_label = None 
        
    def initGui(self) -> None: 

        # create toolbar 
        self.toolbar = self.iface.addToolBar("TreeAngle")
        self.toolbar.setObjectName("TreeAngleTools")
        
        self.attribute_toolbar = self.iface.addToolBar(
                "KITE ATTRIBUTES"
                )
        self.attribute_toolbar.setObjectName(
                "TreeAngleAttributeTools"
                ) 

        self._place_toolbars()
        self.iface.initializationCompleted.connect(self._place_toolbars)

        # add actions  
        #=============================================#
        # open or create GPKG to store annotations
        self.initGPKGCreation()
        # open or create damage class to store
        # damage attributes across multiple annotations 
        self.initDamageClasses()
        # create new kites for annotated trees 
        self.initAnnotator() 
        # open editer to change existing points 
        self.initEditor() 
        # open editor to select kites 
        self.initSelector() 
        # 

        self._create_action("BROWSE CENTERED CROPS", self.show_crop_browser)
        self.export_action = self._create_action(
                "EXPORT KITES",
                self.show_export_dialog
                )
        self._create_action("IMPORT ROBOFLOW REVIEW", self.import_roboflow_review)

        self.initAnnotationFields()
        #=============================================#

        self.tree_count_label = QLabel(
            "Trees: 0",
            self.toolbar,
        )
        self.tree_count_label.setContentsMargins(
            8,
            0,
            3,
            0,
        )
        self.toolbar.addWidget(
            self.tree_count_label
        )
       
        # create tree history dock
        self.history_dock = TreeDock(
            self.iface.mainWindow()
        )
        
        # connect dock with click_to_reveal
        self.history_dock.feature_clicked.connect(
                self._select_tree_from_history
                ) 
        #add to iface
        self.iface.addDockWidget(
            Qt.DockWidgetArea.RightDockWidgetArea,
            self.history_dock,
        )

        history_action = self.history_dock.toggleViewAction()
        history_action.setText("HISTORY")
        self.toolbar.addAction(history_action)
        self.history_dock.show()
    
    def _place_toolbars(self) -> None:
        window = self.iface.mainWindow()
        bottom = Qt.ToolBarArea.BottomToolBarArea
        # bottom rows are added from the status bar toward the map
        window.addToolBar(bottom, self.attribute_toolbar)
        window.addToolBarBreak(bottom)
        window.addToolBar(bottom, self.toolbar)

    def initAnnotationFields(self) -> None: 
        """ceate optional batch/capture attribute dropdowns."""
        
        toolbar = self.attribute_toolbar
        if toolbar is None: 
            return 

        self.exposure_dropdown = (
            self._add_optional_enum_dropdown(
                toolbar,
                "exposure:",
                Exposure,
                EXPOSURE_SETTING_KEY,
            )
        )

        self.confidence_dropdown = (
            self._add_optional_enum_dropdown( 
                toolbar,
                "confidence:",
                Confidence,
                CONFIDENCE_SETTING_KEY,
            )
        )

        self.tree_type_dropdown = (
            self._add_optional_enum_dropdown( 
                toolbar, 
                "tree:",
                TreeType,
                TREE_TYPE_SETTING_KEY,
            )
        )

        self.ground_type_dropdown = (
            self._add_optional_enum_dropdown(
                toolbar,
                "ground:",
                GroundType,
                GROUND_TYPE_SETTING_KEY,
            )
        )

        self.health_dropdown = (
            self._add_optional_enum_dropdown(
                toolbar,
                "health:",
                Health,
                HEALTH_SETTING_KEY,
            )
        )

        self.apply_fields_action = QAction(
                "APPLY FIELDS",
                self.iface.mainWindow()
                )

        self.apply_fields_action.triggered.connect(self.apply_fields_to_selection)
        
        toolbar.addAction(self.apply_fields_action)

        self.iface.addPluginToVectorMenu(
                "&TreeAngle", 
                self.apply_fields_action
                )
        self.actions.append(self.apply_fields_action)


    def initSelector(self) -> None:
        self.selection_tool = KiteSelectionTool(self.canvas)
        self.select_action = self._create_action(
            "SELECT KITES", self.activate_selection, checkable=True,
        )
        self.select_action.setToolTip("Click a kite to toggle it. Drag a rectangle to add kites.")
        self.selection_tool.setAction(self.select_action)
        self.deselect_action = self._create_action("DESELECT ALL KITES", self.selection_tool.clear_selection)
        self.selected_count_label = QLabel(self.toolbar)
        self.selected_count_label.setContentsMargins(5, 0, 5, 0)
        self.selected_count_label.setToolTip("Selected kites on the active layer")
        self.toolbar.addWidget(self.selected_count_label)
        self.selection_tool.count_changed.connect(self._show_selection_count)
        self.iface.currentLayerChanged.connect(self.selection_tool.set_layer)
        self.selection_tool.set_layer(self.iface.activeLayer())

    def _show_selection_count(self, count: int) -> None:
        self.selected_count_label.setText(f"Selected kites: {count}")
        self.deselect_action.setEnabled(count > 0)

    def initAnnotator(self) -> None: 
        self.capture_action = self._create_action(
                "ANNOTATE",
                self.activate_capture, 
                checkable=True
                )
    def initGPKGCreation(self) -> None: 
        self.create_action = self._create_action(
                "OPEN GPKG",
                self.create_annotation_layer
                )
    def initDamageClasses(self) -> None: 

        if self.toolbar is None: 
            return 

        self.create_class_action = self._create_action(
                "CREATE CLASS",
                self.create_damage_class 
                ) 
        self.damage_dropdown = QComboBox(self.toolbar)
        self.damage_dropdown.setMinimumContentsLength(10) 
        self.damage_dropdown.setMaximumWidth(130)
        self.damage_dropdown.setToolTip(
                "the name of the damage class and "
                "the values copied to each new annotated treekite"
                )
        self.damage_dropdown.currentIndexChanged.connect(
                self._damage_class_selected
                )
        self.toolbar.addWidget(self.damage_dropdown)
        self._refresh_damage_dropdown() 

        self.edit_class_action = self._create_action(
                "EDIT CLASS",
                self.edit_damage_class,
                ) 
        self.delete_class_action = self._create_action(
                "DELETE CLASS",
                self.delete_damage_class
                )

        self.apply_class_action = self._create_action(
            "APPLY CLASS",
            self.apply_active_class_to_selection,
                )

    def initEditor(self) -> None: 
        self.edit_action = self._create_action(
                "EDIT POINTS",
                self.activate_edit, 
                checkable=True 
                )  

    def unload(self) -> None: 
        """ removes menu items """
        self.iface.initializationCompleted.disconnect(self._place_toolbars)
        if self._export_dialog is not None:
            self._export_dialog.reject()
        job = self._export_job

        if job is not None and not job.done:
            try:
                job.finished.disconnect(self._export_finished)
            except (TypeError, RuntimeError):
                pass

            job.cancel()

        self._export_job = None

        if self.selection_tool is not None:
            self.iface.currentLayerChanged.disconnect(self.selection_tool.set_layer)
            if self.canvas.mapTool() is self.selection_tool:
                self.canvas.unsetMapTool(self.selection_tool)
            self.selection_tool.clean_up()
            self.selection_tool = None

        if (
                self.capture_tool 
                and self.canvas.mapTool()
                is self.capture_tool
                ): self.canvas.unsetMapTool(self.capture_tool)

        if (
                self.edit_tool 
         and self.canvas.mapTool()
                is self.edit_tool
                ): self.canvas.unsetMapTool(self.edit_tool )

        if self.capture_tool: 
            self.capture_tool.clean_up()

        if self.edit_tool: 
            self.edit_tool.clean_up()
        
        for action in self.actions: 
            self.iface.removePluginVectorMenu("&TreeAngle", action)
            if self.toolbar: 
                self.toolbar.removeAction(action)
            if self.attribute_toolbar is not None: 
                self.attribute_toolbar.removeAction(action)
        
        if self.toolbar is not None: 
            self.iface.mainWindow().removeToolBar(self.toolbar)
            self.toolbar.deleteLater() 
            self.toolbar = None 

        if self.attribute_toolbar is not None:
            self.iface.mainWindow().removeToolBar(self.attribute_toolbar)
            self.attribute_toolbar.deleteLater()
            self.attribute_toolbar = None 
        
        if self.history_dock is not None:
            self.iface.removeDockWidget(
                self.history_dock
                )

            self.history_dock.deleteLater()
            self.history_dock = None
        
        self.actions.clear()

        watched = self._watched_annotation_layer

        if watched is not None:
            watched.willBeDeleted.disconnect(self._annotation_layer_removed)
            try:
                watched.featureAdded.disconnect(
                    self._feature_count_changed
                )
            except (TypeError, RuntimeError):
                pass

            try:
                watched.featureDeleted.disconnect(
                    self._annotation_feature_deleted
                )
            except (TypeError, RuntimeError):
                pass

        self._watched_annotation_layer = None

    def _create_action(
        self,
        text,
        callback,
        *,
        checkable=False,
        icon=None,
    ):
        action = QAction(
            text,
            self.iface.mainWindow(),
        )
        action.setCheckable(checkable)
        action.triggered.connect(callback)

        self.iface.addPluginToVectorMenu(
            "&TreeAngle",
            action,
        )

        if self.toolbar is not None:
            self.toolbar.addAction(action)

        self.actions.append(action)
        return action

    def import_roboflow_review(self, _checked=False):
        layer = self._current_annotation_layer()
        if layer is None:
            self._message("SELECT THE TREEANGLE KITE LAYER TO UPDATE", error=True)
            return
        parent = self.iface.mainWindow()
        manifest, _ = QFileDialog.getOpenFileName(
            parent, "Original TreeAngle crop run • choose manifest.json",
            str(self._default_output_directory()), "TreeAngle crop manifest (manifest.json)")
        if not manifest:
            return
        reviewed = QFileDialog.getExistingDirectory(
            parent, "Extracted Roboflow COCO Keypoint dataset or split • original-size images",
            str(Path(manifest).parent))
        if not reviewed:
            return
        output = QFileDialog.getExistingDirectory(
            parent, f"Save a new reviewed copy of {layer.name()} in this folder",
            str(Path(manifest).parent.parent))
        if not output:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            result = import_review(layer, manifest, reviewed, output)
            kites = open_layer(str(result["kites"]), layer.crs(), source_from(layer))
            vectors = open_fall_vectors(result["vectors"], layer.crs())
        except Exception as error:
            self._message(f"REVIEW IMPORT FAILED. {error}", error=True)
            return
        finally:
            QApplication.restoreOverrideCursor()
        for tool in (self.capture_tool, self.edit_tool):
            if tool is not None and self.canvas.mapTool() is tool:
                self.canvas.unsetMapTool(tool)
        name = result["kites"].parent.name
        kites.setName(f"{name} kites")
        vectors.setName(f"{name} fall vectors")
        project = QgsProject.instance()
        project.addMapLayer(vectors)
        project.addMapLayer(kites)
        self.fall_vector_layer = vectors
        self._set_annotation_layer(kites)
        self.iface.setActiveLayer(kites)
        ExportDialog.select_reviewed_layer(kites)
        self._message(f"{result['images']} reviewed images. {result['added']} added trees, "
                      f"{result['corrected']} corrected, {result['ambiguous']} ambiguous boxes kept separate. "
                      f"{result['total']} trees in {result['kites']}")

    def show_crop_browser(self, _checked=False):
        self.show_export_dialog(browse=True)

    def show_export_dialog(self, _checked=False, *, browse=False):
        busy = self._export_job is not None and not self._export_job.done
        if busy and not browse:
            self._message("AN EXPORT IS ALREADY RUNNING")
            return

        if self._export_dialog is None:
            try:
                self._export_dialog = ExportDialog(self.iface, self.annotation_layer)
            except Exception as error:
                self._message(f"COULD NOT OPEN CROP SETTINGS: {error}", error=True)
                return
            self._export_dialog.finished.connect(self._export_dialog_finished)
        dialog = self._export_dialog
        if busy:
            dialog.run_button.setEnabled(False)
        if browse:
            if dialog.browser is None:
                dialog.mode.setCurrentIndex(dialog.mode.findData("fixed"))
            dialog.open_crop_browser()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _export_dialog_finished(self, result):
        dialog = self._export_dialog
        self._export_dialog = None
        dialog.deleteLater()
        if result != QDialog.DialogCode.Accepted or dialog.options is None:
            return
        try:
            self._export_job = export_training_pairs(self.iface, dialog.options)

            self._export_job.finished.connect(
                self._export_finished
            )

            if self.export_action is not None:
                self.export_action.setEnabled(False)

        except Exception as error:
            self._message(
                f"could not start export: {error}",
                error=True,
            )

    def _export_finished(self, result):
        self._export_job = None
        if self._export_dialog is not None:
            dialog = self._export_dialog
            dialog.run_button.setEnabled(dialog.raster.count() > 0 and dialog.kites.count() > 0)

        if self.export_action is not None:
            self.export_action.setEnabled(True)

        if result["cancelled"]:
            status = "export cancelled"
        elif not result["finalized"] or result["failed"]:
            status = "export incomplete"
        else:
            status = "export finished"

        message = (
            f"{status}: "
            f"{result['exported']} crops, {result['png_images']} training PNGs, "
            f"{result['failed']} errors.\n"
            f"output: {result['output_dir']}"
        )
        if result.get("split_counts"):
            message += "\n" + ", ".join(
                f"{split} {result['split_crop_counts'][split]} originals / {count} orientations"
                for split, count in result["split_counts"].items())
        if result.get("filtered"):
            message += f"\n{result['filtered']} crops excluded by split rules. See manifest.json for details."

        if result["errors"]:
            message += (
                f"\nfirst error: "
                f"{result['errors'][0]['error']}"
            )

        self._message(
            message,
            error=result["failed"] > 0,
        ) 

    def create_damage_class(
        self,
        _checked: bool = False,
    ) -> DamageClass | None:
        dialog = FormDialog(
            self.iface.mainWindow(),
            template=self.damage_store.active_class,
        )

        if not _exec_dialog(dialog):
            return None

        damage_class = dialog.result_data()

        try:
            self.damage_store.add(
                damage_class,
                make_active=True,
            )
        except ValueError as error:
            self._message(
                str(error),
                error=True,
            )
            return None

        self._refresh_damage_dropdown()
        self._message(f"damage_class: {damage_class.name} is now active ")
        return damage_class 

    def edit_damage_class(
            self, 
            _checked: bool = False, 
            ) -> DamageClass | None: 
        active = self.damage_store.active_class 
        if active is None: 
            self._message(
                    "select a damage class to edit",
                    error = True 
                    )  
            return None 
        dialog = FormDialog(
                self.iface.mainWindow(), 
                template=active, 
                edit_existing=True, 
                ) 
        if not _exec_dialog(dialog): 
            return None 

        edited_class = dialog.result_data()

        try: 
            self.damage_store.update(edited_class)
        except ValueError as error: 
            self._message(
                    str(error), 
                    error=True
                    )
            return None 

        self._refresh_damage_dropdown() 

        self._message(
                f"damage class '{edited_class.name}' updated"
                "existing tree annotations were not changed"
                )
        return edited_class 
    
    def activate_selection(self, checked: bool = True) -> None:
        if not checked:
            if self.canvas.mapTool() is self.selection_tool:
                self.canvas.unsetMapTool(self.selection_tool)
            return

        layer = self._current_annotation_layer()

        if layer is None:
            self._set_checked(self.select_action, False)
            self._message("OPEN OR SELECT A TREEANGLE KITE LAYER FIRST", error=True)
            return

        self._set_annotation_layer(layer)
        self.iface.setActiveLayer(layer)
        self.canvas.setMapTool(self.selection_tool)
        self._message("Click a kite to select or deselect it. Drag a rectangle to add kites.")

    def apply_active_class_to_selection(self, _checked: bool = False) -> None: 
        """ apply the class and selected optional values """

        layer = self._current_annotation_layer()
        damage_class = self.damage_store.active_class 
        
        if layer is None: 
            self._message("select a kite annotation layer first", error=True)
            return 

        if damage_class is None: 
            self._message("choose a damage class first", error=True)
            return 

        feature_ids = [
                int(feature_id)
                for feature_id in layer.selectedFeatureIds()
                ] 

        if not feature_ids: 
            self._message("select one or more kites first.", error=True)
            return 
        try: 
            changed = apply_annotation_values(
                    layer, 
                    feature_ids, 
                    damage_class, 
                    exposure=self._selected_enum(
                        self.exposure_dropdown, 
                        Exposure
                        ), 
                    confidence=self._selected_enum(
                        self.confidence_dropdown, 
                        Confidence,
                        ),
                    tree_type=self._selected_enum(
                        self.tree_type_dropdown, 
                        TreeType
                        ), 
                    ground_type=self._selected_enum(
                        self.ground_type_dropdown, 
                        GroundType
                        ), 
                    health = self._selected_enum(
                        self.health_dropdown, 
                        Health
                        ),
                    ) 

            vector_layer = self._ensure_fall_vector_layer(layer)

            request = QgsFeatureRequest().setFilterFids(feature_ids)
            iterator = layer.getFeatures(request)
            feature = QgsFeature()

            try:
                while iterator.nextFeature(feature):
                    upsert_fall_vector(
                        vector_layer,
                        feature,
                        points_from(feature),
                    )
                    feature = QgsFeature()
            finally:
                iterator.close()

        except (ValueError, RuntimeError) as error: 
            self._message(str(error), error=True)
            return 

        layer.selectByIds(feature_ids)
        self._refresh_tree_history()
        self._message(
                f"applied  '{damage_class.name}' to {changed} selected tree(s)"
                )
        

    def delete_damage_class(
            self, 
            _checked: bool = False
            ) -> None: 
        active = self.damage_store.active_class 

        if active is None: 
            self._message(
                    "select a damage class to delete", 
                    error=True
                    )
            return 

        standard_button = getattr(
                QMessageBox, 
                "StandardButton", 
                QMessageBox
                )
        confirmation = QMessageBox(
                self.iface.mainWindow()
                )
        confirmation.setWindowTitle(
                "DELETE DAMAGE CLASS "
                )
        confirmation.setText(
                f"delete damage class '{active.name}'?"
                )
        confirmation.setInformativeText(
                "existing tree annotations will keep their copied "
                "damage values"
                )
        delete_button = confirmation.addButton(
                standard_button.Yes
                )

        confirmation.addButton(
                standard_button.Cancel
                ) 

        _exec_dialog(confirmation)

        if confirmation.clickedButton() is not delete_button: 
            return 

        try: 
            self.damage_store.delete(
                    active.class_id
                    )
        except ValueError as error: 
            self._message(
                    str(error), 
                    error=True
                    ) 
            return 

        self._refresh_damage_dropdown() 
        self._message(
                f"damage class '{active.name}' deleted "
                "existing annotations were not changed"
                )
        
    def _refresh_damage_dropdown(self) -> None: 
        dropdown = self.damage_dropdown 
        if dropdown is None: 
            return 

        dropdown.blockSignals(True)
        dropdown.clear()

        if not self.damage_store.classes: 
            dropdown.addItem("none selected", "")

        else: 
            for damage_class in self.damage_store.classes: 
                # add each existing class to dropdown 
                dropdown.addItem(damage_class.name, damage_class.class_id)

            active = self.damage_store.active_class 
            if active: 
                index = dropdown.findData(active.class_id)
                if index >= 0: 
                    dropdown.setCurrentIndex(index)

        dropdown.blockSignals(False)
    
    def _damage_class_selected(self, index: int) -> None: 

        if self.damage_dropdown is None or index < 0:
            return 

        class_id = str(self.damage_dropdown.itemData(index) or "")
        try: 
            self.damage_store.set_active(class_id)
        except ValueError as e: 
            self._message(str(e), error=True)
            self._refresh_damage_dropdown()
            return 
        active = self.damage_store.active_class 
        if active: 
            self._message(f"damage_class: '{active.name}' is active")


    def create_annotation_layer(self, _checked: bool = False) -> QgsVectorLayer | None: 
        raster = self._choose_reference_raster()
        if raster is None: 
            self._message("load or select raster first", error=True)
            return None 
        
        def_dir = self._default_output_directory()
        path, _ = QFileDialog.getSaveFileName(
                self.iface.mainWindow(), 
                "create or open TreeAngle gpkg ", 
                str(def_dir / "fallen_kites_01.gpkg"),
                "GeoPackage (*.gpkg)",
                )
        if not path: 
            return None 
        if not path.lower().endswith(".gpkg"):
            path += ".gpkg"

        source = RasterSource(
                layer_id=raster.id(), 
                name=raster.name(), 
                uri=raster.source(), 
                crs_authid=raster.crs().authid(), 
                )
        vector_path = fall_vector_path(path)
        try: 
            layer = open_layer(path, raster.crs(), source)
            vector_layer = open_fall_vectors(vector_path, raster.crs())
            synchronize(layer,vector_layer)
        except (ValueError, RuntimeError) as error: 
            self._message(str(error), error=True)
            return None 

        project = QgsProject.instance()
        if project.mapLayer(layer.id()) is None: 
            project.addMapLayer(layer)
        if project.mapLayer(vector_layer.id()) is None: 
            project.addMapLayer(vector_layer)

        layer.setCustomProperty(
                "treeangle/fall_vector_path", 
                str(vector_path)
                )
        vector_layer.setCustomProperty(
                "treeangle/annotation_path", 
                str(Path(path).expanduser().resolve()), 
                )

        self._set_annotation_layer(layer)
        self.fall_vector_layer = vector_layer 
        self.iface.setActiveLayer(layer)
            
        return layer 
    
    def apply_fields_to_selection(
            self, 
            _checked: bool = False, 
            ) -> None: 

        """ update optional fields without changing damage classes"""

        layer = self._current_annotation_layer()

        if layer is None: 
            self._message(
                    "select a kite layer first", 
                    error=True
                    )
            return 

        feature_ids = [
                int(feature_id)
                for feature_id in layer.selectedFeatureIds()
                ]
        if not feature_ids: 
            self._message(
                    "select one or more kites first", 
                    error=True
                    ) 
            return 

        exposure = self._selected_enum(
            self.exposure_dropdown,
            Exposure,
        )
        confidence = self._selected_enum(
            self.confidence_dropdown,
            Confidence,
        )
        tree_type = self._selected_enum(
            self.tree_type_dropdown,
            TreeType,
        )
        ground_type = self._selected_enum(
            self.ground_type_dropdown,
            GroundType,
        )
        health = self._selected_enum(
            self.health_dropdown,
            Health,
        )

        if all(
            value is None
            for value in (
                exposure,
                confidence,
                tree_type,
                ground_type,
                health,
            )
        ):
            self._message(
                    "every field is set to 'KEEP': nothing to apply", 
                    error=True
                    )
            return 

        try:
            changed = apply_annotation_values(
                    layer,
                    feature_ids,
                    exposure=exposure,
                    confidence=confidence,
                    tree_type=tree_type,
                    ground_type=ground_type,
                    health=health,
                )
        except (ValueError, RuntimeError) as error:
                self._message(
                    str(error),
                    error=True,
                )
                return

        layer.selectByIds(feature_ids)
        self._refresh_tree_history()

        self._message(
                f"updated fields on {changed} selected tree(s)"
                )

    def activate_capture(
        self,
        checked: bool = True,
    ) -> None:
        if not checked:
            if (
                self.capture_tool is not None
                and self.canvas.mapTool()
                is self.capture_tool
            ):
                self.canvas.unsetMapTool(
                    self.capture_tool
                )
            return

        if self.damage_store.active_class is None:
            if self.create_damage_class() is None:
                self._set_checked(
                    self.capture_action,
                    False,
                )
                return

        layer = (
            self._current_annotation_layer()
            or self.create_annotation_layer()
        )

        if layer is None:
            self._set_checked(
                self.capture_action,
                False,
            )
            return

        self._set_annotation_layer(layer)

        try:
            self.fall_vector_layer = (
                self._ensure_fall_vector_layer(layer)
            )
        except (ValueError, RuntimeError) as error:
            self._set_checked(
                self.capture_action,
                False,
            )
            self._message(
                str(error),
                error=True,
            )
            return

        if self.capture_tool is None:
            self.capture_tool = CaptureTool(
                self.canvas
            )
            self.capture_tool.hint.connect(self.iface.statusBarIface().showMessage)
            self.capture_tool.capture_complete.connect(
                self._finish_capture
            )

            if self.capture_action is not None:
                self.capture_tool.setAction(
                    self.capture_action
                )

        # This must be outside the creation block.
        self.canvas.setMapTool(
            self.capture_tool
        )
        self._set_checked(
            self.capture_action,
            True,
        )
        self._set_checked(
            self.edit_action,
            False,
        )

        active = self.damage_store.active_class
        class_name = (
            active.name
            if active is not None
            else "none"
        )

        self._message(
                f"damage_class '{class_name}' "
                "Click base, tip, left, right. Shift+click obscured, S skips a point, Enter finishes with a box."
                )

    def activate_edit(self, checked: bool = True) -> None: 
        if not checked and self.edit_tool is not None: 
            if self.canvas.mapTool() is self.edit_tool: 
                self.canvas.unsetMapTool(self.edit_tool)
            return 

        layer = self._current_annotation_layer()
        if layer is None: 
            self._set_checked(self.edit_action, False)
            self._message("select layer first", error=True)
            return 
        
        self._set_annotation_layer(layer)
        try: 
            vector_layer = self._ensure_fall_vector_layer(layer)

        except (ValueError, RuntimeError) as error:
            self._set_checked(self.edit_action, False)
            self._message(str(error), error=True)
            return

        if self.edit_tool is not None and (
            self.edit_tool.target_layer is not layer
            or self.edit_tool.fallvec_layer is not vector_layer
        ):
            self.edit_tool.clean_up()
            self.edit_tool = None
        if self.edit_tool is None:
            self.edit_tool = EditTool(
                self.canvas,
                layer,
                vector_layer,
                self._message,
            )
            self.edit_tool.edit_complete.connect(
                    self._refresh_tree_history
                    )
            if self.edit_action:
                self.edit_tool.setAction(self.edit_action)

        self.canvas.setMapTool(self.edit_tool)
        self._set_checked(self.edit_action, True)
        self._set_checked(self.capture_action, False)
        self._message("Drag a landmark, or select a tree and press 1–4 to place or clear a role. B edits the detection box.")
    
    def _finish_capture(self, map_points) -> None: 
        layer = self.annotation_layer 
        active_class = self._class_for_capture() 

        if layer is None or not is_kite(layer): 
            self._message("layer no longer available.", error=True)
            return 
        if active_class is None: 
            self._message("select or create damage class before annotating.", error=True)
            return 
        if not isinstance(map_points, TreePose) and len(map_points) != 4:
            self._message("four capture points are expected.", error=True)
            return 
        
        try: 
            vector_layer = self._ensure_fall_vector_layer(layer)
            transform = QgsCoordinateTransform(
                    self.canvas.mapSettings().destinationCrs(), 
                    layer.crs(), 
                    QgsProject.instance().transformContext(), 
                    )
            captured = map_points if isinstance(map_points, TreePose) else TreePose(tuple(map_points), (2, 2, 2, 2))
            pose = captured.transformed(transform)
            layer_points = pose.points
            metrics = measure(*layer_points, layer.crs(), explicit_box=pose.box is not None)
        except Exception as error: 
            self._message(str(error), error=True)
            return 

        feature_id = None
        try:
            feature = create_kite_feature(layer, layer_points, metrics, active_class, source_from(layer), pose=pose)
            feature_id = add_feature_now(layer, feature)
            upsert_fall_vector(vector_layer, feature, layer_points)
        except(ValueError, RuntimeError) as e:
            rollback_error = None 
            if feature_id is not None: 
                try: 
                    delete_feature_now(layer, feature_id)
                except RuntimeError as rollback: 
                    rollback_error = rollback 
            detail = str(e)
            if rollback_error is not None: 
                detail += f"; rollback also failed: {rollback_error}"
            self._message(detail, error=True)
            return  

        layer.selectByIds([feature_id])
        self._message(f"saved '{active_class.name}'")
        self._refresh_tree_count()
        self._refresh_tree_history()

    def _ensure_fall_vector_layer(
        self,
        annotation_layer: QgsVectorLayer,
    ) -> QgsVectorLayer:
        vector_path = fall_vector_path(annotation_layer)
        current = self.fall_vector_layer
        if is_fall_vector(current):
            try:
                if layer_storage_path(current) == vector_path:
                    return current
            except ValueError:
                pass

        vector_layer = None
        for candidate in QgsProject.instance().mapLayers().values():
            if not is_fall_vector(candidate):
                continue
            try:
                if layer_storage_path(candidate) == vector_path:
                    vector_layer = candidate
                    break
            except ValueError:
                continue
        if vector_layer is None:
            vector_layer = open_fall_vectors(
                vector_path,
                annotation_layer.crs(),
            )
            QgsProject.instance().addMapLayer(vector_layer)

        synchronize(annotation_layer, vector_layer)
        annotation_layer.setCustomProperty("treeangle/fall_vector_path", str(vector_path))
        vector_layer.setCustomProperty(
            "treeangle/annotation_path",
            str(layer_storage_path(annotation_layer)),
        )
        self.fall_vector_layer = vector_layer
        return vector_layer

    def _current_annotation_layer(self) -> QgsVectorLayer | None:
        active = self.iface.activeLayer()
        if is_kite(active):
            return active
        if is_kite(self.annotation_layer):
            return self.annotation_layer

        candidates = [
            layer
            for layer in QgsProject.instance().mapLayers().values()
            if is_kite(layer)
        ]
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            names = [layer.name() for layer in candidates]
            name, accepted = QInputDialog.getItem(
                self.iface.mainWindow(),
                "choose layer",
                "annotate layer:",
                names,
                0,
                False,
            )
            if accepted:
                return candidates[names.index(name)]
        return None

    def _choose_reference_raster(self) -> QgsRasterLayer | None:
        active = self.iface.activeLayer()
        if isinstance(active, QgsRasterLayer) and active.isValid():
            return active
        rasters = [
            layer
            for layer in QgsProject.instance().mapLayers().values()
            if isinstance(layer, QgsRasterLayer) and layer.isValid()
        ]
        if len(rasters) == 1:
            return rasters[0]
        if len(rasters) > 1:
            names = [layer.name() for layer in rasters]
            name, accepted = QInputDialog.getItem(
                self.iface.mainWindow(),
                "choose reference raster",
                "raster CRS and provenance source:",
                names,
                0,
                False,
            )
            if accepted:
                return rasters[names.index(name)]
        return None

    @staticmethod
    def _default_output_directory() -> Path:
        project_path = QgsProject.instance().fileName()
        if project_path:
            return Path(project_path).resolve().parent
        location_type = getattr(
                QStandardPaths, 
                "StandardLocation", 
                QStandardPaths,
                )
        documents = QStandardPaths.writableLocation(
            location_type.DocumentsLocation
        )
        return Path(documents)

    @staticmethod
    def _set_checked(action: QAction | None, checked: bool) -> None:
        if action is not None:
            action.setChecked(checked)

    def _message(self, text: str, error: bool = False) -> None:
        self.iface.messageBar().pushMessage(
            "TreeAngle",
            text,
            level=(
                Qgis.MessageLevel.Critical
                if error
                else Qgis.MessageLevel.Info
            ),
            duration=8 if error else 5,
        )

    def _set_annotation_layer(
        self,
        layer: QgsVectorLayer,
    ) -> None:
        previous = self._watched_annotation_layer

        if previous is not None and previous is not layer:
            previous.willBeDeleted.disconnect(self._annotation_layer_removed)
            try:
                previous.featureAdded.disconnect(
                    self._feature_count_changed
                )
            except (TypeError, RuntimeError):
                pass

            try:
                previous.featureDeleted.disconnect(
                    self._annotation_feature_deleted
                )
            except (TypeError, RuntimeError):
                pass

        self.annotation_layer = layer 

        if previous is not layer:
            layer.willBeDeleted.connect(self._annotation_layer_removed)
            layer.featureAdded.connect(
                self._feature_count_changed
            )
            layer.featureDeleted.connect(
                self._annotation_feature_deleted
            )
            self._watched_annotation_layer = layer

        self._refresh_tree_count()

        if self.history_dock is not None: 
            self.history_dock.set_layer(layer)

    def _annotation_layer_removed(self) -> None:
        self._watched_annotation_layer = None
        self.annotation_layer = None
        self._refresh_tree_count()
        if self.history_dock is not None:
            self.history_dock.set_layer(None)

    def _feature_count_changed(
        self,
        _feature_id=None,
    ) -> None:
        self._refresh_tree_count()
        self._refresh_tree_history()
    
    def _feature_values_changed(
            self, 
            *_args, 
            ) -> None: 
        self._refresh_tree_history()


    def _annotation_feature_deleted(
        self,
        _feature_id=None,
    ) -> None:
        self._refresh_tree_count()
        self._refresh_tree_history()
        layer = self.annotation_layer
        vector_layer = self.fall_vector_layer

        if (
            layer is None
            or vector_layer is None
            or not is_kite(layer)
            or not is_fall_vector(vector_layer)
        ):
            return

        try:
            synchronize(
                layer,
                vector_layer,
            )
        except (ValueError, RuntimeError) as error:
            self._message(
                "tree was deleted, but fall-vector "
                f"synchronization failed: {error}",
                error=True,
            )


    def _refresh_tree_count(self) -> None:
        if self.tree_count_label is None:
            return

        layer = self.annotation_layer

        count = (
            max(0, int(layer.featureCount()))
            if layer is not None and is_kite(layer)
            else 0
        )

        self.tree_count_label.setText(
            f"Trees: {count}"
        ) 

    def _refresh_tree_history(
        self,
        *_unused,
    ) -> None:
        if self.history_dock is not None:
            self.history_dock.refresh()

    def _add_optional_enum_dropdown(
        self,
        target_toolbar,
        label_text: str,
        enum_type: type[EnumValue],
        setting_key: str,
    ) -> QComboBox:
        """add a toolbar dropdown whose KEEP value means no update."""

        label = QLabel(
            label_text,
            target_toolbar,
        )
        label.setContentsMargins(5, 0, 1, 0)
        target_toolbar.addWidget(label)

        dropdown = QComboBox(target_toolbar)
        dropdown.setMinimumWidth(70)
        dropdown.setMaximumWidth(105)

        dropdown.addItem(
            "KEEP",
            None,
        )

        for value in enum_type:
            dropdown.addItem(
                display_name(value),
                value,
            )

        dropdown.setToolTip(
            "for existing kites, KEEP preserves the field. "
            "for new kites, KEEP stores 'null'."
        )

        saved_text = str(
            QgsSettings().value(
                setting_key,
                "",
            )
            or ""
        )

        if saved_text:
            try:
                saved_value = enum_type(saved_text)
            except ValueError:
                saved_value = None

            if saved_value is not None:
                index = dropdown.findData(saved_value)

                if index >= 0:
                    dropdown.setCurrentIndex(index)

        dropdown.currentIndexChanged.connect(
            lambda _index, box=dropdown, key=setting_key:
            self._save_optional_dropdown(box, key)
        )

        target_toolbar.addWidget(dropdown)
        return dropdown


    @staticmethod
    def _save_optional_dropdown(
        dropdown: QComboBox,
        setting_key: str,
    ) -> None:
        value = dropdown.currentData()

        stored_value = (
            value.value
            if isinstance(value, Enum)
            else ""
        )

        QgsSettings().setValue(
            setting_key,
            stored_value,
        )


    @staticmethod
    def _selected_enum(
        dropdown: QComboBox | None,
        enum_type: type[EnumValue],
    ) -> EnumValue | None:
        if dropdown is None:
            return None

        value = dropdown.currentData()

        if isinstance(value, enum_type):
            return value

        return None  

    def _class_for_capture(self) -> DamageClass | None:
        """create a temporary class snapshot for one new kite """

        active = self.damage_store.active_class

        if active is None:
            return None

        class_attributes = active.attributes

        exposure = self._selected_enum(
            self.exposure_dropdown,
            Exposure,
        )
        confidence = self._selected_enum(
            self.confidence_dropdown,
            Confidence,
        )
        tree_type = self._selected_enum(
            self.tree_type_dropdown,
            TreeType,
        )
        ground_type = self._selected_enum(
            self.ground_type_dropdown,
            GroundType,
        )
        health = self._selected_enum(
            self.health_dropdown,
            Health,
        )

        capture_attributes = AttributeForm(
            annotator=class_attributes.annotator,
            failure_mode=class_attributes.failure_mode,
            branch_loss=class_attributes.branch_loss,
            intactness=class_attributes.intactness,
            notes=class_attributes.notes,

            # KEEP becomes UNKNOWN for a brand-new feature.
            exposure=exposure or Exposure.UNKNOWN,
            confidence=confidence or Confidence.UNKNOWN,
            tree_type=tree_type or TreeType.UNKNOWN,
            ground_type=ground_type or GroundType.UNKNOWN,
            health_of_tree=health or Health.UNKNOWN,
        )

        return replace(
            active,
            attributes=capture_attributes,
        )

    def _select_tree_from_history(self, feature_id: int) -> None: 
        """ select a history entry's kite and center it on map"""

        layer = self.annotation_layer 

        if layer is None or not is_kite(layer): 
            self._message(
                    f"the history annotation layer is not available.",
                    error=True
                    )
            return 

        feature = layer.getFeature(feature_id)

        if not feature.isValid():
            self._message(f"tree feature {feature_id} no longer exists",
            error=True
            )

            self._refresh_tree_history()
            return 
        
        # activate and make the annotation layer visible 
        self.iface.setActiveLayer(layer)
        project = QgsProject.instance() 

        if project is None: 
            return  

        root = project.layerTreeRoot()
        
        if root is None: 
            return 

        layer_node = (
                root.findLayer(layer.id())
                )

        if layer_node is not None: 
            layer_node.setItemVisibilityChecked(True)
        
        # select this kite
        layer.selectByIds([feature_id])

        geometry = feature.geometry() 

        if not geometry.isNull() and not geometry.isEmpty(): 
            center = geometry.boundingBox().center()
            canvas_crs = self.canvas.mapSettings().destinationCrs()

            if layer.crs() != canvas_crs: 
                transform = QgsCoordinateTransform(
                        layer.crs(), 
                        canvas_crs, 
                        project.transformContext()
                        ) 
                center = transform.transform(center)

            # move tree without changing zoom 
            self.canvas.setCenter(center)

        self.canvas.refresh()

