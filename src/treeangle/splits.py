from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from bisect import bisect_left
from itertools import accumulate, permutations
import math
import random


SPLIT_NAMES = ("train", "validation", "test")
DEFAULT_SPLIT_PERCENTAGES = (70, 20, 10)
ROTATION_CHOICES = {
    "none": "Original only",
    "random_one": "One random rotation",
    "90": "90°", "180": "180°", "270": "270°",
    "random_two": "Two random rotations",
    "90+180": "90° and 180°", "90+270": "90° and 270°", "180+270": "180° and 270°",
    "all": "All three rotations",
}


def rotation_angles(choice, seed, sample_id):
    angles = (90, 180, 270)
    if choice not in ROTATION_CHOICES:
        raise ValueError("UNKNOWN ROTATION OPTION")
    if choice == "none":
        return (0,)
    if choice == "all":
        return (0, *angles)
    if choice in ("random_one", "random_two"):
        rng = random.Random(f"{seed}:{sample_id}")
        return (0, *sorted(rng.sample(angles, 1 if choice == "random_one" else 2)))
    return (0, *(int(angle) for angle in choice.split("+")))


@dataclass(frozen=True)
class KiteInCrop:
    is_target: bool
    keypoints: int
    length_m: float | None
    box_px: float


@dataclass(frozen=True)
class SplitRule:
    size_measure: str = "length_m"
    min_size: float = 0
    max_size: float = 0
    min_keypoints: int = 0
    target_min_size: float = 0
    target_max_size: float = 0
    target_min_keypoints: int = 0
    rotations: str = "none"

    @property
    def limits_size(self):
        return any((self.min_size, self.max_size, self.target_min_size, self.target_max_size))

    def validate(self):
        if self.size_measure not in ("length_m", "box_px") or self.rotations not in ROTATION_CHOICES:
            raise ValueError("UNKNOWN TREE SIZE MEASURE OR ROTATION OPTION")
        for n in (self.min_keypoints, self.target_min_keypoints):
            if type(n) is not int or not 0 <= n <= 4:
                raise ValueError("MINIMUM KEYPOINTS MUST BE A WHOLE NUMBER FROM 0 TO 4")
        for low, high in ((self.min_size, self.max_size), (self.target_min_size, self.target_max_size)):
            if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in (low, high)):
                raise ValueError("TREE SIZE LIMITS MUST BE FINITE AND NONNEGATIVE")
            if high and low > high:
                raise ValueError("MINIMUM TREE SIZE EXCEEDS MAXIMUM TREE SIZE")
        if ((self.target_max_size and self.min_size > self.target_max_size)
                or (self.max_size and self.target_min_size > self.max_size)):
            raise ValueError("EVERY KITE AND TARGET KITE SIZE RANGES MUST OVERLAP")

    def accepts(self, kites):
        has_target = False
        for kite in kites:
            low, high, points = self.min_size, self.max_size, self.min_keypoints
            if kite.is_target:
                has_target = True
                low = max(low, self.target_min_size)
                if self.target_max_size:
                    high = min(high, self.target_max_size) if high else self.target_max_size
                points = max(points, self.target_min_keypoints)
            if kite.keypoints < points:
                return False
            if low or high:
                size = kite.length_m if self.size_measure == "length_m" else kite.box_px
                if size is None or not math.isfinite(size) or size < low - 1e-7 or (high and size > high + 1e-7):
                    return False
        return has_target or not (self.target_min_size or self.target_max_size or self.target_min_keypoints)


def split_rules_from_settings(settings):
    rules = {name: SplitRule(rotations="all" if name == "train" else "none") for name in SPLIT_NAMES}
    if not isinstance(settings, dict) or set(settings) - set(rules):
        raise ValueError("SPLIT RULES MUST BE KEYED BY TRAIN, VALIDATION OR TEST")
    for name, value in settings.items():
        rules[name] = value if isinstance(value, SplitRule) else replace(rules[name], **value)
    return rules


def split_groups(samples):
    """group crops connected by shared pixels, trees, tree halos or null sampling polygons."""
    parents = list(range(len(samples)))

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    def join(a, b):
        parents[root(b)] = root(a)

    seen, active = {}, []
    for i in sorted(range(len(samples)), key=lambda n: samples[n]["window"][0]):
        sample = samples[i]
        x, y, width, height = sample["window"]
        # windows that meet only at a pixel boundary share no source pixels
        active = [j for j in active
                  if samples[j]["window"][0] + samples[j]["window"][2] > x]
        for j in active:
            _, other_y, _, other_height = samples[j]["window"]
            if y < other_y + other_height and other_y < y + height:
                join(i, j)
        active.append(i)

        keys = [("tree", tree_id) for tree_id in sorted(sample_tree_ids(sample))]
        if "region_id" in sample:
            keys.append(("region", sample["region_id"]))
        for key in keys:
            if key in seen:
                join(i, seen[key])
            else:
                seen[key] = i

    return [f"group_{root(i):06d}" for i in range(len(samples))]


def sample_tree_ids(sample):
    """every tree whose pixels can appear in a crop: labeled, omitted at the edge, halo or target."""
    links = (label for _, label in sample["nearby"]) if "nearby" in sample else sample.get("annotations", ())
    ids = {str(link["tree_id"]) for link in links}
    ids.update(str(t) for t in sample.get("omitted_edge_tree_ids", ()))
    ids.update(str(t) for t in sample.get("context_tree_ids", ()))
    if sample.get("target_tree_id"):
        ids.add(str(sample["target_tree_id"]))
    return ids


def verify_no_tree_bleed(samples):
    """raise if any tree reaches crops in more than one split."""
    owner = {}
    for sample in samples:
        split = sample.get("split")
        if not split:
            continue
        for tree_id in sample_tree_ids(sample):
            first = owner.setdefault(tree_id, split)
            if first != split:
                raise ValueError(f"TREE {tree_id} APPEARS IN BOTH {first.upper()} AND {split.upper()}")


def _band_blocks(ordered, kept, targets):
    """cut the ordered groups into one contiguous band per split.

    kept[group][name] counts the group's crops that the split would keep. each band
    order is tried, and the cuts minimize the summed squared shortfall or excess of
    kept crops relative to each split's target.
    """
    n = len(ordered)
    # when groups are scarce, fill the largest requested splits first
    names = sorted(targets, key=targets.get, reverse=True)[:n]
    prefix = {name: list(accumulate((kept[g][name] for g in ordered), initial=0)) for name in names}

    def cost(name, start, end):
        miss = prefix[name][end] - prefix[name][start] - targets[name]
        return miss * miss / targets[name]

    def nearest(name, start, goal, low, high):
        # cut indices in [low, high] whose cumulative count from start lies closest to goal
        i = bisect_left(prefix[name], prefix[name][start] + goal, low, high + 1)
        return {min(max(j, low), high) for j in (i - 1, i)}

    best_error, best = math.inf, None
    for order in permutations(names):
        if len(order) == 1:
            options = [(0, n)]
        elif len(order) == 2:
            options = [(0, c, n) for c in range(1, n)]
        else:
            first, middle, last = order
            options = []
            for i in range(1, n - 1):
                tail_goal = prefix[last][n] - prefix[last][i] - targets[last]
                for j in sorted(nearest(middle, i, targets[middle], i + 1, n - 1) | nearest(last, i, tail_goal, i + 1, n - 1)):
                    options.append((0, i, j, n))
        for cuts in options:
            error = sum(cost(name, a, b) for name, a, b in zip(order, cuts, cuts[1:]))
            if error < best_error:
                best_error, best = error, list(zip(order, cuts, cuts[1:]))
    return best


def assign_geographic_splits(samples, percentages, run_name, *, eligibility=None):
    """assign whole groups to contiguous geographic bands, one band per split.

    groups are closed under shared pixels, labeled trees, edge-omitted trees, tree
    halos and null sampling polygons, so no tree reaches two splits. eligibility only
    decides which crops a band keeps; it never moves a group out of its band.
    """
    for sample in samples:
        sample.pop("split", None)
        sample.pop("split_group", None)
    if eligibility is not None:
        samples = [s for s in samples if eligibility[s["sample_id"]]]
    if not samples:
        return
    groups = defaultdict(list)
    for sample, group in zip(samples, split_groups(samples)):
        sample["split_group"] = f"{run_name}_{group}"
        groups[group].append(sample)

    centers = {}
    for group, members in groups.items():
        windows = [sample["window"] for sample in members]
        centers[group] = tuple(
            sum(w[axis] + w[axis + 2] / 2 for w in windows) / len(windows)
            for axis in (0, 1)
        )
    xs, ys = zip(*centers.values())
    # band along the longer extent of the sampled area
    axis = 0 if max(xs) - min(xs) >= max(ys) - min(ys) else 1
    ordered = sorted(groups, key=lambda g: (centers[g][axis], centers[g][1 - axis]))

    def keeps(sample, name):
        return eligibility is None or name in eligibility[sample["sample_id"]]

    targets = {name: len(samples) * pct / 100 for name, pct in zip(SPLIT_NAMES, percentages) if pct > 0}
    kept = {g: {name: sum(keeps(s, name) for s in groups[g]) for name in targets} for g in ordered}
    for name, start, end in _band_blocks(ordered, kept, targets):
        for group in ordered[start:end]:
            for sample in groups[group]:
                if keeps(sample, name):
                    sample["split"] = name
    verify_no_tree_bleed(samples)
