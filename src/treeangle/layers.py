""" 

persistence for annkites (annotation kites) and derived fall_vectors 


"""

from __future__ import annotations 

from pathlib import Path 
from dataclasses import dataclass 
from typing import Literal 
from datetime import datetime, timezone 
from uuid import uuid4
from functools import lru_cache 

from qgis.PyQt.QtCore import QMetaType 
from qgis.core import (
        Qgis, 
        QgsArrowSymbolLayer, 
        QgsCoordinateReferenceSystem, 
        QgsFeature, 
        QgsFeatureRequest, 
        QgsField, 
        QgsFields, 
        QgsFillSymbol, 
        QgsGeometry, 
        QgsLineSymbol, 
        QgsPointXY, 
        QgsProject, 
        QgsSingleSymbolRenderer,
        QgsVectorDataProvider, 
        QgsVectorFileWriter, 
        QgsVectorLayer
        )

from .landmarks import BOX_FIELD, LINK_FIELD, VIS_FIELDS, TreePose, value
from .geometry import KiteMetrics, measure
from .damage_classes import (
        DAMAGE_FIELDS,
        Confidence,
        GroundType,
        DamageClass, 
        Exposure, 
        Health, 
        TreeType
        )


LayerSpecies = Literal["fallvec", "annkite"]



STRING_FIELD = QMetaType.Type.QString 
DOUBLE_FIELD = QMetaType.Type.Double 

SCHEMA_VERSION = "2.0"
DEFAULT_LAYER_NAME = "kites"
DEFAULT_VECTOR_NAME = "fall_vectors"
FALL_VECTOR_SUFFIX = "_fall_vectors"
FALL_VECTOR_FIELDS = (
    "tree_id",
    "schema_version",
    "tree_h_m",
    "fall_az",
    "fall_dir",
    "wind_from",
    "damage_class_id",
    "damage_class_name",
    "created_at",
    "updated_at",
    "source_name",
    "source_uri",
    "source_crs",
    "mosaic_id",
    "bundle_id",
    "tile_id",
)
ROLE_FIELDS = (
        ("p0_x","p0_y"), # base 
        ("p1_x", "p1_y"), # tip
        ("p2_x", "p2_y"), # left crown 
        ("p3_x", "p3_y"), # right crown 
        )

FALL_ARROW = {
        "start_width_px": 1.00, 
        "width_px": 1.0, 
        "head_length_px": 4.0, 
        "head_height_px": 4.0, 
        "color": "211, 47, 47, 235"
        } 

KITE = {
        "color": "255,152,0,45",
        "outline_color": "239,108,0,235",
        "outline_width": "0.6"
        }


def field_names(layer: LayerSpecies) -> frozenset[str]:
    if layer == "fallvec":
        fields = _fall_vector_fields()
    elif layer == "annkite":
        fields = _ann_kite_fields()
    else:
        raise ValueError(f"Unknown layer species: {layer}")

    return frozenset(
        field.name()
        for field in fields.toList()
        )
#======================================================================================#
# ANNOTATION LAYER 
#======================================================================================#

@dataclass(frozen=True, slots=True)
class RasterSource: 
    layer_id: str = ""
    name: str = ""
    uri: str = ""
    crs_authid: str = ""

def _ann_kite_fields() -> QgsFields: 
    fields = QgsFields()
    definitions = (
            QgsField("tree_id", STRING_FIELD, len=36),
            QgsField("schema_version", STRING_FIELD, len=12),
            QgsField("p0_x", DOUBLE_FIELD),
            QgsField("p0_y", DOUBLE_FIELD),
            QgsField("p1_x", DOUBLE_FIELD),
            QgsField("p1_y", DOUBLE_FIELD),
            QgsField("p2_x", DOUBLE_FIELD),
            QgsField("p2_y", DOUBLE_FIELD),
            QgsField("p3_x", DOUBLE_FIELD),
            QgsField("p3_y", DOUBLE_FIELD),
            QgsField("tree_h_m", DOUBLE_FIELD),
            QgsField("crown_w_m", DOUBLE_FIELD),
            QgsField("fall_az", DOUBLE_FIELD),
            QgsField("fall_dir", STRING_FIELD, len=4),
            QgsField("wind_from", DOUBLE_FIELD),
            QgsField("kite_area", DOUBLE_FIELD),
            QgsField("damage_class_id", STRING_FIELD, len=36),
            QgsField("damage_class_name", STRING_FIELD, len=100),
            QgsField("failure_mode", STRING_FIELD, len=32),
            QgsField("branch_loss_class", STRING_FIELD, len=24),
            QgsField("root_plate_visible", STRING_FIELD, len=8),
            QgsField("crown_intactness", STRING_FIELD, len=24),
            QgsField("exposure", STRING_FIELD, len=12),
            QgsField("ground_type", STRING_FIELD, len=16),
            QgsField("health_of_tree", STRING_FIELD, len=16),
            QgsField("tree_type", STRING_FIELD, len=16),
            QgsField("confidence", STRING_FIELD, len=12),
            QgsField("notes", STRING_FIELD),
            QgsField("annotator", STRING_FIELD, len=100),

            QgsField("created_at", STRING_FIELD, len=32),
            QgsField("updated_at", STRING_FIELD, len=32),
            QgsField("source_name", STRING_FIELD),
            QgsField("source_uri", STRING_FIELD),
            QgsField("source_crs", STRING_FIELD, len=64),
            QgsField("mosaic_id", STRING_FIELD, len=128),
            QgsField("bundle_id", STRING_FIELD, len=128),
        )
    for field in (*definitions, *pose_fields()):
        fields.append(field)
    return fields


def pose_fields():
    return [*(QgsField(name, QMetaType.Type.Int) for name in VIS_FIELDS),
            QgsField(BOX_FIELD, STRING_FIELD), QgsField(LINK_FIELD, STRING_FIELD)]


def ensure_pose_fields(layer):
    missing = [f for f in pose_fields() if layer.fields().indexOf(f.name()) < 0]
    if not missing:
        return
    if layer.isEditable():
        layer.beginEditCommand("add landmark fields")
        if not all(layer.addAttribute(f) for f in missing):
            layer.destroyEditCommand()
            raise RuntimeError("COULD NOT ADD LANDMARK FIELDS")
        layer.endEditCommand()
    elif not data_provider(layer).addAttributes(missing):
        raise RuntimeError("COULD NOT ADD LANDMARK FIELDS")
    layer.updateFields()


def is_kite(layer) -> bool: 
    if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
        return False 
    if layer.geometryType() != Qgis.GeometryType.Polygon: 
        return False 
    names = (field.name() for field in layer.fields().toList()) 
    return (field_names("annkite") - {*VIS_FIELDS, BOX_FIELD, LINK_FIELD}).issubset(names)

def open_layer(
        path: str, 
        crs: QgsCoordinateReferenceSystem, 
        source: RasterSource, 
        layer_name: str = DEFAULT_LAYER_NAME
        ) -> QgsVectorLayer:
    """ create or open annotation layer for kite creation """

    path_obj = Path(path).expanduser().resolve()
    uri = f"{path_obj}|layername={layer_name}"
    
    # hand existing package
    if path_obj.exists():
        existing = QgsVectorLayer(uri, layer_name, "ogr")
        if not existing.isValid():
            raise ValueError(
                    "the selected geopackage does not have kite layer." 
                    "choose a new filename; this program will not modify older file."
                    )
        if not is_kite(existing):
            missing = sorted(
                    field_names("annkite")
                    - {
                        field.name() 
                        for field in existing.fields()
                        }
                    ) 
            raise ValueError(
                    "the existing layer is not a compatable kite layer:"
                    f"missing: {','.join(missing)}"
                    )
        _configure_kite_layer(existing, source)
        return existing 
    path_obj.parent.mkdir(parents=True, exist_ok=True)
    memory = QgsVectorLayer("Polygon", layer_name, "memory")
    memory.setCrs(crs)
    data_provider(memory).addAttributes(list(_ann_kite_fields().toList()))
    memory.updateFields()

    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = layer_name 
    options.fileEncoding = "UTF-8"
    options.actionOnExistingFile =(
            QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
            )
    project = QgsProject.instance()
    if project is None: 
        raise RuntimeError("cannot find project instance...")
    result = QgsVectorFileWriter.writeAsVectorFormatV3(
            memory, 
            str(path_obj), 
            project.transformContext(), 
            options,
        )
    if result[0] != QgsVectorFileWriter.WriterError.NoError:
        raise RuntimeError(f"could not create geopackage layer: {result[1]}")

    layer = QgsVectorLayer(uri, layer_name, "ogr")
    if not layer.isValid():
        raise RuntimeError(f"QGIS could not open the new layer at {path_obj}")

    _configure_kite_layer(layer, source)
    return layer 

def _configure_kite_layer(layer: QgsVectorLayer, source: RasterSource) -> None: 
    layer.setCustomProperty("treeangle/schema_version", SCHEMA_VERSION) 
    layer.setCustomProperty("treeangle/geometry_model","four_point_kite")
    layer.setCustomProperty("treeangle/source_layer_id", source.layer_id)
    layer.setCustomProperty("treeangle/source_name", source.name)
    layer.setCustomProperty("treeangle/source_uri",source.uri)
    layer.setCustomProperty("treeangle/source_crs", source.crs_authid)

    aliases = {
            "p0_x": "base x", 
            "p0_y": "base y", 
            "p1_x": "tip x",
            "p1_y": "top y",
            "p2_x": "crown_l x",
            "p2_y": "crown_l y",
            "p3_x": "crown_r x",
            "p3_y": "crown_r y",
            "tree_h_m": "tree height/major axis (m)",
            "crown_w_m": "crown width/minor axis (m)",
            "fall_az": "fall azimuth (degrees)",
            "wind_from": "inferred wind direction from fall_az (degrees)",
            "kite_area": "kite area (sqm)"
            } 

    for field_name, alias in aliases.items():
        index = layer.fields().indexOf(field_name)
        if index >= 0: 
            layer.setFieldAlias(index, alias)

    symbol = QgsFillSymbol.createSimple(
            {
                "color": KITE["color"], 
                "outline_color": KITE["outline_color"], 
                "outline_width": KITE["outline_width"]
            }

            )
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    layer.triggerRepaint()

def source_from(layer: QgsVectorLayer) -> RasterSource:  
    return RasterSource(
        layer_id=str(layer.customProperty("treeangle/source_layer_id", "")),
        name=str(layer.customProperty("treeangle/source_name", "")),
        uri=str(layer.customProperty("treeangle/source_uri", "")),
        crs_authid=str(layer.customProperty("treeangle/source_crs", "")),
    )

def points_from(feature: QgsFeature):
    return list(TreePose.from_feature(feature).points)


def kite_geometry(points: list[QgsPointXY]) -> QgsGeometry: 
    if len(points) != 4: 
        raise ValueError("expects 4 points to build a kite!")
    base, tip, left, right = points 
    return QgsGeometry.fromPolygonXY([[base, left, tip, right, base]])

def create_kite_feature(
        layer: QgsVectorLayer, 
        points: list[QgsPointXY],
        measurements: KiteMetrics, 
        damage_class: DamageClass, 
        source: RasterSource,
        *, pose=None,
    ) -> QgsFeature:
    if pose is None:
        pose = TreePose(tuple(points), (2, 2, 2, 2))
    if pose.box is not None or 1 in pose.visibility:
        ensure_pose_fields(layer)
    now = _utc_now() 
    values: dict[str, object] = {
            "tree_id": str(uuid4()), 
            "schema_version": SCHEMA_VERSION, 
            "damage_class_id": damage_class.class_id, 
            "damage_class_name": damage_class.name, 
            "created_at": now, 
            "updated_at": now, 
            "source_name": source.name, 
            "source_uri": source.uri, 
            "source_crs": source.crs_authid or layer.crs().authid(), 
            "mosaic_id": damage_class.mosaic_id, 
            "bundle_id": damage_class.bundle_id,
            "tile_id": damage_class.tile_id,
            **pose.fields(),
            **_metric_values(measurements),
            **damage_class.attributes.as_storage_dict(),
        }
    feature = QgsFeature(layer.fields())
    feature.setGeometry(pose.geometry())
    for name, value in values.items():
        if layer.fields().indexOf(name) >= 0: 
            feature[name] = value 
    return feature 

def add_feature_now(layer: QgsVectorLayer, feature: QgsFeature) -> int: 
    if layer.isEditable():
        if not layer.addFeature(feature):
            raise RuntimeError("qgis rejected this new feature...")
        return feature.id() 
    success, added = data_provider(layer).addFeatures([feature])
    if not success or not added:
        raise RuntimeError("the geopackage provider rejected the new feature...")
    layer.updateExtents()
    layer.triggerRepaint()
    return added[0].id()

def delete_feature_now(layer: QgsVectorLayer, feature_id: int) -> None: 
    if layer.isEditable():
        success = layer.deleteFeature(feature_id)
    else: 
        success = data_provider(layer).deleteFeatures([feature_id])
    if not success: 
        raise RuntimeError("qgis could not roll back the annotation feature...")

    layer.updateExtents()
    layer.triggerRepaint()

def update_kite_geometry(layer, feature_id, points, measurements, *, pose=None):
    if pose is None:
        original = TreePose.from_feature(layer.getFeature(feature_id))
        pose = TreePose(tuple(points), original.visibility, original.box)
    if pose.box is not None or 1 in pose.visibility:
        ensure_pose_fields(layer)
    values = {**pose.fields(), **_metric_values(measurements), "updated_at": _utc_now()}
    _write_kite(layer, feature_id, pose.geometry(), values)


def _write_kite(layer, feature_id, geometry, values):
    indexed = {layer.fields().indexOf(name): v for name, v in values.items()
               if layer.fields().indexOf(name) >= 0}
    if layer.isEditable():
        layer.beginEditCommand("edit tree landmarks")
        if layer.changeGeometry(feature_id, geometry) and layer.changeAttributeValues(feature_id, indexed):
            layer.endEditCommand()
        else:
            layer.destroyEditCommand()
            raise RuntimeError("COULD NOT UPDATE THE TREE")
    elif not data_provider(layer).changeFeatures({feature_id: indexed}, {feature_id: geometry}):
        raise RuntimeError("COULD NOT UPDATE THE TREE")
    layer.updateExtents()
    layer.triggerRepaint()


def save_pose(layer, vectors, fid, pose):
    original = layer.getFeature(fid)
    metrics = measure(*pose.points, layer.crs(), explicit_box=pose.box is not None)
    update_kite_geometry(layer, fid, pose.points, metrics, pose=pose)
    try:
        upsert_fall_vector(vectors, layer.getFeature(fid), pose.points)
    except Exception:
        names = [*pose.fields(), *_metric_values(metrics), "updated_at"]
        _write_kite(layer, fid, original.geometry(), {k: value(original, k) for k in names})
        raise


def _metric_values(measurements: KiteMetrics) -> dict[str, object]:
    
    return {
            "tree_h_m": measurements.tree_height_m, 
            "crown_w_m": measurements.crown_width_m, 
            "fall_az": measurements.fall_azimuth_deg, 
            "fall_dir": measurements.fall_direction,
            "wind_from": measurements.wind_from, 
            "kite_area": measurements.kite_area_sqm
            }

def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def data_provider(layer: QgsVectorLayer) -> QgsVectorDataProvider: 
    provider = layer.dataProvider()

    if provider is None: 
        raise RuntimeError(
                f"no data provider can be found for layer: {layer.name()}"
                )
    return provider 
    

#======================================================================================#
# FALL_VECTORS #
# =====================================================================================#
def layer_storage_path(layer: QgsVectorLayer) -> Path: 
    source_path = layer.source().split("|", maxsplit=1)[0]
    if not source_path: 
        raise ValueError("the annotation layer does not have a file-backed source")
    return Path(source_path).expanduser().resolve()

def fall_vector_path(annotation: str | Path | QgsVectorLayer) -> Path: 
    if isinstance(annotation, QgsVectorLayer):
        return fall_vector_path(layer_storage_path(annotation))
    path = Path(annotation).expanduser().resolve()
    return path.with_name(f"{path.stem}{FALL_VECTOR_SUFFIX}.gpkg")

def _fall_vector_fields() -> QgsFields: 
    fields = QgsFields()
    definitions = (
            QgsField("tree_id", STRING_FIELD, len=36),
            QgsField("schema_version", STRING_FIELD, len=12),
            QgsField("tree_h_m", DOUBLE_FIELD),
            QgsField("fall_az", DOUBLE_FIELD),
            QgsField("fall_dir", STRING_FIELD, len=4),
            QgsField("wind_from", DOUBLE_FIELD),
            QgsField("damage_class_id", STRING_FIELD, len=36),
            QgsField("damage_class_name", STRING_FIELD, len=100),
            QgsField("created_at", STRING_FIELD, len=32),
            QgsField("updated_at", STRING_FIELD, len=32),
            QgsField("source_name", STRING_FIELD),
            QgsField("source_uri", STRING_FIELD),
            QgsField("source_crs", STRING_FIELD, len=64),
            QgsField("mosaic_id", STRING_FIELD, len=128),
            QgsField("bundle_id", STRING_FIELD, len=128),
            QgsField("tile_id", STRING_FIELD, len=128),
            )

    for field in definitions: 
        fields.append(field)
    return fields 



def is_fall_vector(layer) -> bool: 
    if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
        return False 
    if layer.geometryType() != Qgis.GeometryType.Line: 
        return False 
    names = {field.name() for field in layer.fields()}
    return field_names("fallvec").issubset(names)

def open_fall_vectors(
        path: str | Path, 
        crs: QgsCoordinateReferenceSystem, 
        layer_name: str = DEFAULT_VECTOR_NAME, 
        ) -> QgsVectorLayer: 
    """ open or create a new compation gpkg """

    path_obj = Path(path).expanduser().resolve()
    uri = f"{path_obj}|layername={layer_name}"
    if path_obj.exists():
        existing = QgsVectorLayer(uri, layer_name, "ogr")
        if not existing.isValid():
            raise ValueError(
                    "the existing fall-vector gpkg is not valid with this schema version"
                    )
        if not is_fall_vector(existing):
            missing = sorted(
                    field_names("fallvec")
                    - {field.name() for field in existing.fields()}
                    )
            detail = f"missing fields: {','.join(missing)}" if missing else "not a line layer"

            raise ValueError(f"the existing fall-vector layer is incompatible: {detail}")

        _configure_fall_vector_layer(existing)
        return existing 

    path_obj.parent.mkdir(parents=True, exist_ok=True)
    memory = QgsVectorLayer("LineString", layer_name, "memory")
    memory.setCrs(crs)
    data_provider(memory).addAttributes(list(_fall_vector_fields().toList()))
    memory.updateFields()

    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = layer_name
    options.fileEncoding = "UTF-8"
    options.actionOnExistingFile = (
        QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
    )
    project = QgsProject.instance()
    if project is None: 
        raise RuntimeError("cannot find project instance...")
    result = QgsVectorFileWriter.writeAsVectorFormatV3(
        memory,
        str(path_obj),
        project.transformContext(),
        options,
    )
    if result[0] != QgsVectorFileWriter.WriterError.NoError:
        raise RuntimeError(f"Could not create fall-vector GeoPackage: {result[1]}")

    layer = QgsVectorLayer(uri, layer_name, "ogr")
    if not layer.isValid():
        raise RuntimeError(f"QGIS could not open the fall-vector layer at {path_obj}")

    _configure_fall_vector_layer(layer)
    return layer


def apply_annotation_values(
        layer: QgsVectorLayer, 
        feature_ids: list[int], 
        damage_class: DamageClass | None = None, 
        *, 
        exposure: Exposure | None = None, 
        confidence: Confidence | None = None, 
        tree_type: TreeType | None = None, 
        ground_type: GroundType | None = None, 
        health: Health | None = None 
        ) -> int: 

    """ apply the selected values to a batch of kites 

        None means a field should remained unchanged 
    """
    if layer.isEditable(): 
        raise RuntimeError(
                "save or discard the layers current edits "
                "before applying new fields"
                )

    if not is_kite(layer): 
        raise ValueError(
                "the selected layer is not a treeangle kite layer"
                )

    if not feature_ids: 
        return 0

    values: dict[str, object] = {}

    if damage_class is not None: 
        values.update(
                damage_class.attributes
                .as_damage_class_storage_dict()
                )

        values.update(
                {
                    "damage_class_id": damage_class.class_id, 
                    "damage_class_name": damage_class.name
                    }
                )

    if exposure is not None:
        values["exposure"] = exposure.value

    if confidence is not None:
        values["confidence"] = confidence.value

    if tree_type is not None:
        values["tree_type"] = tree_type.value

    if ground_type is not None:
        values["ground_type"] = ground_type.value

    if health is not None:
        values["health_of_tree"] = health.value

    if not values:
        return 0

    values["updated_at"] = _utc_now()

    fields = layer.fields() 

    indexed_values = {
            fields.indexOf(name): value
            for name, value in values.items()
            if fields.indexOf(name) >= 0
        }

    changes = {
            feature_id: dict(indexed_values)
            for feature_id in feature_ids
        }
    
    if not data_provider(layer).changeAttributeValues(
            changes 
            ): 
        raise RuntimeError(
                " the geopackage could not update the "
                "selected annotation fields"
                ) 
    layer.triggerRepaint()
    return len(feature_ids)

def apply_damage_class(
        layer: QgsVectorLayer, 
        feature_ids: list[int], 
        damage_class: DamageClass, 
        ) -> int: 
    if not is_kite(layer): 
        raise ValueError(
                "the selected layer is not a TreeAngle kite"
                )

    if not feature_ids: 
        return 0 

    if layer.isEditable(): 
        raise RuntimeError(
                "save or discard the layer's current edits "
                "before applying a class"
                )

    values = damage_class.attributes.as_storage_dict()
    
    #preserves origiunal kite drawer    
    values.pop("annotator", None)

    values.update(
            {
                "damage_class_id": damage_class.class_id, 
                "damage_class_name": damage_class.name, 
                "updated_at": _utc_now(),
                }
            )

    fields = layer.fields()
    
    indexed_values = {
            fields.indexOf(name): value 
            for name, value in values.items()
            if fields.indexOf(name) >= 0
            }

    changes = {
            feature_id: dict(indexed_values)
            for feature_id in feature_ids
            }
    if not data_provider(layer).changeAttributeValues(changes): 
        raise RuntimeError(
                "the geopackage could not update the selected damage classes"
                )

    layer.triggerRepaint()
    return len(feature_ids)

def _configure_fall_vector_layer(layer: QgsVectorLayer) -> None: 
        layer.setCustomProperty("treeangle/schema_version", SCHEMA_VERSION)
        layer.setCustomProperty("treeangle/layer_role","fall_vectors")

        aliases = {
                "tree_h_m": "tree height or vector length (m)", 
                "fall_az": "fall azimuth (degrees)", 
                "wind_from": "inferred wind direction from azimuth (degrees)"
                }

        for field_name, alias in aliases.items():
            index = layer.fields().indexOf(field_name)
            if index >= 0: 
                layer.setFieldAlias(index, alias)

        arrow = QgsArrowSymbolLayer() 

        arrow.setOutputUnit(Qgis.RenderUnit.Pixels)

        arrow.setArrowStartWidth(FALL_ARROW["start_width_px"])
        arrow.setArrowWidth(FALL_ARROW["width_px"])
        arrow.setHeadLength(FALL_ARROW["head_length_px"])
        arrow.setHeadThickness(FALL_ARROW["head_length_px"])
        arrow.setIsCurved(False)
        arrow.setIsRepeated(False)

        arrow_fill = QgsFillSymbol.createSimple(
                {"color": str(FALL_ARROW["color"])}  
                )
        arrow.setSubSymbol(arrow_fill)
        arrow_symbol = QgsLineSymbol()
        arrow_symbol.changeSymbolLayer(0, arrow)
        layer.setRenderer(QgsSingleSymbolRenderer(arrow_symbol))
        layer.triggerRepaint()

def fall_vector_geometry(points: list[QgsPointXY]) -> QgsGeometry: 
        """build the major axis from base to tip"""
        if len(points) != 4 or points[0] is None or points[1] is None or points[0] == points[1]:
            raise ValueError("A FALL VECTOR REQUIRES A DISTINCT BASE AND TIP")

        return QgsGeometry.fromPolylineXY([points[0], points[1]])

def create_fall_vector_feature(
        vector_layer: QgsVectorLayer, 
        annotation_feature: QgsFeature, 
        points: list[QgsPointXY], 
    ) -> QgsFeature: 
    values = {name: annotation_feature[name] for name in vector_layer.fields().names()
              if name != "fid" and annotation_feature.fields().indexOf(name) >= 0}
    values["tree_id"] = _tree_id(annotation_feature)
    values.setdefault("schema_version", SCHEMA_VERSION)
    feature = QgsFeature(vector_layer.fields())
    feature.setGeometry(fall_vector_geometry(points))
    for name, value in values.items():
        if vector_layer.fields().indexOf(name) >= 0:
            feature[name] = value
    return feature

def upsert_fall_vector(
        vector_layer: QgsVectorLayer, 
        annotation_feature: QgsFeature, 
        points: list[QgsPointXY]
    ) -> int | None:
    tree_id = _tree_id(annotation_feature)
    existing = _feature_for_tree_id(vector_layer, tree_id)
    if points[0] is None or points[1] is None or points[0] == points[1]:
        if existing is not None:
            delete_feature_now(vector_layer, existing.id())
        return None
    replacement = create_fall_vector_feature(vector_layer, annotation_feature, points)
    if existing is None:
        return _add_vector_feature(vector_layer, replacement)
    feature_id = int(existing.id())
    _update_vector_feature(vector_layer, feature_id, replacement)
    return feature_id

def synchronize(
    annotation_layer: QgsVectorLayer,
    vector_layer: QgsVectorLayer,
) -> int:
    annotation_tree_ids: set[str] = set()
    count = 0

    iterator = annotation_layer.getFeatures()
    annotation_feature = QgsFeature()

    try:
        while iterator.nextFeature(annotation_feature):
            try:
                tree_id = _tree_id(annotation_feature)
                points = points_from(annotation_feature)
            except (TypeError, ValueError) as error:
                feature_id = int(
                    annotation_feature.id()
                )
                raise ValueError(
                    "Could not reconstruct fall vector "
                    f"for annotation {feature_id}: {error}"
                ) from error

            annotation_tree_ids.add(tree_id)

            if upsert_fall_vector(vector_layer, annotation_feature, points) is not None:
                count += 1
            annotation_feature = QgsFeature()
    finally:
        iterator.close()

    orphan_ids: list[int] = []

    iterator = vector_layer.getFeatures()
    vector_feature = QgsFeature()

    try:
        while iterator.nextFeature(vector_feature):
            tree_id = str(
                vector_feature["tree_id"]
            ).strip()

            if tree_id not in annotation_tree_ids:
                orphan_ids.append(
                    int(vector_feature.id())
                )

            vector_feature = QgsFeature()
    finally:
        iterator.close()

    for feature_id in orphan_ids:
        delete_feature_now(
            vector_layer,
            feature_id,
        )

    return count

def _tree_id(annotation_feature: QgsFeature) -> str: 
        tree_id = str(annotation_feature["tree_id"]).strip()
        if not tree_id: 
            raise ValueError("the annotation feature does not have a tree_id")
        return tree_id 

def _feature_for_tree_id(
    vector_layer: QgsVectorLayer,
    tree_id: str,
) -> QgsFeature | None:
    escaped = tree_id.replace("'", "''")

    request = QgsFeatureRequest().setFilterExpression(
        f'"tree_id" = \'{escaped}\''
    )
    request.setLimit(1)

    iterator = vector_layer.getFeatures(request)
    feature = QgsFeature()

    try:
        if iterator.nextFeature(feature):
            return feature

        return None
    finally:
        iterator.close()

def _add_vector_feature(vector_layer: QgsVectorLayer, feature: QgsFeature) -> int: 
    if vector_layer.isEditable():
        if not vector_layer.addFeature(feature):
            raise RuntimeError("QGIS reected the new fall vector...")
        vector_layer.triggerRepaint()
        return int(feature.id())
    success, added = data_provider(vector_layer).addFeatures([feature])
    if not success or not added: 
        raise RuntimeError("the geopackage provider rejected the fall vector")
    
    vector_layer.updateExtents()
    vector_layer.triggerRepaint()
    return int(added[0].id())

def _update_vector_feature(
        vector_layer: QgsVectorLayer, 
        vector_feature_id: int, 
        replacement: QgsFeature,
    ) -> None: 

        indexed_values = {
                  vector_layer.fields().indexOf(name): replacement[name]
                  for name in (*FALL_VECTOR_FIELDS, *DAMAGE_FIELDS)
                  if vector_layer.fields().indexOf(name) >= 0
            } 

        if vector_layer.isEditable():
            vector_layer.beginEditCommand("update fall vector")
            geometry_ok = vector_layer.changeGeometry(vector_feature_id, replacement.geometry())
            attributes_ok = all(
                vector_layer.changeAttributeValue(vector_feature_id, index, value)
                for index, value in indexed_values.items()
            )
            if geometry_ok and attributes_ok:
                vector_layer.endEditCommand()
            else:
                vector_layer.destroyEditCommand()
                raise RuntimeError("QGIS could not update the fall vector")
        else:
            provider = data_provider(vector_layer)
            if not provider.changeFeatures({vector_feature_id: indexed_values},
                                           {vector_feature_id: replacement.geometry()}):
                raise RuntimeError("COULD NOT UPDATE THE FALL VECTOR")
        vector_layer.updateExtents()
        vector_layer.triggerRepaint()


