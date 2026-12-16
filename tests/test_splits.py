import random
import unittest

from treeangle.collector import coco_annotation, crown_order
from treeangle.splits import SPLIT_NAMES, assign_geographic_splits, verify_no_tree_bleed

# test configuration
SEED = 11
GRID = 40            # crops per row and column in the synthetic raster
CROP_PX = 10         # crop edge in pixels
STEP_PX = 12         # spacing between crop origins, leaving a 2 px gap
PERCENTAGES = (70, 20, 10)

# base at the bottom, tip at the top of the image: left is negative x in pixels
BASE, TIP, LEFT, RIGHT = (0.0, 10.0), (0.0, 0.0), (-3.0, 5.0), (3.0, 5.0)
SWAP = [0, 1, 3, 2]
SAME = [0, 1, 2, 3]


def rotate_clockwise(point, turns):
    x, y = point
    for _ in range(turns):
        x, y = -y, x
    return (x, y)


def label(points, named_roles):
    return {"keypoints_px_p0_p1_p2_p3": [list(p) if p else None for p in points],
            "keypoints_inside_image": [True] * 4, "source_visibility": [2 if p else 0 for p in points],
            "bbox_xyxy_px": [0, 0, 20, 20], "named_roles": named_roles}


class CrownSides(unittest.TestCase):
    def test_pairs_and_lone_points_follow_the_base_to_tip_axis(self):
        self.assertEqual(crown_order([BASE, TIP, LEFT, RIGHT]), SAME)
        self.assertEqual(crown_order([BASE, TIP, RIGHT, LEFT]), SWAP)
        self.assertEqual(crown_order([BASE, TIP, RIGHT, None]), SWAP)
        self.assertEqual(crown_order([BASE, TIP, None, LEFT]), SWAP)
        self.assertEqual(crown_order([BASE, TIP, LEFT, None]), SAME)
        self.assertEqual(crown_order([BASE, None, RIGHT, LEFT]), SAME)

    def test_rotations_keep_the_order(self):
        for turns in range(4):
            points = [rotate_clockwise(p, turns) for p in (BASE, TIP, RIGHT, LEFT)]
            self.assertEqual(crown_order(points), SWAP)

    def test_named_role_trees_are_ordered_too(self):
        # shift inside the 20 px frame so no coordinate is clamped
        base, tip, left, right = ((x + 5, y + 5) for x, y in (BASE, TIP, LEFT, RIGHT))
        ann, order = coco_annotation(label([base, tip, right, left], True), 1, 1, (20, 20), (20, 20))
        self.assertEqual(order, SWAP)
        self.assertEqual(ann["keypoints"][6:8], list(left))
        self.assertEqual(ann["keypoints"][9:11], list(right))


def grid_samples(rng):
    samples = []
    for row in range(GRID):
        for col in range(GRID):
            n = len(samples)
            # each crop labels its own tree and sometimes sees a neighbor's halo
            context = [f"tree_{n + 1}"] if col + 1 < GRID and rng.random() < 0.2 else []
            samples.append({"sample_id": f"s{n}", "window": [col * STEP_PX, row * STEP_PX, CROP_PX, CROP_PX],
                            "target_tree_id": f"tree_{n}", "context_tree_ids": context, "nearby": []})
    return samples


class GeographicSplits(unittest.TestCase):
    def test_halo_trees_join_groups_without_shared_pixels(self):
        samples = [{"sample_id": "a", "window": [0, 0, 10, 10], "target_tree_id": "1", "context_tree_ids": ["2"]},
                   {"sample_id": "b", "window": [50, 0, 10, 10], "target_tree_id": "2"},
                   {"sample_id": "c", "window": [100, 0, 10, 10], "target_tree_id": "3"}]
        assign_geographic_splits(samples, (50, 50, 0), "run")
        self.assertEqual(samples[0]["split_group"], samples[1]["split_group"])
        self.assertEqual(samples[0]["split"], samples[1]["split"])

    def test_bands_stay_contiguous_and_tree_disjoint_under_rules(self):
        rng = random.Random(SEED)
        samples = grid_samples(rng)
        eligibility = {s["sample_id"]: [n for n in SPLIT_NAMES if rng.random() < 0.8] for s in samples}
        assign_geographic_splits(samples, PERCENTAGES, "run", eligibility=eligibility)
        verify_no_tree_bleed(samples)
        placed = [s for s in samples if "split" in s]
        for s in placed:
            self.assertIn(s["split"], eligibility[s["sample_id"]])
        # bands cut the longer axis; on a square grid ties pick x
        spans = {}
        for s in placed:
            x = s["window"][0]
            low, high = spans.get(s["split"], (x, x))
            spans[s["split"]] = (min(low, x), max(high, x))
        ordered = sorted(spans.values())
        for (_, high), (low, _) in zip(ordered, ordered[1:]):
            self.assertLessEqual(high, low)
        counts = {n: sum(s["split"] == n for s in placed) for n in SPLIT_NAMES}
        for name, pct in zip(SPLIT_NAMES, PERCENTAGES):
            self.assertAlmostEqual(counts[name] / len(placed), pct / 100, delta=0.08)

    def test_bleed_check_names_the_tree(self):
        samples = [{"window": [0, 0, 1, 1], "split": "train", "target_tree_id": "7"},
                   {"window": [5, 0, 1, 1], "split": "test", "context_tree_ids": ["7"]}]
        with self.assertRaisesRegex(ValueError, "TREE 7 APPEARS IN BOTH TRAIN AND TEST"):
            verify_no_tree_bleed(samples)


if __name__ == "__main__":
    unittest.main()
