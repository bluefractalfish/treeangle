from collections import Counter, defaultdict
from dataclasses import dataclass, replace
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
    """group crops connected by shared pixels, trees or null sampling polygons."""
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

        links = (label for _, label in sample["nearby"]) if "nearby" in sample else sample.get("annotations", ())
        keys = [("tree", link["tree_id"]) for link in links]
        keys.extend(("tree", tree_id) for tree_id in sample.get("omitted_edge_tree_ids", ()))
        if sample.get("target_tree_id"):
            keys.append(("tree", sample["target_tree_id"]))
        if "region_id" in sample:
            keys.append(("region", sample["region_id"]))
        for key in keys:
            if key in seen:
                join(i, seen[key])
            else:
                seen[key] = i

    return [f"group_{root(i):06d}" for i in range(len(samples))]


def _constrained_groups(groups, ordered, preferred, percentages, eligibility):
    counts = {group: Counter(name for sample in members for name in eligibility[sample["sample_id"]])
              for group, members in groups.items()}
    if all(counts[group][preferred[group]] == len(members) for group, members in groups.items()):
        return preferred
    total = sum(max(by_split.values()) for by_split in counts.values())
    goals = {name: total * pct / 100 for name, pct in zip(SPLIT_NAMES, percentages) if pct > 0}
    assigned = {}
    # reserve a compatible group for each requested split when distinct groups are available
    choices = {}
    for name in goals:
        def priority(group):
            kept = counts[group][name]
            return len(counts[group]), len(groups[group]) - kept, preferred[group] != name, abs(goals[name] - kept)

        choices[name] = sorted((group for group in ordered if counts[group][name]), key=priority)

    def reserve(name, seen):
        for group in choices[name]:
            if group in seen:
                continue
            seen.add(group)
            if group not in assigned or reserve(assigned[group], seen):
                assigned[group] = name
                return True
        return False

    for name in sorted(goals, key=lambda n: (len(choices[n]), -goals[n])):
        reserve(name, set())
    actual = Counter()
    for group, name in assigned.items():
        actual[name] += counts[group][name]
    remaining = [group for group in ordered if group not in assigned]
    for group in sorted(remaining, key=lambda g: len(counts[g])):
        # compare the reduction in squared count error relative to each split's requested size
        def score(name):
            kept = counts[group][name]
            gain = kept * (2 * (goals[name] - actual[name]) - kept) / goals[name]
            return gain, kept, name == preferred[group], -SPLIT_NAMES.index(name)

        name = max(counts[group], key=score)
        assigned[group] = name
        actual[name] += counts[group][name]
    return assigned


def assign_geographic_splits(samples, percentages, run_name, *, eligibility=None):
    """assign whole groups to geographic bands, targeting percentages of crops."""
    if eligibility is not None:
        for sample in samples:
            sample.pop("split", None)
            sample.pop("split_group", None)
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
    axis = 0 if max(xs) - min(xs) >= max(ys) - min(ys) else 1
    ordered = sorted(groups, key=lambda g: (centers[g][axis], centers[g][1 - axis]))
    counts = list(accumulate((len(groups[g]) for g in ordered), initial=0))

    targets = {name: len(samples) * pct / 100 for name, pct in zip(SPLIT_NAMES, percentages) if pct > 0}
    # when groups are scarce, fill the largest requested splits first
    enabled = sorted(targets, key=targets.get, reverse=True)[:len(ordered)]
    best_error = float("inf")
    # try each geographic order so a large group at either end can belong to any split
    for order in permutations(enabled):
        cuts = [0]
        for index, name in enumerate(order[:-1], start=1):
            last = len(ordered) - (len(order) - index)
            goal = counts[cuts[-1]] + targets[name]
            cuts.append(min(range(cuts[-1] + 1, last + 1), key=lambda i: abs(counts[i] - goal)))
        cuts.append(len(ordered))
        blocks = list(zip(order, cuts, cuts[1:]))
        error = sum((counts[end] - counts[start] - targets[name]) ** 2 for name, start, end in blocks)
        if error < best_error:
            best_error, best_blocks = error, blocks

    assigned = {g: name for name, start, end in best_blocks for g in ordered[start:end]}
    if eligibility is not None:
        assigned = _constrained_groups(groups, ordered, assigned, percentages, eligibility)
    for group, name in assigned.items():
        for sample in groups[group]:
            if eligibility is None or name in eligibility[sample["sample_id"]]:
                sample["split"] = name
