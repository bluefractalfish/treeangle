import csv
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tarfile
from time import monotonic
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from osgeo import gdal
from qgis.PyQt.QtCore import QEventLoop, QEvent, QPoint, QTimer, Qt
from qgis.PyQt.QtGui import QImage, QKeyEvent
from qgis.PyQt.QtTest import QTest
from qgis.PyQt.QtWidgets import QMainWindow, QWidget, QWidgetAction
from qgis.core import QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeature, QgsGeometry, QgsPointXY, QgsProject, QgsRasterLayer, QgsRectangle, QgsVectorLayer
from qgis.gui import QgsMapCanvas, QgsMessageBar

from treeangle.collector import pixel_bbox, pixel_to_world, polygon, world_to_pixel
from treeangle.crop_browser import CropRequest, read_crop
from treeangle.export import ExportOptions, export_training_pairs
from treeangle.frontend import CaptureTool, EditTool, ExportDialog
from treeangle.landmarks import LINK_FIELD, TreePose, value
from treeangle.layers import RasterSource, fall_vector_path, open_fall_vectors, open_layer, save_pose, synchronize
from treeangle.review import import_review
from treeangle.plugin import TreeAnglePlugin
from treeangle.shards import ShardWriter
from treeangle.splits import SPLIT_NAMES, SplitRule, assign_geographic_splits, rotation_angles


class CropExports(unittest.TestCase):
    transform = (500000, 1.1, 0.2, 4600000, 0.15, -1.3)

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.profile = TemporaryDirectory()
        cls.app = QgsApplication([], False, cls.profile.name)
        cls.app.setPrefixPath(os.environ.get("QGIS_PREFIX_PATH", "/usr"), True)
        cls.app.initQgis()

    @classmethod
    def tearDownClass(cls):
        cls.app.exitQgis()
        cls.profile.cleanup()

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.window = QWidget()
        project = QgsProject.instance()
        self.addCleanup(project.removeAllMapLayers)
        path = str(self.directory / "source.tif")
        crs = QgsCoordinateReferenceSystem("EPSG:32611")
        raster = gdal.GetDriverByName("GTiff").Create(path, 246, 72, 4, gdal.GDT_UInt16)
        raster.SetGeoTransform(self.transform)
        raster.SetProjection(crs.toWkt())
        y, x = np.indices((72, 246))
        for n in range(1, 5):
            data = (n * 21 + x * 3 + y * 7) % 237 + 1
            if n < 4:
                data[40:] = 0
            data[20, 20] = 1000 + n
            band = raster.GetRasterBand(n)
            band.SetNoDataValue(0)
            band.SetDescription(f"channel {n}")
            band.WriteArray(data)
        raster = None
        self.raster = project.addMapLayer(QgsRasterLayer(path, "source", "gdal"))
        columns = ["tree_id:string", *(f"p{i}_{a}:double" for i in range(4) for a in "xy")]
        uri = "Polygon?crs=EPSG:32611&field=" + "&field=".join(columns)
        self.kites = project.addMapLayer(QgsVectorLayer(uri, "trees", "memory"))
        self.points = {}
        for name, center in enumerate([20.5, 45.5, 76.5, 106.5, 136.5, 166.5, 196.5, 226.5, 33]):
            bridge = name == 8
            radius = 21.25 if bridge else 4.25
            tree_id = "bridge" if bridge else str(name)
            pixels = [(center - radius, 20.5), (center + radius, 20.5), (center, 18.75), (center, 22.25)]
            points = [pixel_to_world(p, self.transform) for p in pixels]
            self.points[tree_id] = points
            feature = QgsFeature(self.kites.fields())
            feature.setAttributes([tree_id, *(v for p in points for v in p)])
            feature.setGeometry(polygon([points[i] for i in (0, 2, 1, 3, 0)]))
            self.kites.dataProvider().addFeatures([feature])
        self.kites.selectByIds([f.id() for f in self.kites.getFeatures() if f["tree_id"] != "bridge"])
        self.iface = SimpleNamespace(mainWindow=lambda: self.window, activeLayer=lambda: self.kites)
        self.options = ExportOptions(raster_id=self.raster.id(), kite_layer_ids=(self.kites.id(),),
                                     output_parent=str(self.directory), selected=True, padding_fraction=0,
                                     min_padding_pixels=2, stretch="byte")

    def run_job(self, **changes):
        result = []
        loop = QEventLoop()
        job = export_training_pairs(self.iface, replace(self.options, **changes))
        job.finished.connect(result.append)
        job.finished.connect(loop.quit)
        timeout = QTimer()
        timeout.setSingleShot(True)
        timeout.timeout.connect(loop.quit)
        timeout.start(30000)
        loop.exec()
        timeout.stop()
        self.assertTrue(result, "EXPORT TIMED OUT")
        return result[0]

    def export(self, **changes):
        result = self.run_job(**changes)
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["finalized"])
        directory = Path(result["output_dir"])
        self.assertFalse((directory / "INCOMPLETE.txt").exists())
        self.assertFalse((directory / "_pending").exists())
        return directory, json.loads((directory / "manifest.json").read_text())

    def test_partial_kite_geographic_splits_and_single_band_rotations(self):
        directory, manifest = self.export(single_band=4, split_percentages=(50, 25, 25),
                                          png_max_size=9)
        self.assertEqual(manifest["split_crop_counts"], {"train": 4, "validation": 2, "test": 2})
        self.assertEqual(manifest["split_counts"], {"train": 16, "validation": 2, "test": 2})
        source = gdal.Open(self.raster.source())
        by_tree, bridge_targets, originals = {}, set(), {}
        for split, count in manifest["split_counts"].items():
            folder = "validate" if split == "validation" else split
            png_dir = directory / "png" / folder
            coco = json.loads((png_dir / "_annotations.coco.json").read_text())
            samples = [s for s in manifest["samples"] if s["split"] == split]
            images = {im["id"]: im for im in coco["images"]}
            anns = {ann["id"]: ann for ann in coco["annotations"]}
            self.assertEqual(len(images), count)
            self.assertEqual(set(images), {s["image_id"] for s in samples})
            self.assertEqual(set(anns), {link["annotation_id"] for s in samples for link in s["annotations"]})
            for s in samples:
                angle, target = s["rotation_clockwise"], s["target_tree_id"]
                if split != "train":
                    self.assertEqual(angle, 0)
                image = images[s["image_id"]]
                self.assertEqual(image["treeangle"]["split_group"], s["split_group"])
                self.assertEqual(directory / s["png"], png_dir / image["file_name"])
                tif, png = gdal.Open(str(directory / s["tif"])), gdal.Open(str(directory / s["png"]))
                self.assertEqual((tif.RasterCount, png.RasterCount), (1, 1))
                self.assertEqual(tif.GetRasterBand(1).DataType, gdal.GDT_UInt16)
                self.assertEqual(tif.GetRasterBand(1).GetDescription(), "channel 4")
                self.assertEqual((png.RasterXSize, png.RasterYSize), (image["width"], image["height"]))
                raw = source.GetRasterBand(4).ReadAsArray(*s["window"])
                np.testing.assert_array_equal(tif.ReadAsArray(), np.rot90(raw, -angle // 90))
                if angle == 0:
                    originals[target] = png.ReadAsArray()
                    expected = source.GetRasterBand(4).ReadAsArray(
                        *s["window"], buf_xsize=png.RasterXSize, buf_ysize=png.RasterYSize)
                    np.testing.assert_array_equal(originals[target], np.clip(expected, 0, 255))
                np.testing.assert_array_equal(png.ReadAsArray(), np.rot90(originals[target], -angle // 90))
                self.assertEqual(directory / s["review"], directory / "review" / folder / image["file_name"])
                review = gdal.Open(str(directory / s["review"]))
                self.assertEqual(review.RasterCount, 1)
                self.assertEqual(review.GetRasterBand(1).GetColorInterpretation(), gdal.GCI_GrayIndex)
                self.assertTrue(np.any(review.ReadAsArray() != png.ReadAsArray()))
                for link in s["annotations"]:
                    tree_id = link["tree_id"]
                    self.assertEqual(by_tree.setdefault(tree_id, split), split)
                    if tree_id == "bridge":
                        self.assertTrue(link["truncated"])
                        bridge_targets.add(target)
                    ann = anns[link["annotation_id"]]
                    self.assertEqual(ann["tree_id"], tree_id)
                    if tree_id == "bridge":
                        self.assertEqual(ann["num_keypoints"], 0)
                    self.assertEqual(ann["image_id"], image["id"])
                    points = np.asarray(link["native_label"]["keypoints_px_p0_p1_p2_p3"])
                    world = [pixel_to_world(p, tif.GetGeoTransform()) for p in points]
                    np.testing.assert_allclose(world, self.points[tree_id], rtol=0, atol=1e-8)
                    scaled = points * np.array(s["png_size"]) / np.array(s["tif_size"])
                    inside = ((scaled >= 0) & (scaled <= s["png_size"])).all(axis=1)
                    ordered = link["coco_order_as_original_p_indices"]
                    expected = np.column_stack([np.where(inside[:, None], scaled, 0), inside * 2])
                    np.testing.assert_allclose(np.reshape(ann["keypoints"], (4, 3)), expected[ordered])
                    low = np.maximum(scaled.min(axis=0), 0)
                    high = np.minimum(scaled.max(axis=0), s["png_size"])
                    np.testing.assert_allclose(ann["bbox"], [*low, *(high - low)])
        self.assertEqual(bridge_targets, {"0", "1"})
        with (directory / "split_groups.csv").open() as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([(r["split"], r["split_group"]) for r in rows],
                         [(s["split"], s["split_group"]) for s in manifest["samples"]])
        bounds = QgsVectorLayer(f"{directory}/kites.gpkg|layername=crop_bounds", "bounds", "ogr")
        self.assertEqual({json.loads(f["details_json"])["image_id"] for f in bounds.getFeatures()},
                         {s["image_id"] for s in manifest["samples"]})

    def review_source(self):
        crs = self.kites.crs()
        path = self.directory / "original.gpkg"
        kites = open_layer(str(path), crs, RasterSource(name="source"))
        features = []
        for original in self.kites.getFeatures():
            feature = QgsFeature(kites.fields())
            feature.setGeometry(original.geometry())
            for name in self.kites.fields().names():
                feature[name] = original[name]
            feature["damage_class_name"] = "surveyed"
            feature["notes"] = f"field notes {original['tree_id']}"
            features.append(feature)
        self.assertTrue(kites.dataProvider().addFeatures(features)[0])
        vectors = open_fall_vectors(fall_vector_path(path), crs)
        self.assertEqual(synchronize(kites, vectors), len(features))
        return kites, vectors

    def selection_plugin(self, layer):
        window = QMainWindow()
        canvas = QgsMapCanvas()
        canvas.resize(480, 420)
        canvas.show()
        self.app.processEvents()
        canvas.setLayers([layer])
        canvas.setCurrentLayer(layer)
        self.addCleanup(canvas.close)
        messages = QgsMessageBar(window)
        self.iface = SimpleNamespace(
            mainWindow=lambda: window, mapCanvas=lambda: canvas, messageBar=lambda: messages,
            currentLayerChanged=canvas.currentLayerChanged, activeLayer=canvas.currentLayer,
            setActiveLayer=canvas.setCurrentLayer, addToolBar=window.addToolBar,
            addDockWidget=window.addDockWidget, removeDockWidget=window.removeDockWidget,
            initializationCompleted=QTimer(window).timeout,
            addPluginToVectorMenu=lambda *_: None, removePluginVectorMenu=lambda *_: None,
        )
        plugin = TreeAnglePlugin(self.iface)
        plugin.initGui()
        self.addCleanup(plugin.unload)
        return plugin, canvas

    def test_toolbar_commands_stay_uppercase_after_history_refresh(self):
        layer, _ = self.review_source()
        plugin, _ = self.selection_plugin(layer)
        plugin.history_dock.set_layer(layer)
        plugin.history_dock._rebuild_history()
        self.assertEqual(plugin.history_dock.toggleViewAction().text(), "HISTORY")
        for toolbar in (plugin.toolbar, plugin.attribute_toolbar):
            commands = [action.text() for action in toolbar.actions() if not isinstance(action, QWidgetAction)]
            self.assertTrue(commands)
            for command in commands:
                with self.subTest(command=command):
                    self.assertRegex(command, r"\A[A-Z0-9]+(?: [A-Z0-9]+)*\Z")

    def test_click_toggle_and_additive_rectangle_on_rotated_reprojected_map(self):
        project = QgsProject.instance()
        layer = project.addMapLayer(open_layer(str(self.directory / "select.gpkg"), self.kites.crs(), RasterSource()))
        plugin, canvas = self.selection_plugin(layer)
        destination = QgsCoordinateReferenceSystem("EPSG:3857")
        canvas.setDestinationCrs(destination)
        center = QgsCoordinateTransform(layer.crs(), destination, project).transform(QgsPointXY(500000, 4600000))
        canvas.setExtent(QgsRectangle.fromCenterAndSize(center, 480, 420))
        canvas.setRotation(27)
        to_layer = QgsCoordinateTransform(destination, layer.crs(), project)
        ids = {}
        for name, x, y, radius in (("a", 90, 110, 18), ("b", 180, 110, 20), ("twin", 180, 110, 20),
                                    ("tip", 250, 180, 15), ("corner", 259, 203, 22)):
            ring = [(x - radius, y), (x, y - radius), (x + radius, y), (x, y + radius), (x - radius, y)]
            feature = QgsFeature(layer.fields())
            feature["tree_id"] = name
            feature.setGeometry(QgsGeometry.fromPolygonXY([[
                to_layer.transform(canvas.getCoordinateTransform().toMapCoordinates(px, py)) for px, py in ring
            ]]))
            saved, features = layer.dataProvider().addFeatures([feature])
            self.assertTrue(saved)
            ids[name] = features[0].id()

        plugin.select_action.trigger()
        self.assertIs(canvas.mapTool(), plugin.selection_tool)
        viewport = canvas.viewport()
        button = Qt.MouseButton.LeftButton

        def check(*names):
            self.assertEqual(set(layer.selectedFeatureIds()), {ids[name] for name in names})
            self.assertEqual(plugin.selected_count_label.text(), f"Selected kites: {len(names)}")

        def drag(start, end):
            QTest.mousePress(viewport, button, pos=start)
            QTest.mouseMove(viewport, end)
            QTest.mouseRelease(viewport, button, pos=end)

        QTest.mouseClick(viewport, button, pos=QPoint(90, 110))
        check("a")
        QTest.mouseClick(viewport, button, pos=QPoint(180, 110))
        check("a", "b")
        QTest.mouseClick(viewport, button, pos=QPoint(180, 110))
        QTest.mouseClick(viewport, button, pos=QPoint(50, 300))
        check("a")
        QTest.mouseClick(viewport, button, pos=QPoint(180, 110))
        QTest.mouseDClick(viewport, button, pos=QPoint(180, 110))
        QTest.mouseRelease(viewport, button, pos=QPoint(180, 110))
        check("a")
        drag(QPoint(245, 190), QPoint(169, 101))
        check("a", "b", "twin", "tip")
        drag(QPoint(169, 101), QPoint(245, 190))
        drag(QPoint(50, 300), QPoint(80, 330))
        check("a", "b", "twin", "tip")
        QTest.mousePress(viewport, button, pos=QPoint(250, 180))
        QTest.mouseMove(viewport, QPoint(285, 240))
        QTest.keyClick(canvas, Qt.Key.Key_Escape)
        QTest.mouseRelease(viewport, button, pos=QPoint(285, 240))
        check("a", "b", "twin", "tip")
        QTest.mouseClick(viewport, button, pos=QPoint(250, 180))
        check("a", "b", "twin")
        plugin.deselect_action.trigger()
        check()

    def test_selected_count_clear_and_export_follow_the_active_kite_layer(self):
        project = QgsProject.instance()
        layer, _ = self.review_source()
        project.addMapLayer(layer)
        features = {f["tree_id"]: f for f in layer.getFeatures()}
        layer.select(features["0"].id())
        plugin, canvas = self.selection_plugin(layer)
        self.assertEqual(plugin.selected_count_label.text(), "Selected kites: 1")
        canvas.setDestinationCrs(layer.crs())
        canvas.setExtent(layer.extent())
        plugin.select_action.trigger()
        center = features["4"].geometry().centroid().asPoint()
        QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=plugin.selection_tool.toCanvasCoordinates(center))
        self.assertEqual(plugin.selected_count_label.text(), "Selected kites: 2")
        _, manifest = self.export(kite_layer_ids=(layer.id(),))
        self.assertCountEqual([s["target_tree_id"] for s in manifest["samples"]], ["0", "4"])
        plugin.select_action.trigger()
        self.assertFalse(plugin.select_action.isChecked())

        other = project.addMapLayer(open_layer(str(self.directory / "other.gpkg"), layer.crs(), RasterSource()))
        _, saved = other.dataProvider().addFeatures([features["0"]])
        other.select(saved[0].id())
        canvas.setCurrentLayer(other)
        self.assertEqual(plugin.selected_count_label.text(), "Selected kites: 1")
        layer.select(features["5"].id())
        self.assertEqual(plugin.selected_count_label.text(), "Selected kites: 1")
        self.assertTrue(other.startEditing())
        self.assertTrue(other.deleteFeature(saved[0].id()))
        self.assertEqual(plugin.selected_count_label.text(), "Selected kites: 0")
        self.assertTrue(other.rollBack())
        other.select(saved[0].id())
        plugin.deselect_action.trigger()
        self.assertEqual(other.selectedFeatureCount(), 0)
        self.assertEqual(other.featureCount(), 1)
        self.assertFalse(plugin.deselect_action.isEnabled())
        self.assertEqual(layer.selectedFeatureCount(), 3)
        canvas.setCurrentLayer(self.raster)
        self.assertEqual(plugin.selected_count_label.text(), "Selected kites: 0")
        canvas.setCurrentLayer(layer)
        self.assertEqual(plugin.selected_count_label.text(), "Selected kites: 3")
        self.assertTrue(plugin.deselect_action.isEnabled())
        project.removeMapLayer(layer.id())
        self.assertEqual(plugin.selected_count_label.text(), "Selected kites: 0")
        self.assertFalse(plugin.deselect_action.isEnabled())

    def test_roboflow_round_trip_including_box_only_and_occluded(self):
        source, vectors = self.review_source()
        root, manifest = self.export(limit=1, crop_mode="fixed", fixed_size=32, png_max_size=16,
                                     separate_bands=True, export_rotations=True)
        sample = manifest["samples"][1]
        self.assertEqual(sample["rotation_clockwise"], 90)
        data = json.loads((root / "png/_annotations.coco.json").read_text())
        file_name = Path(sample["band_pngs"]["tb01"]).name
        im = next(im for im in data["images"] if im["file_name"] == file_name)
        ann = next(a for a in data["annotations"] if a["tree_id"] == "0" and a["image_id"] == im["id"])
        original_points = ann["keypoints"]
        base = [original_points[0] + 0.35, original_points[1], 2]
        tip = [*original_points[3:5], 1]
        # the reviewed file has different numeric ids, hashed filenames and a reordered category
        data["categories"][0]["keypoints"] = ["right", "tip", "left", "base"]
        im = dict(im, id=44, file_name=file_name.replace(".", "_") + ".rf.abc123.jpg")
        data["images"] = [im]
        extra = {"roboflow_image_id": "rf_image", "native_box_id": "tree"}
        data["annotations"] = [
            {"id": 101, "image_id": 44, "category_id": 1, "bbox": ann["bbox"],
             "extra": extra, "attributes": {"confidence": "high"},
             "keypoints": [0, 0, 0, *tip, *original_points[6:9], *base]},
            {"id": 7, "image_id": 44, "category_id": 1, "bbox": [1, 1, 2, 2]},
            {"id": 8, "image_id": 44, "category_id": 1, "bbox": [11, 12, 2, 2],
             "keypoints": [0, 0, 0, 12, 12.5, 1, 0, 0, 0, 0, 0, 0]},
        ]
        review = self.directory / "download/train/_annotations.coco.json"
        review.parent.mkdir(parents=True)
        review.write_text(json.dumps(data))
        source.setSubsetString('"tree_id" != \'7\'')
        result = import_review(source, root / "manifest.json", review.parent.parent, self.directory,
                               vector_source=vectors)
        self.assertEqual((result["images"], result["added"], result["corrected"], result["total"]),
                         (1, 2, 1, 11))
        self.assertEqual(source.featureCount(), 8)
        reviewed = QgsProject.instance().addMapLayer(open_layer(str(result["kites"]), source.crs(), RasterSource()))
        records = {f["tree_id"]: f for f in reviewed.getFeatures()}
        edited = records["0"]
        pose = TreePose.from_feature(edited)
        self.assertEqual(pose.visibility, (2, 1, 2, 0))
        self.assertIsNone(value(edited, "p3_x"))
        self.assertIsNone(value(edited, "kite_area"))
        self.assertGreater(value(edited, "tree_h_m"), 0)
        self.assertEqual((edited["damage_class_name"], edited["notes"]), ("surveyed", "field notes 0"))
        self.assertEqual(edited["confidence"], "high")
        expected = pixel_to_world([2 * base[0], 2 * base[1]], sample["geotransform"])
        np.testing.assert_allclose([pose.points[0].x(), pose.points[0].y()], expected, rtol=0, atol=1e-8)
        self.assertEqual(value(records["7"], "notes"), "field notes 7")
        added = {i: TreePose.from_feature(f) for i, f in records.items() if i not in self.points}
        self.assertEqual({p.visibility for p in added.values()}, {(0, 0, 0, 0), (0, 1, 0, 0)})
        self.assertTrue(all(value(records[i], "damage_class_name") is None for i in added))
        lines = open_fall_vectors(result["vectors"], source.crs())
        self.assertEqual(lines.featureCount(), 9)
        line = next(f for f in lines.getFeatures() if f["tree_id"] == "0")
        self.assertEqual(line.geometry().asPolyline(), list(pose.points[:2]))
        self.assertEqual(TreePose.from_feature(next(source.getFeatures())).visibility, (2, 2, 2, 2))

        # reordering and renumbering the same file must not create new trees
        data["annotations"].reverse()
        for i, a in enumerate(data["annotations"]):
            a["id"] = i + 300
        review.write_text(json.dumps(data))
        again = import_review(reviewed, root / "manifest.json", review, self.directory)
        self.assertEqual((again["added"], again["corrected"], again["total"]), (0, 0, 11))
        reviewed.selectByIds([edited.id()])
        output, report = self.export(kite_layer_ids=(reviewed.id(),), crop_mode="fixed", fixed_size=32,
                                     separate_bands=True, export_rotations=True, offsets_per_tree=1,
                                     offset_min_px=1, offset_max_px=3, webdataset=True)
        self.assertEqual(report["exported"], 8)
        clean = json.loads((output / "png/_annotations.coco.json").read_text())
        for s in report["samples"]:
            native = json.loads((output / s["labels"]).read_text())
            for i, p in added.items():
                a = next(a for a in native["annotations"] if a["tree_id"] == i)
                self.assertEqual(tuple(a["keypoints"][2::3]), p.visibility)
                self.assertGreater(a["area"], 0)
            for a in [a for a in clean["annotations"] if a["image_id"] == s["image_id"]]:
                if a["tree_id"] == "0":
                    self.assertEqual(a["keypoints"][2::3], [2, 1, 2, 0])
                    self.assertEqual(a["attributes"]["confidence"], "high")
                self.assertNotIn(LINK_FIELD, native["annotations"][0]["attributes"])
        for table, expected_ids in (("bounding_boxes", set(added) | {"0"}),
                                    ("kites", set()), ("fall_vectors", {"0"})):
            dataset = QgsVectorLayer(f"{output / 'kites.gpkg'}|layername={table}", table, "ogr")
            listed = {f["tree_id"] for f in dataset.getFeatures()} & (set(added) | {"0"})
            self.assertEqual(listed, expected_ids)

    def test_partial_capture_and_edit_tools(self):
        source, vectors = self.review_source()
        canvas = QgsMapCanvas()
        capture = CaptureTool(canvas)
        captured = []
        capture.capture_complete.connect(captured.append)

        def key(tool, code):
            tool.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, code, Qt.KeyboardModifier.NoModifier))

        def click(tool, x, y, obscured=False):
            tool.canvasPressEvent(SimpleNamespace(
                button=lambda: Qt.MouseButton.LeftButton, mapPoint=lambda: QgsPointXY(x, y),
                pixelPoint=lambda: QPoint(int(x), int(y)),
                modifiers=lambda: Qt.KeyboardModifier.ShiftModifier if obscured else Qt.KeyboardModifier.NoModifier))

        for count in range(5):
            for i, (x, y) in enumerate(((1, 3), (5, 3), (3, 2), (3, 4))[:count]):
                click(capture, x, y, obscured=i == 0)
            if count < 4:
                key(capture, Qt.Key.Key_Return)
                click(capture, 0, 0)
                click(capture, 6, 6)
            self.assertEqual(sum(v > 0 for v in captured[-1].visibility), count)
        key(capture, Qt.Key.Key_S)
        click(capture, 5, 3, True)
        key(capture, Qt.Key.Key_Return)
        click(capture, 0, 0)
        click(capture, 6, 6)
        self.assertEqual(captured[-1].visibility, (0, 1, 0, 0))
        fid = next(source.getFeatures()).id()
        tree_id = source.getFeature(fid)["tree_id"]
        source.selectByIds([fid])
        messages = []
        edit = EditTool(canvas, source, vectors, lambda text, error: messages.append((text, error)))
        for code in (Qt.Key.Key_1, Qt.Key.Key_2, Qt.Key.Key_3, Qt.Key.Key_4):
            key(edit, code)
            key(edit, Qt.Key.Key_Delete)
        self.assertEqual(TreePose.from_feature(source.getFeature(fid)).visibility, (0, 0, 0, 0))
        self.assertFalse(any(f["tree_id"] == tree_id for f in vectors.getFeatures()))
        with patch.object(edit, "toLayerCoordinates", side_effect=lambda _, p: QgsPointXY(p.x(), p.y())):
            key(edit, Qt.Key.Key_B)
            click(edit, 0, 0)
            click(edit, 8, 8)
            key(edit, Qt.Key.Key_1)
            click(edit, 2, 3, True)
            key(edit, Qt.Key.Key_2)
            click(edit, 5, 3)
        pose = TreePose.from_feature(source.getFeature(fid))
        self.assertEqual(pose.visibility, (1, 2, 0, 0))
        self.assertEqual(pose.footprint().area(), 64)
        self.assertTrue(any(f["tree_id"] == tree_id for f in vectors.getFeatures()))
        self.assertFalse(any(error for _, error in messages), messages)
        capture.clean_up()
        edit.clean_up()

    def test_overlapping_reviews_preserve_off_frame_landmarks_and_merge_edits(self):
        source, _ = self.review_source()
        root, manifest = self.export(limit=1, crop_mode="fixed", fixed_size=32, separate_bands=True)
        sample = manifest["samples"][0]
        data = json.loads((root / "png/_annotations.coco.json").read_text())
        ids = {i["id"] for i in data["images"][:3]}
        data["images"] = data["images"][:3]
        data["annotations"] = [a for a in data["annotations"] if a["image_id"] in ids and a["tree_id"] == "bridge"]
        rows = data["annotations"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["keypoints"][5], 0)
        self.assertGreater(rows[0]["keypoints"][2], 0)
        rows[0]["bbox"][1] -= 1
        rows[0]["bbox"][3] += 1
        rows[0]["keypoints"][2] = 1
        rows[1]["bbox"][3] += 1.5
        rows[1]["keypoints"][6:9] = [0, 0, 0]
        # a newly boxed tree appears on all three bands, with no shared annotation ids
        for i, image_id in enumerate(sorted(ids)):
            rows.append({"id": 800 + i, "image_id": image_id, "category_id": 1, "bbox": [2, 2, 4, 4]})
        review = self.directory / "review.json"
        review.write_text(json.dumps(data))
        out = import_review(source, root / "manifest.json", review, self.directory)
        self.assertEqual((out["added"], out["corrected"], out["total"]), (1, 1, 10))
        reviewed = open_layer(str(out["kites"]), source.crs(), RasterSource())
        result = next(f for f in reviewed.getFeatures() if f["tree_id"] == "bridge")
        pose = TreePose.from_feature(result)
        self.assertEqual(pose.visibility, (1, 2, 0, 2))
        np.testing.assert_allclose([pose.points[1].x(), pose.points[1].y()], self.points["bridge"][1], rtol=0, atol=1e-8)
        bounds = pixel_bbox([world_to_pixel([p.x(), p.y()], sample["geotransform"])
                             for p in pose.footprint().asPolygon()[0]])
        original = next(a for a in sample["annotations"] if a["tree_id"] == "bridge")
        end = original["native_label"]["bbox_unclipped_xyxy_px"]
        np.testing.assert_allclose(bounds, [end[0], end[1] - 1, end[2], end[3] + 1.5], rtol=0, atol=1e-7)
        # conflicting edits abort the staged pair and keep the last published copy intact
        rows[1]["keypoints"][:3] = [rows[0]["keypoints"][0] + 1, rows[0]["keypoints"][1], 2]
        review.write_text(json.dumps(data))
        before = set(self.directory.glob("review_*"))
        with self.assertRaisesRegex(ValueError, "CONFLICTING BASE"):
            import_review(source, root / "manifest.json", review, self.directory)
        self.assertEqual(before, set(self.directory.glob("review_*")))
        data["images"][0]["width"] += 1
        review.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "SIZE MISMATCH"):
            import_review(source, root / "manifest.json", review, self.directory)
        self.assertEqual(before, set(self.directory.glob("review_*")))

    def test_ambiguous_matches_and_empty_review_preserve_trees(self):
        source, _ = self.review_source()
        root, _ = self.export(limit=1)
        data = json.loads((root / "png/_annotations.coco.json").read_text())
        ann = next(a for a in data["annotations"] if a["tree_id"] == "0")
        data["annotations"] = [dict(ann, id=i) for i in (78, 79)]
        for a in data["annotations"]:
            del a["tree_id"]
        file = self.directory / "review.json"
        file.write_text(json.dumps(data))
        first = import_review(source, root / "manifest.json", file, self.directory)
        self.assertEqual((first["added"], first["ambiguous"], first["total"]), (2, 2, 11))
        duplicate = open_layer(str(first["kites"]), source.crs(), RasterSource())
        again = import_review(duplicate, root / "manifest.json", file, self.directory)
        self.assertEqual((again["added"], again["corrected"], again["total"]), (0, 0, 11))
        data["annotations"] = []
        file.write_text(json.dumps(data))
        empty = import_review(duplicate, root / "manifest.json", file, self.directory)
        self.assertEqual((empty["added"], empty["corrected"], empty["total"]), (0, 0, 11))

    def test_import_action_reprojects_to_the_map_and_selects_the_reviewed_export_source(self):
        root, manifest = self.export(limit=1, export_rotations=True, png_max_size=9)
        data = json.loads((root / "png/_annotations.coco.json").read_text())
        sample = manifest["samples"][1]
        im = next(im for im in data["images"] if im["id"] == sample["image_id"])
        data.update(images=[im], annotations=[{"id": 9, "image_id": im["id"], "category_id": 1,
                    "bbox": [1, 1, 3, 3], "tree_id": "added", "keypoints": [2, 2, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0]}])
        folder = self.directory / "review_images"
        folder.mkdir()
        (folder / "_annotations.coco.json").write_text(json.dumps(data))
        source = open_layer(str(self.directory / "geographic.gpkg"), QgsCoordinateReferenceSystem("EPSG:4326"), RasterSource())
        self.iface.mapCanvas = QgsMapCanvas
        self.iface.activeLayer = lambda: source
        selected = []
        self.iface.setActiveLayer = selected.append
        plugin = TreeAnglePlugin(self.iface)
        with patch("treeangle.plugin.QFileDialog.getOpenFileName", return_value=(str(root / "manifest.json"), "")), \
             patch("treeangle.plugin.QFileDialog.getExistingDirectory", side_effect=[str(folder), str(self.directory)]), \
             patch.object(plugin, "_message") as messages, patch("treeangle.frontend.QgsSettings") as settings:
            settings.return_value.value.return_value = json.dumps({"kite_layer_ids": [self.kites.id()], "selected": True, "fixed_size": 32})
            plugin.import_roboflow_review()
            self.assertTrue(selected, messages.call_args_list)
            preferences = json.loads(settings.return_value.setValue.call_args.args[1])
            self.assertEqual(preferences, {"kite_layer_ids": [selected[0].id()], "selected": False, "fixed_size": 32})
        feature = next(selected[0].getFeatures())
        points = TreePose.from_feature(feature)
        self.assertEqual(points.visibility, (1, 0, 0, 0))
        native = [2 * n / s for n, s in zip(sample["tif_size"], sample["png_size"])]
        projected = QgsPointXY(*pixel_to_world(native, sample["geotransform"]))
        transform = QgsCoordinateTransform(self.kites.crs(), source.crs(), QgsProject.instance())
        expected = transform.transform(projected)
        np.testing.assert_allclose([points.points[0].x(), points.points[0].y()], [expected.x(), expected.y()], rtol=0, atol=1e-10)
        self.assertEqual(plugin.fall_vector_layer.featureCount(), 0)
        self.assertEqual(source.featureCount(), 0)

    def test_legacy_crown_order_survives_corrections_and_a_failed_vector_edit(self):
        original = next(f for f in self.kites.getFeatures() if f["tree_id"] == "0")
        fields = self.kites.fields()
        swap = {fields.indexOf(f"p{i}_{axis}"): original[f"p{5 - i}_{axis}"]
                for i in (2, 3) for axis in "xy"}
        self.assertTrue(self.kites.dataProvider().changeAttributeValues({original.id(): swap}))
        source, _ = self.review_source()
        root, manifest = self.export(limit=1)
        link = next(a for a in manifest["samples"][0]["annotations"] if a["tree_id"] == "0")
        self.assertEqual(link["coco_order_as_original_p_indices"], [0, 1, 3, 2])
        data = json.loads((root / "png/_annotations.coco.json").read_text())
        row = next(a for a in data["annotations"] if a["tree_id"] == "0")
        data["annotations"] = [row]
        row["tree_id"] = "reviewed-object"
        row["keypoints"][3:6] = [0, 0, 0]
        review = self.directory / "review.json"
        for visibility in (1, 2):
            row["keypoints"][8] = visibility
            review.write_text(json.dumps(data))
            result = import_review(source, root / "manifest.json", review, self.directory)
            self.assertEqual((result["added"], result["corrected"]), (0, 1))
            source = open_layer(str(result["kites"]), self.kites.crs(), RasterSource())
            feature = next(f for f in source.getFeatures() if f["tree_id"] == "0")
            pose = TreePose.from_feature(feature)
            self.assertEqual(pose.visibility, (2, 0, visibility, 2))
            for i in (2, 3):
                np.testing.assert_allclose([pose.points[i].x(), pose.points[i].y()], self.points["0"][i], rtol=0, atol=1e-8)
        vectors = open_fall_vectors(result["vectors"], source.crs())
        with patch("treeangle.layers.upsert_fall_vector", side_effect=RuntimeError("VECTOR WRITE FAILED")):
            with self.assertRaisesRegex(RuntimeError, "VECTOR WRITE FAILED"):
                save_pose(source, vectors, feature.id(), pose.with_point(1, QgsPointXY(*self.points["0"][1]), 2))
        restored = source.getFeature(feature.id())
        self.assertEqual(restored.attributes(), feature.attributes())
        self.assertEqual(restored.geometry().asWkb(), feature.geometry().asWkb())

    def test_original_rgb_layout(self):
        directory, manifest = self.export(rgb_bands=(3, 1, 2), limit=1, write_review=False)
        self.assertEqual(manifest["exported"], 1)
        s, = manifest["samples"]
        tif = gdal.Open(str(directory / s["tif"]))
        self.assertEqual(tif.RasterCount, 4)
        png = gdal.Open(str(directory / s["png"])).ReadAsArray()
        np.testing.assert_array_equal(png, np.clip(tif.ReadAsArray()[[2, 0, 1]], 0, 255))
        self.assertTrue((directory / "png/_annotations.coco.json").is_file())
        labels = json.loads((directory / s["labels"]).read_text())
        self.assertEqual(labels["images"][0]["file_name"], Path(s["tif"]).name)
        self.assertEqual((directory / s["labels"]).parent.joinpath(labels["preview"]["image"]["file_name"]).resolve(),
                         directory / s["png"])
        self.assertFalse((directory / "review").exists())
        self.assertFalse((directory / "shard").exists())

    def test_custom_tree_ids_preserve_the_geographic_split_on_import(self):
        index = self.kites.fields().indexFromName("tree_id")
        names = {"0": "testest", "1": "plot_TRAIN", "2": "Site_Validation"}
        changes = {f.id(): {index: names[f["tree_id"]]} for f in self.kites.getFeatures() if f["tree_id"] in names}
        self.assertTrue(self.kites.dataProvider().changeAttributeValues(changes))
        _, manifest = self.export(single_band=4, split_percentages=(50, 25, 25))
        self.assertTrue(set(names.values()) <= {s["target_tree_id"] for s in manifest["samples"]})
        for sample in manifest["samples"]:
            self.assertNotRegex(Path(sample["png"]).name.lower(), r"train|valid|test")
            self.assertIn(sample["target_tree_id"], {ann["tree_id"] for ann in sample["annotations"]})

    def check_band_training_set(self, root, samples, tags):
        image_ids, annotation_ids, file_groups = set(), set(), {}
        for split, folder in (("train", "train"), ("validation", "validate"), ("test", "test")):
            directory = root / "png" / folder
            coco = json.loads((directory / "_annotations.coco.json").read_text())
            images = {im["file_name"]: im for im in coco["images"]}
            self.assertEqual(set(images), {p.name for p in directory.glob("*.png")})
            self.assertEqual(set(p.name for p in directory.iterdir()), {*images, "_annotations.coco.json"})
            members = [s for s in samples if s["split"] == split]
            self.assertEqual(len(images), len(members) * (1 + len(tags)))
            by_image = {im["id"]: [] for im in images.values()}
            self.assertEqual(len(by_image), len(images))
            self.assertTrue(image_ids.isdisjoint(by_image))
            image_ids.update(by_image)
            for ann in coco["annotations"]:
                self.assertNotIn(ann["id"], annotation_ids)
                annotation_ids.add(ann["id"])
                by_image[ann["image_id"]].append({k: v for k, v in ann.items() if k not in {"image_id", "id"}})
            for sample in members:
                geometry = by_image[sample["image_id"]]
                self.assertEqual([ann["tree_id"] for ann in geometry],
                                 [link["tree_id"] for link in sample["annotations"]])
                for tag, file in [(None, sample["png"]), *sample["band_pngs"].items()]:
                    name = Path(file).name
                    image = images[name]
                    self.assertEqual(image["treeangle"].get("band"), tag)
                    self.assertEqual(image["treeangle"]["sample_id"], sample["sample_id"])
                    self.assertEqual(image["treeangle"]["split_group"], sample["split_group"])
                    self.assertEqual(image["treeangle"]["split"], split)
                    self.assertEqual(image["treeangle"]["rotation_clockwise"], sample["rotation_clockwise"])
                    self.assertEqual([image["width"], image["height"]], sample["png_size"])
                    self.assertEqual(by_image[image["id"]], geometry)
                    file_groups[name] = (sample["split_group"], split)
        with (root / "split_groups.csv").open() as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), len(file_groups))
        self.assertEqual({r["file_name"]: (r["split_group"], r["split"]) for r in rows}, file_groups)

    def eight_band_source(self):
        path = self.directory / "eight.tif"
        raster = gdal.GetDriverByName("GTiff").Create(str(path), 246, 72, 8, gdal.GDT_UInt16)
        raster.SetGeoTransform(self.transform)
        raster.SetProjection(self.raster.crs().toWkt())
        y, x = np.indices((72, 246))
        data = np.stack([n * 4096 + x * (n + 3) + (y % (n + 2)) * 50 for n in range(1, 9)]).astype("uint16")
        mask = (255 * ((x + y) % 7 != 0)).astype("uint8")
        raster.CreateMaskBand(gdal.GMF_PER_DATASET)
        raster.GetRasterBand(1).GetMaskBand().WriteArray(mask)
        for n in range(1, 9):
            band = raster.GetRasterBand(n)
            band.SetNoDataValue(65535)
            band.SetDescription(f"spectral {n}")
            band.SetScale(n / 10)
            band.SetOffset(-n)
            band.SetUnitType("reflectance")
            band.SetMetadataItem("CENTRAL_WAVELENGTH_UM", str(n / 10), "IMAGERY")
            band.WriteArray(data[n - 1])
        raster = None
        layer = QgsProject.instance().addMapLayer(QgsRasterLayer(str(path), "eight", "gdal"))
        return layer, data, mask

    def test_eight_band_tiles_restack_with_one_native_label_set(self):
        layer, data, mask = self.eight_band_source()
        source = gdal.Open(layer.source())

        for packed in (False, True):
            with self.subTest(webdataset=packed):
                root, manifest = self.export(raster_id=layer.id(), separate_bands=True, webdataset=packed,
                                             split_percentages=(50, 25, 25), limit=4,
                                             split_rules={name: SplitRule(rotations="all") for name in SPLIT_NAMES},
                                             min_padding_pixels=9, stretch="percentile", png_max_size=21)
                self.assertEqual(manifest["split_counts"], {"train": 8, "validation": 4, "test": 4})
                self.assertEqual((manifest["exported"], manifest["png_images"]), (16, 144))
                samples = manifest["samples"]
                tags = [f"tb{n:02d}" for n in range(1, 9)]
                run = json.loads((root / "run.json").read_text())
                self.assertEqual((root / "shard").is_dir(), packed)
                self.check_band_training_set(root, samples, tags)
                self.assertEqual(samples[0]["split"], samples[4]["split"])
                left, _, width, _ = samples[0]["window"]
                self.assertGreater(left + width, samples[4]["window"][0])
                for sample in samples:
                    key = sample["sample_id"]
                    folder = "validate" if sample["split"] == "validation" else sample["split"]
                    label_path = root / sample["labels"]
                    labels = json.loads(label_path.read_text())
                    self.assertEqual(label_path.parent, root / "tif" / folder)
                    preview_path = label_path.parent / labels["preview"]["image"]["file_name"]
                    self.assertEqual(preview_path.resolve(), (root / sample["png"]).resolve())
                    self.assertEqual(set(sample["band_pngs"]), set(tags))
                    self.assertEqual(set(sample["reviews"]), set(tags))
                    if packed:
                        shard = root / sample["shard"]
                        self.assertEqual(shard.parent, root / "shard" / folder)
                        with tarfile.open(shard) as archive:
                            names = archive.getnames()
                            positions = [i for i, name in enumerate(names) if name.partition(".")[0] == key]
                            self.assertEqual(positions, list(range(min(positions), max(positions) + 1)))
                            self.assertEqual([names[i] for i in positions], sample["shard_members"])
                            files = [sample["stack"], sample["png"], *sample["bands"].values(),
                                     *sample["band_pngs"].values()]
                            for file in files:
                                self.assertEqual(archive.extractfile(Path(file).name).read(), (root / file).read_bytes())
                            for tag in tags:
                                self.assertEqual(archive.extractfile(f"{key}.{tag}.review.png").read(),
                                                 (root / sample["reviews"][tag]).read_bytes())
                            self.assertNotIn(key + ".review.png", names)
                            packed_labels = json.load(archive.extractfile(key + ".json"))
                            self.assertEqual(packed_labels["annotations"], labels["annotations"])
                            self.assertEqual(packed_labels["preview"]["image"]["file_name"], key + ".png")
                            self.assertEqual(packed_labels["band_pngs"], {tag: f"{key}.{tag}.png" for tag in tags})
                    x, y, w, h = sample["window"]
                    turns = -sample["rotation_clockwise"] // 90
                    expected = np.rot90(data[:, y:y + h, x:x + w], turns, axes=(1, 2))
                    valid = np.rot90(mask[y:y + h, x:x + w], turns)
                    stack_path = root / sample["stack"]
                    stack = gdal.Open(str(stack_path))
                    self.assertEqual(stack.RasterCount, 8)
                    np.testing.assert_array_equal(stack.ReadAsArray(), expected)
                    if packed:
                        packed_stack = gdal.Open(f"/vsitar/{shard}/{stack_path.name}")
                        np.testing.assert_array_equal(packed_stack.ReadAsArray(), expected)
                    preview = gdal.Open(str(root / sample["png"]))
                    self.assertEqual(preview.RasterCount, 3)
                    dims = sample["png_size"][::-1] if turns % 2 else sample["png_size"]
                    self.assertEqual(set(sample["bands"]), set(tags))
                    for n, tag in enumerate(tags, 1):
                        self.assertEqual(labels["bands"][tag], f"{key}.{tag}.tif")
                        tile = gdal.Open(str(root / sample["bands"][tag]))
                        self.assertEqual(tile.RasterCount, 1)
                        self.assertEqual(tile.GetGeoTransform(), stack.GetGeoTransform())
                        band = stack.GetRasterBand(n)
                        self.assertEqual(band.DataType, gdal.GDT_UInt16)
                        self.assertEqual(band.GetNoDataValue(), 65535)
                        self.assertEqual((band.GetScale(), band.GetOffset(), band.GetUnitType()), (n / 10, -n, "reflectance"))
                        for native in (band, tile.GetRasterBand(1)):
                            self.assertEqual(native.GetMetadataItem("CENTRAL_WAVELENGTH_UM", "IMAGERY"), str(n / 10))
                        np.testing.assert_array_equal(tile.ReadAsArray(), expected[n - 1])
                        np.testing.assert_array_equal(band.GetMaskBand().ReadAsArray(), valid)
                        clean_path = root / sample["band_pngs"][tag]
                        review_path = root / sample["reviews"][tag]
                        self.assertEqual(clean_path, root / "png" / folder / f"{key}.{tag}.png")
                        self.assertEqual(review_path, root / "review" / folder / clean_path.name)
                        self.assertEqual((label_path.parent / labels["band_pngs"][tag]).resolve(), clean_path)
                        clean, review = gdal.Open(str(clean_path)), gdal.Open(str(review_path))
                        self.assertEqual((clean.RasterCount, review.RasterCount), (1, 1))
                        self.assertEqual((clean.RasterXSize, clean.RasterYSize), tuple(sample["png_size"]))
                        original = source.GetRasterBand(n)
                        values = original.ReadAsArray(x, y, w, h, buf_xsize=dims[0], buf_ysize=dims[1])
                        mask_values = original.GetMaskBand().ReadAsArray(x, y, w, h,
                                                                         buf_xsize=dims[0], buf_ysize=dims[1])
                        low, high = run["source_bands"][tag]["png_range"]
                        scaled = np.clip(np.rint((values - low) * (255 / (high - low))), 0, 255)
                        gray = np.rot90(np.where(mask_values > 0, scaled, 0).astype("uint8"), turns)
                        np.testing.assert_array_equal(clean.ReadAsArray(), gray)
                        overlay = review.ReadAsArray()
                        self.assertTrue(np.any(overlay != gray))
                        self.assertTrue(np.any((overlay == gray) & (gray > 0) & (gray < 255)))
                    image, = labels["images"]
                    self.assertEqual((image["width"], image["height"]), tuple(sample["tif_size"]))
                    self.assertEqual(image["file_name"], key + ".vrt")
                    self.assertEqual(len(labels["annotations"]), len(sample["annotations"]))
                    self.assertLess(labels["preview"]["image"]["width"], image["width"])
                    for ann, link in zip(labels["annotations"], sample["annotations"]):
                        self.assertEqual((ann["image_id"], ann["id"], ann["tree_id"]),
                                         (image["id"], link["annotation_id"], link["tree_id"]))
                        x0, y0, x1, y1 = link["native_label"]["bbox_xyxy_px"]
                        np.testing.assert_allclose(ann["bbox"], [x0, y0, x1 - x0, y1 - y0])
                    if sample is samples[1]:
                        rgb_path = self.directory / f"rgb-{packed}.vrt"
                        subprocess.run(["gdal_translate", "-q", "-of", "VRT", "-b", "1", "-b", "2", "-b", "3",
                                        "-colorinterp", "red,green,blue", str(stack_path), str(rgb_path)], check=True)
                        rgb = gdal.Open(str(rgb_path))
                        self.assertEqual(rgb.GetGeoTransform(), stack.GetGeoTransform())
                        np.testing.assert_array_equal(rgb.ReadAsArray(), expected[:3])
                        self.assertEqual([rgb.GetRasterBand(n).GetColorInterpretation() for n in (1, 2, 3)],
                                         [gdal.GCI_RedBand, gdal.GCI_GreenBand, gdal.GCI_BlueBand])
                        np.testing.assert_array_equal(rgb.GetRasterBand(1).GetMaskBand().ReadAsArray(), valid)
                        rgb_tif = rgb_path.with_suffix(".tif")
                        subprocess.run(["gdal_translate", "-q", "-strict", "-co", "COMPRESS=DEFLATE",
                                        str(rgb_path), str(rgb_tif)], check=True)
                        physical = gdal.Open(str(rgb_tif))
                        np.testing.assert_array_equal(physical.ReadAsArray(), expected[:3])
                        np.testing.assert_array_equal(physical.GetRasterBand(1).GetMaskBand().ReadAsArray(), valid)

    def test_separate_bands_keep_mixed_source_types(self):
        paths = []
        y, x = np.indices((72, 246))
        arrays = [(x % 200).astype("uint8"), (33000 + x + y).astype("uint16"),
                  (70000.25 + x + y).astype("float32"), x.astype("uint64") + 2**60]
        types = [gdal.GDT_Byte, gdal.GDT_UInt16, gdal.GDT_Float32, gdal.GDT_UInt64]
        for n, (dtype, array) in enumerate(zip(types, arrays)):
            paths.append(str(self.directory / f"input-{n}.tif"))
            raster = gdal.GetDriverByName("GTiff").Create(paths[-1], 246, 72, 1, dtype)
            raster.SetGeoTransform((0, 1, 0, 72, 0, -1))
            raster.GetRasterBand(1).WriteArray(array)
            raster = None
        path = str(self.directory / "mixed.vrt")
        raster = gdal.BuildVRT(path, paths, separate=True)
        raster.SetGeoTransform(self.transform)
        raster.SetProjection(self.raster.crs().toWkt())
        raster = None
        layer = QgsProject.instance().addMapLayer(QgsRasterLayer(path, "mixed", "gdal"))
        options = replace(self.options, raster_id=layer.id(), separate_bands=True, stretch="percentile")
        root, manifest = self.export(raster_id=layer.id(), separate_bands=True, limit=1, stretch="percentile",
                                     export_rotations=True, write_review=False)
        self.assertFalse((root / "review").exists())
        self.assertEqual(manifest["png_images"], 20)
        for s in manifest["samples"]:
            stack = gdal.Open(str(root / s["stack"]))
            x, y, w, h = s["window"]
            for n, (dtype, array) in enumerate(zip(types, arrays), 1):
                band = stack.GetRasterBand(n)
                self.assertEqual(band.DataType, dtype)
                np.testing.assert_array_equal(band.ReadAsArray(), np.rot90(array[y:y + h, x:x + w], -s["rotation_clockwise"] // 90))
            if s["rotation_clockwise"] == 0:
                request = CropRequest(path, options, options.png_bands, s, False)
                _, preview, _ = read_crop(SimpleNamespace(isCanceled=lambda: False), request, None)
                self.assertEqual(QImage(str(root / s["png"])).convertToFormat(preview.format()), preview)

    def test_unsplit_single_band_webdataset(self):
        root, manifest = self.export(webdataset=True, single_band=3, limit=2, write_review=False)
        self.assertEqual(manifest["exported"], 2)
        self.assertTrue((root / "png/_annotations.coco.json").exists())
        self.assertFalse((root / "review").exists())
        with tarfile.open(root / "shard/shard-000000.tar") as archive:
            for sample in manifest["samples"]:
                self.assertEqual(sample["shard"], "shard/shard-000000.tar")
                for file in (sample["tif"], sample["png"]):
                    self.assertEqual(archive.extractfile(Path(file).name).read(), (root / file).read_bytes())
                self.assertTrue((root / sample["labels"]).is_file())
                data = json.load(archive.extractfile(Path(sample["labels"]).name))
                self.assertEqual(data["images"][0]["file_name"], Path(sample["tif"]).name)
                self.assertEqual(data["preview"]["image"]["file_name"], Path(sample["png"]).name)
                self.assertNotIn(sample["sample_id"] + ".review.png", archive.getnames())

    def test_shard_failure_preserves_only_completed_families_in_all_streams(self):
        write_family = ShardWriter.write_family
        writes = 0

        def fail_second(writer, members, staging):
            nonlocal writes
            writes += 1
            if writes == 2:
                raise OSError("SIMULATED SHARD FAILURE")
            return write_family(writer, members, staging)

        with patch.object(ShardWriter, "write_family", fail_second):
            result = self.run_job(limit=2, webdataset=True, export_rotations=True, split_percentages=(100, 0, 0))
        root = Path(result["output_dir"])
        self.assertEqual(writes, 2)
        self.assertEqual(result["errors"][0]["error"], "SIMULATED SHARD FAILURE")
        self.assertTrue((root / "INCOMPLETE.txt").exists())
        self.assertFalse((root / "_pending").exists())
        manifest = json.loads((root / "manifest.json").read_text())
        self.assertEqual((manifest["exported"], manifest["png_images"]), (4, 4))
        samples = manifest["samples"]
        for stream, field, suffix in [("tif", "tif", "*.tif"), ("png", "png", "*.png"), ("review", "review", "*.png"),
                                      ("tif", "labels", "*.json")]:
            self.assertEqual(set((root / stream / "train").glob(suffix)), {root / s[field] for s in samples})
        coco = json.loads((root / "png/train/_annotations.coco.json").read_text())
        self.assertEqual({im["file_name"] for im in coco["images"]}, {Path(s["png"]).name for s in samples})
        with tarfile.open(root / samples[0]["shard"]) as archive:
            self.assertEqual(set(archive.getnames()), {name for s in samples for name in s["shard_members"]})
            for sample in samples:
                name = sample["sample_id"] + ".review.png"
                self.assertEqual(archive.extractfile(name).read(), (root / sample["review"]).read_bytes())
                review = gdal.Open(str(root / sample["review"]))
                self.assertEqual(review.RasterCount, 3)
                rgb = review.ReadAsArray()
                self.assertTrue(np.any((rgb[0] > rgb[1]) & (rgb[1] == rgb[2])))

    def test_alpha_validity_and_multiband_rotations(self):
        path = str(self.directory / "rgba.tif")
        source = gdal.GetDriverByName("GTiff").Create(path, 246, 72, 4, gdal.GDT_Byte)
        source.SetGeoTransform(self.transform)
        source.SetProjection(self.raster.crs().toWkt())
        y, x = np.indices((72, 246))
        data = np.array([x % 255, y % 255, (x + y) % 255, 255 * ((x + y) % 3 != 0)], dtype=np.uint8)
        colors = [gdal.GCI_RedBand, gdal.GCI_GreenBand, gdal.GCI_BlueBand, gdal.GCI_AlphaBand]
        for n, color in enumerate(colors, 1):
            band = source.GetRasterBand(n)
            band.SetColorInterpretation(color)
            band.WriteArray(data[n - 1])
        source = None
        layer = QgsProject.instance().addMapLayer(QgsRasterLayer(path, "rgba", "gdal"))
        for single in (2, None):
            directory, manifest = self.export(raster_id=layer.id(), single_band=single, limit=1,
                                              export_rotations=True, write_review=False)
            self.assertEqual(manifest["exported"], 4)
            for sample in manifest["samples"]:
                x, y, w, h = sample["window"]
                turns = -sample["rotation_clockwise"] // 90
                expected = np.rot90(data[:, y:y + h, x:x + w], turns, axes=(1, 2))
                valid = expected[3] > 0
                tif, png = gdal.Open(str(directory / sample["tif"])), gdal.Open(str(directory / sample["png"]))
                np.testing.assert_array_equal(tif.ReadAsArray(), expected[single - 1] if single else expected)
                np.testing.assert_array_equal(tif.GetRasterBand(1).GetMaskBand().ReadAsArray() > 0, valid)
                np.testing.assert_array_equal(png.ReadAsArray(), np.where(valid, expected[1] if single else expected[:3], 0))

    def test_write_failure_discards_the_whole_rotation_set(self):
        with patch("treeangle.jobs.write_rotated_tiff", side_effect=OSError("SIMULATED WRITE FAILURE")):
            result = self.run_job(single_band=2, limit=1, export_rotations=True, split_percentages=(100, 0, 0))
        directory = Path(result["output_dir"])
        self.assertTrue(result["errors"])
        self.assertEqual(result["exported"], 0)
        self.assertTrue((directory / "INCOMPLETE.txt").is_file())
        self.assertEqual(list(directory.rglob("*.tif")) + list(directory.rglob("*.png")), [])
        self.assertEqual(json.loads((directory / "png/train/_annotations.coco.json").read_text())["images"], [])

    def test_null_and_offset_families(self):
        areas = QgsProject.instance().addMapLayer(QgsVectorLayer("Polygon?crs=EPSG:32611", "area", "memory"))
        ring = [(150, 41), (240, 41), (240, 70), (150, 70), (150, 41)]
        feature = QgsFeature()
        feature.setGeometry(polygon([pixel_to_world(p, self.transform) for p in ring]))
        areas.dataProvider().addFeatures([feature])
        directory, manifest = self.export(single_band=4, split_percentages=(70, 0, 30),
                                          split_rules={name: SplitRule(rotations="all") for name in SPLIT_NAMES},
                                          crop_mode="fixed", fixed_size=13, fixed_height=9,
                                          limit=1, offsets_per_tree=1, offset_min_px=2, offset_max_px=4,
                                          area_sample_count=2, sample_area_layer_id=areas.id(), stretch="percentile")
        families = {}
        for sample in manifest["samples"]:
            families.setdefault(sample["sample_kind"], set()).add(sample["split"])
            self.assertEqual(sample["window"][2:], [13, 9])
            self.assertEqual(sample["tif_size"], [9, 13] if sample["rotation_clockwise"] % 180 else [13, 9])
            if sample["sample_kind"] == "null":
                self.assertEqual(sample["annotations"], [])
                clean, review = gdal.Open(str(directory / sample["png"])), gdal.Open(str(directory / sample["review"]))
                self.assertEqual(review.RasterCount, 1)
                np.testing.assert_array_equal(review.ReadAsArray(), clean.ReadAsArray())
        self.assertEqual(manifest["exported"], 16)
        self.assertEqual(families["centered"], families["offset"])
        self.assertEqual(len(families["null"]), 1)
        self.assertEqual(manifest["split_counts"]["validation"], 0)
        empty = json.loads((directory / "png/validate/_annotations.coco.json").read_text())
        self.assertEqual((empty["annotations"], empty["images"]), ([], []))

    def test_dialog_settings_round_trip(self):
        with patch("treeangle.frontend.QgsSettings") as settings:
            settings.return_value.value.return_value = "{}"
            dialog = ExportDialog(self.iface)
            dialog.output.setText(str(self.directory))
            dialog.band_mode.setCurrentIndex(1)
            dialog.single_band.setCurrentIndex(3)
            dialog.rotations.setChecked(True)
            dialog.split_enabled.setChecked(True)
            self.assertFalse(dialog.rotations.isEnabled())
            self.assertEqual([dialog.split_editors[n].rotations.currentData() for n in SPLIT_NAMES],
                             ["all", "none", "none"])
            dialog.run_name.setText("Aquilone size review")
            dialog.edge_height.setValue(3.5)
            editor = dialog.split_editors["validation"]
            editor.measure.setCurrentIndex(editor.measure.findData("box_px"))
            editor.min_keypoints.setValue(1)
            editor.target_min_keypoints.setValue(4)
            editor.target_max_size.setValue(72.5)
            editor.rotations.setCurrentIndex(editor.rotations.findData("90+270"))
            for spin, value in zip(dialog.percentages, (65, 17.5, 17.5)):
                spin.setValue(value)
            dialog.accept()
            self.assertEqual(dialog.options.single_band, 4)
            self.assertEqual(dialog.options.split_percentages, (65, 17.5, 17.5))
            self.assertTrue(dialog.options.export_rotations)
            self.assertEqual(dialog.options.run_name, "Aquilone size review")
            expected_rule = SplitRule(size_measure="box_px", min_keypoints=1, target_min_keypoints=4,
                                      target_max_size=72.5, rotations="90+270")
            self.assertEqual(dialog.options.split_rules["validation"], expected_rule)
            settings.return_value.value.return_value = settings.return_value.setValue.call_args.args[1]
            restored = ExportDialog(self.iface)
            self.assertEqual(restored.band_mode.currentIndex(), 1)
            self.assertEqual(restored.single_band.currentData(), 4)
            self.assertTrue(restored.rotations.isChecked() and restored.split_enabled.isChecked())
            self.assertEqual([s.value() for s in restored.percentages], [65, 17.5, 17.5])
            self.assertEqual(restored.split_editors["validation"].rule(), expected_rule)
            self.assertEqual(restored.edge_height.value(), 3.5)
            restored.band_mode.setCurrentIndex(2)
            restored.webdataset.setChecked(True)
            restored.shard_size.setValue(64)
            restored.output.setText(str(self.directory))
            restored.accept()
            self.assertTrue(restored.options.separate_bands and restored.options.webdataset)
            self.assertIsNone(restored.options.single_band)
            settings.return_value.value.return_value = settings.return_value.setValue.call_args.args[1]
            again = ExportDialog(self.iface)
            self.assertEqual(again.band_mode.currentIndex(), 2)
            self.assertTrue(again.webdataset.isChecked())
            self.assertEqual(again.shard_size.value(), 64)

    def wait_for_preview(self, browser):
        deadline = monotonic() + 10
        while browser.task is not None or browser.timer.isActive():
            self.assertLess(monotonic(), deadline, "CROP PREVIEW TIMED OUT")
            QTest.qWait(10)

    def test_browser_matches_exported_rgb_band_pngs_and_neighbor_labels(self):
        width, height = 31, 19
        with patch("treeangle.frontend.QgsSettings") as settings:
            settings.return_value.value.return_value = json.dumps({
                "raster_id": self.raster.id(), "fixed_size": width, "fixed_height": height,
                "selected": True, "limit": 1, "separate_bands": True, "png_max_size": 17,
                "stretch": "percentile", "rgb_bands": [4, 3, 2]})
            dialog = ExportDialog(self.iface)
        dialog.mode.setCurrentIndex(dialog.mode.findData("fixed"))
        dialog.open_crop_browser()
        browser = dialog.browser
        browser.refresh()
        self.wait_for_preview(browser)
        self.assertEqual(browser.target_id, "0")
        self.assertEqual(browser.position.maximum(), 8)
        self.assertTrue(browser.details.text().startswith("31 × 19 source px   ·   17 × 10 PNG px"), browser.details.text())
        self.assertFalse(list(self.directory.glob("run_*")))
        self.assertEqual(len(browser.ranges), 1)
        browser.next.click()
        self.assertEqual(browser.target_id, "1")
        browser.previous.click()
        self.wait_for_preview(browser)
        self.assertEqual(browser.target_id, "0")
        self.assertEqual(len(browser.ranges), 1)

        args = dict(limit=1, crop_mode="fixed", fixed_size=width, fixed_height=height, png_max_size=17,
                    rgb_bands=(4, 3, 2), separate_bands=True, stretch="percentile")
        root, manifest = self.export(**args)
        sample = manifest["samples"][0]
        self.assertEqual(sample["window"], browser.sample["window"])
        exported = json.loads((root / "png/_annotations.coco.json").read_text())
        anns = [a for a in exported["annotations"] if a["image_id"] == sample["image_id"]]
        self.assertEqual([a["tree_id"] for a in anns], ["0", "bridge"])
        for a, b in zip(anns, browser.annotations, strict=True):
            self.assertEqual((a["bbox"], a["keypoints"]), (b["bbox"], b["keypoints"]))
        self.assertFalse(browser.view.item.pixmap().toImage() == browser.image)
        browser.overlay.setChecked(False)
        for view, filename in [(0, sample["png"]), (4, sample["band_pngs"]["tb04"])]:
            browser.band.setCurrentIndex(view)
            browser.refresh()
            self.wait_for_preview(browser)
            expected = QImage(str(root / filename)).convertToFormat(browser.image.format())
            self.assertEqual(expected, browser.image)
            self.assertEqual(browser.view.item.pixmap().toImage().convertToFormat(expected.format()), expected)
        for mode in (0, 1):
            dialog.band_mode.setCurrentIndex(mode)
            dialog.single_band.setCurrentIndex(3)
            browser.refresh()
            self.wait_for_preview(browser)
            expected = sample["band_pngs"]["tb04"] if mode else sample["png"]
            self.assertEqual(QImage(str(root / expected)).convertToFormat(browser.image.format()), browser.image)
        dialog.reject()
        dialog.deleteLater()

    def test_modeless_browser_navigation_size_edits_and_removed_sources(self):
        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(self.raster.crs())
        self.iface.mapCanvas = lambda: canvas
        plugin = TreeAnglePlugin(self.iface)
        with patch("treeangle.frontend.QgsSettings") as settings:
            settings.return_value.value.return_value = '{"fixed_size":32,"stretch":"byte"}'
            plugin.show_crop_browser()
        dialog = plugin._export_dialog
        self.assertFalse(dialog.isModal())
        self.assertEqual(dialog.mode.currentData(), "fixed")
        browser = dialog.browser
        browser.refresh()
        self.wait_for_preview(browser)
        self.assertEqual(browser.sample["window"][2:], [32, 32])
        dialog.height_px.setFocus()
        with patch("treeangle.frontend.QMessageBox.warning") as warning:
            QTest.keyClick(dialog.height_px, Qt.Key.Key_Return)
            warning.assert_not_called()
        browser.previous.click()
        self.wait_for_preview(browser)
        self.assertEqual(browser.target_id, "bridge")
        self.assertIn("skips this tree", browser.details.text())
        dialog.fixed.setValue(60)
        dialog.height_px.setValue(21)
        browser.refresh()
        self.wait_for_preview(browser)
        self.assertEqual(browser.target_id, "bridge")
        self.assertEqual(browser.sample["window"][2:], [60, 21])
        self.assertNotIn("skips this tree", browser.details.text())
        browser.next.click()
        self.wait_for_preview(browser)
        self.assertEqual(browser.target_id, "0")
        self.assertEqual(browser.sample["window"][0], 0)
        browser.locate.click()
        self.assertTrue(all(canvas.extent().buffered(1e-7).contains(QgsPointXY(*p))
                            for p in browser.sample["corners"]))
        dialog.fixed.setValue(300)
        browser.refresh()
        self.assertTrue(browser.image.isNull())
        self.assertTrue(browser.next.isEnabled())
        self.assertFalse(browser.locate.isEnabled())
        dialog.fixed.setValue(32)
        dialog.selected.setChecked(True)
        self.kites.removeSelection()
        browser.refresh()
        self.assertEqual(browser.position.maximum(), 0)
        self.assertFalse(browser.next.isEnabled())
        feature = next(self.kites.getFeatures())
        self.kites.selectByIds([feature.id()])
        self.assertTrue(browser.timer.isActive())
        browser.refresh()
        self.assertEqual(browser.target_id, feature["tree_id"])
        self.kites.startEditing()
        self.kites.changeAttributeValue(feature.id(), self.kites.fields().indexFromName("tree_id"), "edited")
        browser.refresh()
        self.assertEqual(browser.target_id, "edited")
        self.kites.rollBack()
        QgsProject.instance().removeMapLayer(self.raster.id())
        browser.refresh()
        self.assertTrue(browser.image.isNull())
        self.assertFalse(browser.next.isEnabled())
        plugin.show_export_dialog()
        self.assertIs(plugin._export_dialog, dialog)
        dialog.reject()
        self.assertIsNone(plugin._export_dialog)
        self.assertFalse(list(self.directory.glob("run_*")))

    def test_transitive_window_overlap_and_zero_percent(self):
        samples = [{"window": [x, 0, 10, 10]} for x in (0, 9, 18, 28)]
        assign_geographic_splits(samples, (0, 75, 25), "run")
        self.assertEqual([s["split"] for s in samples], ["validation"] * 3 + ["test"])
        assign_geographic_splits(samples[:3], (10, 20, 70), "run")
        self.assertEqual({s["split"] for s in samples[:3]}, {"test"})
        with self.assertRaises(ValueError):
            replace(self.options, split_percentages=(70, 20, 20)).validate()

    def test_split_rules_and_edge_slivers_reach_all_export_streams(self):
        rules = {
            "train": SplitRule(min_size=9, max_size=10, min_keypoints=4, rotations="random_two"),
            "validation": SplitRule(size_measure="box_px", target_min_size=4, target_max_size=5, rotations="270"),
            "test": SplitRule(target_min_keypoints=4, rotations="90+180"),
        }
        root, manifest = self.export(limit=4, split_percentages=(50, 25, 25), split_rules=rules,
                                     run_name="Band and size review", png_max_size=7, edge_min_height_px=2,
                                     separate_bands=True, webdataset=True)
        self.assertEqual(root.name, "Band and size review")
        run = json.loads((root / "run.json").read_text())
        self.assertNotEqual(run["export_id"], root.name)
        self.assertEqual(manifest["filtered_crops"], [])
        self.assertEqual(manifest["split_crop_counts"], {"train": 2, "validation": 1, "test": 1})
        self.assertEqual(manifest["split_counts"], {"train": 6, "validation": 2, "test": 3})
        families = {}
        joined = set()
        for split in SPLIT_NAMES:
            folder = "validate" if split == "validation" else split
            coco = json.loads((root / "png" / folder / "_annotations.coco.json").read_text())
            self.assertEqual(len(coco["images"]), manifest["split_counts"][split] * 5)
            self.assertNotIn("bridge", {ann["tree_id"] for ann in coco["annotations"]})
            for s in (s for s in manifest["samples"] if s["split"] == split):
                tree = s["target_tree_id"]
                families.setdefault(tree, []).append(s["rotation_clockwise"])
                if tree in ("0", "1"):
                    self.assertEqual(s["omitted_edge_tree_ids"], ["bridge"])
                    joined.add((split, s["split_group"]))
                self.assertEqual([a["tree_id"] for a in s["annotations"]], [tree])
                label = json.loads((root / s["labels"]).read_text())
                self.assertEqual([a["tree_id"] for a in label["annotations"]], [tree])
                self.assertEqual([a["tree_id"] for a in label["preview"]["annotations"]], [tree])
                self.assertTrue(all((root / f).is_file() for f in s["reviews"].values()))
                with tarfile.open(root / s["shard"]) as tar:
                    data = json.load(tar.extractfile(Path(s["labels"]).name))
                    self.assertEqual(data["annotations"], label["annotations"])
        self.assertEqual(len(joined), 1)
        for s in (s for s in manifest["samples"] if s["rotation_clockwise"] == 0):
            self.assertEqual(tuple(families[s["target_tree_id"]]),
                             rotation_angles(rules[s["split"]].rotations, self.options.sample_seed, s["sample_id"]))
        with self.assertRaisesRegex(ValueError, "ALREADY EXISTS"):
            self.run_job(run_name=root.name)
        self.assertEqual(json.loads((root / "manifest.json").read_text()), manifest)

    def test_target_and_neighbor_filters_use_actual_in_frame_landmarks(self):
        layer, vectors = self.review_source()
        QgsProject.instance().addMapLayer(layer)
        original = {f["tree_id"]: f for f in layer.getFeatures()}
        for tree_id, visibility in (("0", 1), ("1", 0)):
            feature = original[tree_id]
            pose = TreePose.from_feature(feature)
            pose = pose.with_point(0, pose.points[0] if visibility else None, visibility)
            save_pose(layer, vectors, feature.id(), pose)
        layer.selectByIds([original[n].id() for n in ("0", "1")])
        params = dict(kite_layer_ids=(layer.id(),), split_percentages=(0, 100, 0))
        def export_validation(**limits):
            return self.export(**params, split_rules={"validation": SplitRule(**limits)})[1]

        target_only = export_validation(target_min_keypoints=4)
        self.assertEqual([s["target_tree_id"] for s in target_only["samples"]], ["0"])
        self.assertEqual([s["target_tree_id"] for s in target_only["filtered_crops"]], ["1"])
        self.assertEqual({a["tree_id"] for a in target_only["samples"][0]["annotations"]}, {"0", "bridge"})
        self.assertEqual(export_validation(min_keypoints=1)["samples"], [])
        physical = export_validation(target_min_size=9, target_max_size=10)
        self.assertEqual([s["target_tree_id"] for s in physical["samples"]], ["0"])
        pixels = export_validation(size_measure="box_px", target_min_size=8, target_max_size=9)
        self.assertEqual({s["target_tree_id"] for s in pixels["samples"]}, {"0", "1"})
        self.assertEqual(len(export_validation(min_size=9, max_size=10)["filtered_crops"]), 2)

    def test_constraints_route_geographic_groups_and_report_conflicts(self):
        samples = [{"sample_id": str(i), "window": [x, 0, 10, 10]} for i, x in enumerate((0, 9, 30, 50, 70))]
        eligible = {"0": ["test"], "1": ["train"], "2": ["validation"], "3": ["train"], "4": []}
        assign_geographic_splits(samples, (50, 25, 25), "test_run", eligibility=eligible)
        self.assertEqual([s.get("split") for s in samples], ["test", None, "validation", "train", None])
        self.assertEqual(samples[0]["split_group"], samples[1]["split_group"])
        assign_geographic_splits(samples, (50, 25, 25), "another_run",
                                 eligibility={s["sample_id"]: [] for s in samples})
        self.assertTrue(all("split" not in s for s in samples))
        self.assertTrue(SplitRule(min_keypoints=4).accepts([]))
        self.assertFalse(SplitRule(target_min_keypoints=4).accepts([]))
        for choice, count in (("random_one", 1), ("random_two", 2)):
            rotations = {rotation_angles(choice, 44, f"tile_{i}") for i in range(30)}
            self.assertGreater(len(rotations), 1)
            self.assertTrue(all(a[0] == 0 and len(set(a)) == len(a) == count + 1 for a in rotations))
            self.assertEqual(rotations, {rotation_angles(choice, 44, f"tile_{i}") for i in reversed(range(30))})
        for name in ("..", "../outside", "/absolute", "sub/folder", "C:\\outside"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                replace(self.options, run_name=name).validate()
        self.kites.selectByIds([f.id() for f in self.kites.getFeatures() if f["tree_id"] in {"0", "bridge"}])
        _, manifest = self.export(split_percentages=(80, 20, 0), split_rules={
            "train": SplitRule(size_measure="box_px", target_max_size=10, rotations="none"),
            "validation": SplitRule(size_measure="box_px", target_min_size=40)})
        self.assertEqual([s["target_tree_id"] for s in manifest["samples"]], ["0"])
        excluded, = manifest["filtered_crops"]
        self.assertEqual((excluded["target_tree_id"], excluded["eligible_splits"], excluded["reason"]),
                         ("bridge", ["validation"], "geographic group assigned elsewhere"))
        self.kites.selectByIds([f.id() for f in self.kites.getFeatures() if f["tree_id"] == "bridge"])
        _, clipped = self.export(crop_mode="fixed", fixed_size=13, split_percentages=(0, 100, 0),
                                 split_rules={"validation": SplitRule(target_min_keypoints=1)})
        self.assertEqual(clipped["samples"], [])
        self.assertEqual(clipped["filtered_crops"][0]["reason"], "centered target missing or clipped")

    def test_edge_width_cutoff_keeps_equal_boxes_and_fully_contained_neighbors(self):
        params = dict(limit=1, png_max_size=7, write_review=False, single_band=4)
        _, equal = self.export(**params, edge_min_width_px=7)
        self.assertEqual({a["tree_id"] for a in equal["samples"][0]["annotations"]}, {"0", "bridge"})
        _, narrower = self.export(**params, edge_min_width_px=7.1)
        self.assertEqual([a["tree_id"] for a in narrower["samples"][0]["annotations"]], ["0"])
        _, contained = self.export(**params, edge_min_width_px=100, crop_mode="fixed", fixed_size=60)
        sample = contained["samples"][0]
        self.assertEqual({a["tree_id"] for a in sample["annotations"]}, {"0", "1", "bridge"})
        self.assertEqual(sample["omitted_edge_tree_ids"], [])
