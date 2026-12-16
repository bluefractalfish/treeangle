# TreeAngle

TreeAngle is a QGIS plugin for marking fallen trees in aerial imagery. It records tree length, crown width, fall direction, and damage attributes in GeoPackage layers.

## Install

TreeAngle requires QGIS 3.28 or newer.

For the default QGIS 4 profile, run the installer from the TreeAngle checkout.

```sh
bash install/treeangle_install_qgis.sh
```

For QGIS 3, copy `src/treeangle/` into the profile's `python/plugins/treeangle/` directory. Restart QGIS, then enable **TreeAngle** under **Plugins > Manage and Install Plugins**.

## First use

1. Load the raster imagery you want to annotate.
2. Click **OPEN GPKG** and choose where to save the annotations.
3. Click **CREATE CLASS**, enter a short name and the damage attributes, then save it.
4. Select that class from the toolbar.
5. Click **ANNOTATE**.

## Draw a tree

Click four points in this order:

1. Base or trunk break
2. Tree tip
3. Left edge of the crown
4. Right edge of the crown

Click a visible landmark or **Shift+click** an obscured landmark whose position you can locate. Press **S** to skip the current role. Press **Enter** to finish with the landmarks already placed. If any roles are missing, click two opposite corners of the tree's detection box. For a box-only tree, press **Enter** before placing any points.

TreeAngle saves a fall vector and measures length and direction when it has a distinct base and tip. Two crown edges give crown width. A valid four-point kite gives area. Other measurements stay empty. Missing points have empty map coordinates. A tree with zero points still has its own ID, box and damage attributes.

- Right-click or press **Backspace** to undo the last point.
- Press **Escape** to cancel the current kite.

## Damage classes

A damage class is a reusable set of attributes. The selected class is added to every new tree until you choose another one.

- **CREATE CLASS** creates a class.
- **EDIT CLASS** changes the saved class template.
- **DELETE CLASS** removes the template. Existing annotations are not deleted.
- **APPLY CLASS** assigns the active class to selected kites.

Editing a class does not automatically change trees already annotated with it. Select those trees and use **APPLY CLASS** if they should receive the new values.

## Select and edit trees

With **SELECT KITES** active, click a kite to add it to the selection. Click it again to deselect it. Drag a rectangle to add every kite touching the rectangle. Clicking empty map space keeps your selection. The toolbar shows the number of selected kites on the active layer. **DESELECT ALL KITES** clears that layer’s selection.

Use **EDIT POINTS** to select a tree by its outline or box. Drag a placed point, or press **1**, **2**, **3** or **4** to choose base, tip, left or right. Click to place that point as visible, **Shift+click** to place it as obscured, or **Delete** to clear it. Press **B** and click two opposite corners to change the box. Circles show visible points and squares show obscured points.

The **Tree History** panel lists each tree's height, crown width, damage class, and creation time. Click a row to select and center that tree on the map.

## Optional fields

The second toolbar contains exposure, confidence, tree type, ground type, and health fields. It is recommended that you move this toolbar to the bottom of the screen to avoid cutoff. 

To update existing trees:

1. Select the kites.
2. Choose the values to change.
3. Leave all other fields set to **KEEP**.
4. Click **APPLY FIELDS**.

## Output

TreeAngle creates two related GeoPackages:

- The annotation layer contains the kite geometry, measurements, damage attributes, and source information.
- The fall-vector layer contains a line from the base to the tree tip.

Both layers use the same `tree_id` to identify a tree.

## Bring reviewed trees back from Roboflow

1. Export one clean PNG per footprint you plan to review. For an RGB review pass, select **RGB**, leave offsets and rotations off, and use **max PNG edge** of **0** to work at native crop resolution. Keep the run's `manifest.json` and `run.json` together. A smaller PNG edge also works if you upload and review that exact image.
2. Upload the clean images and their `_annotations.coco.json` from `png/` or its split folders to Roboflow. Mark every tree in the area you want to train on. A box is sufficient when you cannot locate any landmarks. Download the reviewed data as **COCO Keypoint**, using the original image dimensions and orientation with resizing, cropping, flipping and other augmentation disabled. [Roboflow COCO Keypoint format](https://roboflow.com/formats/coco-keypoint)
3. In QGIS, select your current editable TreeAngle kite layer and click **IMPORT ROBOFLOW REVIEW**. Choose the original run's `manifest.json`, the extracted Roboflow dataset folder or one split folder, then a folder for the result.
4. TreeAngle opens a new pair, `reviewed.gpkg` and `reviewed_fall_vectors.gpkg`, and selects the reviewed kites for the next **EXPORT KITES** run. Enable the bands, offsets, rotations, splits, reviews and shards you want for training. Each intersecting crop uses the same map record. For complete training labels, the full training crop must fall inside imagery you reviewed.

The import keeps trees omitted from the download and landmarks outside the reviewed image. A point cleared on a reviewed tree is cleared on the map when the original crop showed it. Strong one-to-one spatial matches and retained tree or object IDs update existing trees. Ambiguous matches become separate trees, and the import reports their count. If overlapping reviews make conflicting changes to the same landmark or box edge, TreeAngle identifies the tree and image so you can resolve the conflict before publishing the pair.

Damage attributes stay with the map tree. Explicit per-tree damage attributes in the COCO annotations can add or correct them. Trees added with only a box or landmarks start unclassified. The exported left and right crown slots always follow the base-to-tip axis in the exported image, with left on the left when looking from base to tip. This holds for every tree and rotation, whatever order the points were placed in. A single crown point goes to the slot for its side. In the exported COCO, each of the four named roles uses visibility **0** for missing or outside the crop, **1** for placed but obscured, and **2** for visible. Box-only trees have `num_keypoints: 0`.

## Browse centered crops in QGIS

Open **Vector → TreeAngle → BROWSE CENTERED CROPS**. In **sources**, choose the raster and kite layer you plan to export. In **crop**, enter the width and height in source pixels. For a 576 × 576 crop, enter **576** for width and leave height at **same as width**. Set an explicit height for a rectangle. **Images → max PNG edge** controls the resolution of the training PNG within that footprint.

Use **Previous tree** and **Next tree** (Alt+Left and Alt+Right), or enter a tree number. The browser cycles through the targets in tree-ID order. **Selected trees only** restricts the targets. Neighboring kites from all checked layers still appear. The **maximum trees** export limit lets you browse the whole set before choosing how many to write.

Toggle **Annotations** to compare the clean PNG with its boxes and landmarks. **100% zoom** shows the PNG at native display scale and lets you drag to pan. In separate-band mode, switch between the RGB composite and any grayscale band. The browser flags a clipped target when its centered crop would be skipped on export.

Use **Show crop on map** to inspect or edit a missed tree with the QGIS tools while the browser stays open. **Refresh trees** rereads your map labels. Browsing reads raster windows in the background and caches the contrast ranges for each band selection. Choose an output folder and click **Run export** when you want to write the dataset using these settings.

## Export training crops

Open **EXPORT KITES** and choose a source raster, the kite layers and an output folder. In **sources → Run folder name**, enter a new directory name such as `Aquilone-v5`, or leave it blank for an automatic timestamp. TreeAngle creates the run inside the selected output folder and asks for a different name if it already exists.

- In **images**, choose **Single band** and select a source band to write a grayscale PNG and a GeoTIFF with that band's native values. **RGB** lets you choose three PNG channels and keeps all source bands in the GeoTIFF.
- In **crop**, set **Minimum clipped neighbor width** or **Minimum clipped neighbor height** to omit small edge annotations. A neighbor cut by the crop edge is omitted if its clipped box falls below either enabled limit in the final, unrotated PNG. For example, a height limit of 3 px omits a 2 px strip. Zero disables a limit. This preserves the target and fully in-frame neighbors. The browser, native labels, bands, rotations, reviews and shards share the same decision.
- In **splits**, enable geographic splits and open the **Train**, **Validation** and **Test** tabs. Set their shares of original crops to a total of 100%. The defaults are 70%, 20% and 10%.
- Each split has **Every kite** and **Target kite** rules. Set a minimum or maximum size using the mapped base-to-tip length in metres or the longest side of the clipped box in the exported PNG. A metre limit requires both endpoints. Set **Min keypoints** from 0 to 4. Visible and placed-but-obscured landmarks inside the frame count. A retained neighbor failing an **Every kite** rule makes the entire crop ineligible for that split.
- To build a validation set whose target has four landmarks, set **Validation → Target kite → Min keypoints** to **4**. Leave **Every kite → Min keypoints** at **0** to allow partially labeled neighbors. An offset crop uses the tree it was generated around as its target. Empty background crops can satisfy every-kite rules. An active target rule requires a target in the frame.
- **Extra clockwise rotations** defaults to all three angles for train and original only for validation and test. Each split can keep just the original or add one angle, two distinct angles, or all three. Single angles and pairs can be specified or sampled per crop using the sampling seed. The original is always included. Unsplit exports use the rotation checkbox in **images**.

TreeAngle groups crops that share source pixels or any part of a kite, including a neighbor whose edge box was omitted. Each tree also has a halo, its footprint's bounding box grown by 10% of its longest side (`TREE_HALO_FRACTION` in `collector.py`), because a kite undercuts the real crown. A crop that touches a halo joins that tree's group, and null crops avoid every halo. Offset crops stay with their target, null crops from the same sampling polygon stay together, and each rotation follows its original. Groups are ordered along the longer axis of the sampled area and cut into one contiguous band per split. The cuts are chosen to bring each split's kept crops closest to its share. A crop that fails its band's rules is skipped, never moved to another band. No tree reaches two splits. The export stops with an error if one would. Large groups and restrictive rules can change the achieved percentages or leave a split empty. The manifest records original crops in `split_crop_counts`, counts including rotations in `split_counts`, and skipped crops with their reasons in `filtered_crops`.

Each enabled output has its own directory at the root of the run. Geographic splits use the same three subdirectories in every output.

| Run directory | Contents of `train/`, `validate/` and `test/` |
| --- | --- |
| `png/` | Clean training PNGs and one `_annotations.coco.json` per split |
| `tif/` | Native GeoTIFFs, native-pixel labels and, for separate bands, the virtual stack |
| `review/` | Optional PNGs with keypoints drawn over the corresponding image |
| `shard/` | Optional WebDataset TARs with the tiles, annotations and enabled reviews |

To import into a Roboflow **Keypoint Detection** project, select the run's **`png/` folder** and keep the existing splits. From the Roboflow CLI, use `roboflow import -w WORKSPACE -p PROJECT /path/to/run/png`. Its folder importer reads `validate/` as the validation split and matches each PNG to its COCO keypoints by filename. For other COCO loaders, use each split's JSON and its containing directory as the image root. [Roboflow upload guide](https://docs.roboflow.com/datasets/create-and-upload/adding-data) · [COCO Keypoint](https://roboflow.com/formats/coco-keypoint)

With geographic splits disabled, each stream writes directly into its root, including `png/_annotations.coco.json`. The run's `manifest.json` records the file paths, source windows, rotations, geographic groups and actual counts. Custom tree IDs containing split terms such as `train` keep their original ID in the annotations. Their filenames escape those terms with `~` so Roboflow takes the split from the directory.

### Export individual bands and build an RGB stack

In **images → output bands**, choose **All bands as separate GeoTIFFs**. An eight-band raster produces `TILE.tb01.tif` through `TILE.tb08.tif` at each orientation. Each file uses its source band's native data type, pixel values and geographic grid. Overlapping crops have distinct tile IDs. Use bands from the same tile and rotation when stacking.

Open `TILE.vrt` beside the TIFFs in QGIS to work with all eight bands. The virtual raster references the individual TIFFs by filename, so keep them together. To build an RGB stack from bands 1, 2 and 3, run this in the tile's TIFF directory (for example, `tif/train/`), replacing `TILE` with the crop ID.

```bash
gdal_translate -of VRT -b 1 -b 2 -b 3 -colorinterp red,green,blue TILE.vrt TILE.rgb.vrt
```

The RGB VRT uses the native grid and preserves each selected band's data type. For three bands with a common data type, NoData value and validity mask, you can write a losslessly compressed GeoTIFF with `gdal_translate -strict -co COMPRESS=DEFLATE TILE.rgb.vrt TILE.rgb.tif`. [GDAL band selection and output options](https://gdal.org/en/stable/programs/gdal_translate.html)

`TILE.json` holds one set of COCO keypoints and bounding boxes in **native tile pixels**, shared by every band and the RGB stack. Its `preview` entry gives the labels at the exported PNG size. The PNGs use the selected contrast and maximum edge. The TIFFs retain the native samples for lossless stacking.

For the same eight-band crop, `png/train/` contains eight grayscale images (`TILE.tb01.png` through `TILE.tb08.png`) and the selected RGB composite (`TILE.png`). All nine have their own COCO image IDs and share the same keypoint geometry and split. Enable **save drawn review images** to write eight single-channel overlays matching the individual bands, such as `review/train/TILE.tb04.png`.

### Export WebDataset shards

In **packaging**, enable **also write WebDataset TAR shards** and set the target size (default 512 MiB). TreeAngle writes the loose outputs and adds numbered TARs such as `shard/train/shard-000000.tar`. With splits disabled, the TARs go directly in `shard/`. A crop and its rotations are written together, so one large family can exceed the target.

Each orientation has one sample key. In separate-band mode its TAR members include the individual TIFFs and grayscale PNGs, `TILE.vrt`, `TILE.json` and the RGB PNG. With reviews enabled, the TAR also includes `TILE.tb01.review.png` through the last band's review. The manifest records the shard and member names. Extract a shard to open its VRT in QGIS or stream its components in a training pipeline. [WebDataset format](https://github.com/webdataset/webdataset#the-webdataset-format)

```python
import json
from pathlib import Path

import webdataset as wds

shards = sorted(str(path) for path in Path("shard/train").glob("shard-*.tar"))
tiles = wds.WebDataset(shards, shardshuffle=False)
for tb01, tb02, tb03, label_bytes in tiles.to_tuple("tb01.tif", "tb02.tif", "tb03.tif", "json"):
    annotations = json.loads(label_bytes)["annotations"]
    # tb01, tb02 and tb03 are the encoded geotiffs for this tile
```

